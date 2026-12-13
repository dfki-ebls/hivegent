"""Filesystem primitives shared by the workspace, ``/tmp``, and staged changesets.

The functions that remove or move paths below the data directory do it through an
:class:`Anchor`, which follows no symlink.
"""

import os
import tempfile
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR

from exar.helpers import new_id
from exar.memory.mounts import open_folder, open_parent, remove_at, write_at

from .config import settings
from .shared.tree import tree

__all__ = [
    "Anchor",
    "data_dir",
    "disk_size",
    "remove_path",
    "remove_paths",
    "reset_transient",
    "rmdir_if_empty",
    "touched_since",
    "transient",
    "trash",
]


@dataclass(slots=True, frozen=True)
class Anchor:
    """A folder that bounds the paths below it, which every method reads and changes through no symlink.

    Each folder of a path is opened relative to the one above it without following a symlink
    (:func:`exar.memory.mounts.open_parent`), so a folder swapped for a symlink between a check
    and the operation is refused with an :class:`OSError` and never leads one outside.
    A path outside the folder, or with a ``..`` segment, is refused too.
    """

    root: Path

    @contextmanager
    def _parent(
        self, path: Path, /, *, create: bool = False
    ) -> Generator[tuple[int, str]]:
        """Open the folder of *path* with its name in it, creating the missing folders above it if asked."""
        with open_parent(
            self.root.resolve(), path.relative_to(self.root).as_posix(), create=create
        ) as parent:
            yield parent

    def lstat(self, path: Path, /) -> os.stat_result:
        """The own stat of *path*, whose symlink is none to follow."""
        with self._parent(path) as (folder, name):
            return os.stat(name, dir_fd=folder, follow_symlinks=False)

    def lexists(self, path: Path, /) -> bool:
        """Whether something, a symlink too, is at *path*, which a missing folder above it does not hold."""
        try:
            _ = self.lstat(path)
        except FileNotFoundError, NotADirectoryError:
            return False

        return True

    def mkdir(self, path: Path, /) -> None:
        """Create the directory *path* and the missing folders above it, tolerating its presence."""
        with open_folder(
            self.root.resolve(), path.relative_to(self.root).as_posix(), create=True
        ):
            pass

    def write(self, path: Path, data: bytes, /, *, sync_folder: bool = True) -> None:
        """Write the file at *path* durably and atomically, a flushed sibling renamed over it, creating its folders.

        A symlink at *path* is replaced rather than written through, and a regular
        file keeps its permissions.  A caller that stages many files below a folder
        a rename installs sets *sync_folder* to false.
        """
        with self._parent(path, create=True) as (folder, name):
            write_at(folder, name, data)

            if sync_folder:
                os.fsync(folder)

    def rename(self, source: Path, target: Path, /, *, durable: bool = False) -> None:
        """Rename *source* to *target*, replacing it, and flush the folders of both if *durable*."""
        with (
            self._parent(source) as (origin, old),
            self._parent(target) as (new_folder, new),
        ):
            os.rename(old, new, src_dir_fd=origin, dst_dir_fd=new_folder)

            if durable:
                os.fsync(new_folder)
                os.fsync(origin)

    def remove(self, path: Path, /) -> None:
        """Remove a file, a symlink, or a whole directory tree, tolerating its absence, and never following a symlink."""
        with suppress(FileNotFoundError), self._parent(path) as (folder, name):
            remove_at(folder, name)

    def rmdir_if_empty(self, path: Path, /) -> None:
        """Remove the directory *path* if it is empty, and leave it otherwise."""
        with suppress(OSError), self._parent(path) as (folder, name):
            os.rmdir(name, dir_fd=folder)


def data_dir() -> Anchor:
    """The data directory, which every path the server keeps lies below."""
    return Anchor(settings.data_dir)


def transient(*parts: str) -> Path:
    """A path below the folder of the data directory that holds every temporary file of the server, see :func:`reset_transient`."""
    return settings.data_dir.joinpath(".transient", *parts)


def trash(path: Path) -> Path:
    """Move *path* into the trash of the transient folder, which the boot empties, returning where it went.  Blocking.

    A rename on the data directory's filesystem, so a caller removes it
    (:func:`remove_path`) after releasing its lock.
    """
    trashed = transient("trash", new_id())
    folder = data_dir()
    folder.mkdir(trashed.parent)

    with suppress(FileNotFoundError):
        folder.rename(path, trashed)

    return trashed


def reset_transient() -> None:
    """Empty the transient folder and make it the temporary directory of this process and of the workers it starts.  Blocking.

    Every temporary file of the server lies below, the spooled uploads, the
    staged skills, and the temporary directories of conversions and workers,
    so the boot, which only one server passes, removes whatever a dead one left at once.
    """
    root = transient()
    remove_path(root)
    root.mkdir(parents=True)
    tempfile.tempdir = str(root)
    os.environ["TMPDIR"] = str(root)


def remove_path(path: Path) -> None:
    """Remove a file, a symlink, or a whole directory tree, tolerating its absence.

    Absence is the only tolerated failure, so a tree that could not be removed
    still raises rather than leaving stale files behind unreported.
    """
    data_dir().remove(path)


def remove_paths(paths: Iterable[Path]) -> None:
    """:func:`remove_path` each of *paths*."""
    for path in paths:
        remove_path(path)


def rmdir_if_empty(directory: Path) -> None:
    """Remove *directory* if it is empty, and leave it otherwise."""
    data_dir().rmdir_if_empty(directory)


def touched_since(path: Path, cutoff: float) -> bool:
    """Whether anything at or below *path* changed after *cutoff*, stopping at the first.

    A file that vanishes while the tree is walked was just in use, so it
    counts as touched.
    """
    return any(_mtime(entry) >= cutoff for entry in tree(path))


def _mtime(path: Path) -> float:
    """When *path* last changed, now for a path that no longer exists."""
    try:
        return path.lstat().st_mtime
    except FileNotFoundError:
        return time.time()


def disk_size(path: Path) -> int:
    """The bytes the files at or below *path* hold, none for nothing."""
    try:
        own = os.lstat(path)
    except FileNotFoundError:
        return 0

    if not S_ISDIR(own.st_mode):
        return own.st_size

    return sum(
        os.lstat(os.path.join(directory, name)).st_size
        for directory, _dirs, files in os.walk(path)
        for name in files
    )
