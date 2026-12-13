"""Public upload, replace, and reconvert operations.

Each is one :class:`~hivegent.workspace.operations.Upload` committed through
the changeset gateway, which converts it without a lock and lands it
atomically, so a failed or cancelled conversion never destroys what was
already there.  Replacing an original and reconverting one are uploads over
the entry, of new bytes or of its own.
"""

from datetime import datetime
from pathlib import PurePosixPath

import anyio
import anyio.to_thread

from ..metadata import EntryOrigin
from ..store import WritableWorkspace
from ..tools.changes import Basis
from ..tools.entries import ContentStat, stem_path_from_reference
from ..types import ProgressReporter
from .changeset import Gateway
from .metadata import find_original, resolve_entry
from .operations import Location, Root, Upload

__all__ = [
    "reconvert",
    "replace_original",
    "upload",
]


async def upload(
    store: WritableWorkspace,
    filepath: str,
    content: bytes,
    *,
    modified_at: datetime | None = None,
    origin: EntryOrigin = "upload",
    companion: tuple[str, bytes] | None = None,
    overwrite: bool = False,
    basis: Basis | None = None,
    ctx: ProgressReporter | None = None,
) -> None:
    """Upload *content* to *filepath* in *store*, converting and indexing it.

    Args:
        store: The workspace to upload to.
        filepath: The file, local to *store*.
        content: Its bytes.
        modified_at: When the content last changed, now when unknown.
        origin: How a new entry came to be.
        companion: A markdown upload's original, a sibling path with its bytes.
        overwrite: Whether it replaces the entry at the same stem, see
            :class:`~hivegent.workspace.operations.Upload`.
        basis: What the caller saw of *filepath*, if anything.
        ctx: Where the conversion reports its stages.
    """
    item = Upload(
        Location(Root.of(store), filepath),
        content,
        modified_at=modified_at,
        origin=origin,
        companion=companion,
        overwrite=overwrite,
        basis=basis,
        progress=ctx,
    )
    await Gateway(surface="job").apply_items((item,))


async def replace_original(
    store: WritableWorkspace,
    safe: str,
    content: bytes,
    *,
    new_filename: str | None,
    modified_at: datetime | None = None,
    ctx: ProgressReporter | None = None,
) -> None:
    """Replace the original behind *safe*'s entry with *content*, converted afresh.

    The new original keeps the entry's stem and takes the suffix of
    *new_filename*, else the one the original had, and an entry without one
    gains it.
    """
    current = (await resolve_entry(store, safe)).original_path
    suffix = PurePosixPath(new_filename or current or "").suffix
    target = f"{stem_path_from_reference(safe)}{suffix.lower()}"
    await upload(
        store,
        target,
        content,
        modified_at=modified_at,
        overwrite=True,
        ctx=ctx,
    )


async def reconvert(
    store: WritableWorkspace,
    safe: str,
    *,
    ctx: ProgressReporter | None = None,
) -> None:
    """Convert the original behind *safe*'s entry again, an upload of its own bytes over it.

    Raises:
        ChangeRefused: When the entry has no original.
    """
    located = await find_original(store, safe)

    def read() -> tuple[ContentStat | None, bytes]:
        # The stat comes first, so a change while reading refuses the commit.
        return ContentStat.from_path(located), located.read_bytes()

    basis, content = await anyio.to_thread.run_sync(read)
    original = located.relative_to(store.path.resolve()).as_posix()
    await upload(
        store,
        original,
        content,
        modified_at=None if basis is None else basis.modified_at,
        overwrite=True,
        basis=basis,
        ctx=ctx,
    )
