"""Opening and caching the case bases that a query ranks, and binding the host's models.

Every file is reached through the search paths, so the document filters hold
for the case base, each member of a folder, and a query graph alike, and the size of the case base and the work of one query
are capped by the limits of the host (:class:`CaseHost`), on top of the limits of its configuration.  A case base is listed
by the stats of its visible files, which key the `cbrkit.system.CaseBaseCache` of
loaded case bases, and its files are read only to load it anew or to plan a
change on them.  Its configuration is always the one `cbrkit.spec.infer`
infers in memory, a sidecar beside it is never read while the format of
cbrkit's specifications still evolves.

The host binds its models by name (:class:`Bindings`): its embedding model as
the embedder :data:`EMBEDDER`, which an inferred configuration compares long
texts with, the chat model of the turn as the language model :data:`LANGUAGE_MODEL`,
and the ``llm.decision`` model, if set, as :data:`DECISION_MODEL`, which fills decisions such as ``cbrkit.sim.llm.Fit``.
A configuration naming anything else is refused when it is used.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG
from typing import Any

import anyio
import anyio.to_thread
from cbrkit.errors import Error, Unbound
from cbrkit.io import FOLDER_SUFFIXES, SUFFIXES, is_casebase, members, render
from cbrkit.limits import Limits
from cbrkit.model import Changes
from cbrkit.spec import Config, Embedders, Models
from cbrkit.system import CaseBaseCache, Loaded, System, load
from cbrkit.typing import Casebase
from exar.errors import Retry
from exar.tools.common import DEFAULT_EXCLUDE_DIRS, read_bytes_or_retry
from pydantic_core import to_json

from ..base import (
    SearchPath,
    entry_visible,
    resolve_accessible_file,
    resolve_file_or_retry,
)
from ..changes import CaseRevision, ChangeReason, Changeset, Delete, Operation, Write
from ..entries import ContentStat

__all__ = [
    "DECISION_MODEL",
    "EMBEDDER",
    "LANGUAGE_MODEL",
    "Bind",
    "Bindings",
    "CaseBase",
    "CaseHost",
    "Listing",
    "host_limits",
    "matches_revision",
    "open_case_base",
]

EMBEDDER = "hivegent"
"""The name a configuration refers to the host's embedding model by."""

LANGUAGE_MODEL = "hivegent"
"""The name a configuration refers to the host's chat model by."""

DECISION_MODEL = "hivegent-decision"
"""The name a configuration refers to the host's ``llm.decision`` model by, such as for ``cbrkit.sim.llm.Fit``."""


def host_limits(max_bytes: int = 50 * 1024 * 1024) -> Limits:
    """What one case base and one query may cost, `cbrkit.spec.Limits` that hold on top of those of a configuration.

    Args:
        max_bytes: Largest case base unpacked, its decoded files summed, so a
            compressed file is held to what it expands to.
    """
    return Limits(
        max_bytes=max_bytes,
        max_cases=20_000,
        max_node_pairs=2_000_000,
        max_limit=50,
        max_maintained=2_000,
    )


LIMITS = host_limits()
"""The default limits."""


@dataclass(slots=True, frozen=True)
class Bindings:
    """The embedders and language models of the host by the names a configuration refers to."""

    embedders: Embedders
    models: Models

    @property
    def embedder(self) -> str | None:
        """The embedder an inferred configuration compares long texts with, if bound."""
        return EMBEDDER if EMBEDDER in self.embedders else None


type Bind = Callable[[], Awaitable[Bindings]]
"""Gets the bindings of the host when a call needs them."""


@dataclass(slots=True, frozen=True)
class CaseHost:
    """What the host lends to its case bases.

    Attributes:
        limits: What one case base and one query may cost.
        bind: Gets the embedders and language models of the host.
        cache: Where loaded case bases are kept.
    """

    limits: Limits
    bind: Bind
    cache: CaseBaseCache


@dataclass(slots=True, frozen=True)
class CaseBase:
    """A case base as a system over its cases, with the configuration inferred from its data.

    Attributes:
        path: Its full workspace path.
        system: What ranks and plans over its cases, whose embedders keep the vectors of its texts
            as long as the case base is cached, so its cases are embedded once rather than on every query.
        loaded: What it was loaded as, which the cache shares and which keeps its cases and the schema of its queries.
    """

    path: str
    system: System[int | str, Any]
    loaded: Loaded[Any]

    @property
    def cases(self) -> Casebase[int | str, Any]:
        """The cases by their keys."""
        return self.loaded.cases

    @property
    def config(self) -> Config:
        """The configuration a query is ranked by."""
        return self.system.specification

    @property
    def graphs(self) -> bool:
        """Whether its cases are graphs."""
        return self.config.source.graphs

    def query_schema(self) -> dict[str, Any]:
        """The JSON Schema of a query, listing the values of a categorical attribute and the range of a number, empty for graphs.

        It is built once per loaded case base, so a call may block for the first one.
        """
        return self.loaded.query_schema()


type _Stats = tuple[tuple[str, ContentStat | None], ...]


def _members(
    sp: SearchPath, local: str, absolute: Path, limits: Limits
) -> list[tuple[Path, ContentStat]]:
    """The members of a folder case base by cbrkit's rule that the caller may see, sorted, with their stats.

    The walk skips excluded folders and stops beyond the most cases a case base may hold.

    Raises:
        cbrkit.errors.Refused: If the folder holds more cases than the limits allow.
    """
    visible: list[tuple[Path, ContentStat]] = []
    found = members(
        absolute,
        limits=limits,
        prune=lambda folder: folder.name in DEFAULT_EXCLUDE_DIRS,
    )

    for member in found:
        try:
            st = member.lstat()
        except OSError:
            continue

        # the walk follows no symlink, so a regular member lies below the folder
        if S_ISREG(st.st_mode) and entry_visible(
            sp,
            f"{local}/{member.relative_to(absolute).as_posix()}",
            DEFAULT_EXCLUDE_DIRS,
        ):
            visible.append((member, ContentStat.of(st)))

    return visible


@dataclass(slots=True, frozen=True)
class Listing:
    """The visible files of a case base with their stats, a single file by its name."""

    canonical: str
    search_path: SearchPath
    absolute: Path
    folder: bool
    files: Mapping[str, tuple[Path, ContentStat | None]]

    def key(self) -> tuple[Path, _Stats]:
        """What the case base is cached by, its location and the stat of each of its files.

        The stats are taken before the files are read, so a change made during a
        load is loaded again by the next call.
        """
        return (
            self.absolute,
            tuple((name, stat) for name, (_path, stat) in self.files.items()),
        )

    @property
    def revision(self) -> CaseRevision[str] | None:
        """Pin the reviewed folder to the same snapshot used to load its cases."""
        if not self.folder:
            return None

        return CaseRevision(self.canonical, sha256(to_json(self.key())).hexdigest())

    @property
    def name(self) -> str:
        """The name of the case base file or folder."""
        return self.absolute.name

    def _read(self, path: Path) -> bytes:
        """The content of the regular file *path* below the search path, following no symlink.  Blocking."""
        sp = self.search_path

        return read_bytes_or_retry(
            sp.mount, path.relative_to(sp.path).as_posix(), self.canonical
        )

    def read(self) -> dict[str, bytes]:
        """Read the listed files on a cache miss.  Blocking.

        Raises:
            Retry: When a file of the case base can no longer be read.
        """
        return {name: self._read(path) for name, (path, _) in self.files.items()}

    def changeset(
        self, case_base: CaseBase, changes: Changes[Any, Any]
    ) -> Changeset[str]:
        """Render the patch and compare only files it may replace.  Blocking."""
        # A single file needs its original bytes to preserve untouched records.
        original = None if self.folder else self._read(self.absolute)
        root = Path(self.name)
        rendered = render(
            root, case_base.config.source, case_base.cases, changes.patch(None), original
        )
        operations: list[Operation[str]] = []

        for path, data in sorted(rendered.items()):
            name = path.relative_to(root).as_posix() if self.folder else self.name
            target = f"{self.canonical}/{name}" if self.folder else self.canonical
            before = self.files.get(name)

            if data is None:
                if before is not None:
                    operations.append(Delete(target, before[1]))
            elif before is None:
                operations.append(Write(target, data.decode(), "create"))
            else:
                member, stat = before
                current = self._read(member) if original is None else original

                if current != data:
                    operations.append(Write(target, data.decode(), "replace", stat))

        reasons = tuple(
            ChangeReason(change.op, change.key, change.reason)
            for change in changes.items
        )

        return Changeset(tuple(operations), reasons, self.revision)


def _resolve(paths: tuple[SearchPath, ...], path: str) -> tuple[SearchPath, str, Path]:
    """The search path, local path, and absolute path of the case base at *path*.  Blocking.

    Raises:
        Retry: When *path* names nothing accessible.
    """
    resolved = resolve_accessible_file(paths, path)

    if resolved is None or not resolved[2].exists():
        # Raises the refusal a file reader owes, naming the roots or a near miss.
        _ = resolve_file_or_retry(paths, path)
        raise Retry(f"'{path}' is no case base.")

    return resolved


def _listing(paths: tuple[SearchPath, ...], path: str, limits: Limits) -> Listing:
    """Stat the visible files of the case base at *path*.  Blocking.

    Raises:
        Retry: When it is no accessible case base.
        cbrkit.errors.Refused: When it is too large.
    """
    sp, local, absolute = _resolve(paths, path)
    canonical = sp.mount.render(local)
    folder = absolute.is_dir()

    if not is_casebase(absolute):
        raise Retry(
            f"'{canonical}' is no case base. Case bases are "
            f"{', '.join(sorted(SUFFIXES))} files and folders of "
            f"{' or '.join(sorted(FOLDER_SUFFIXES))} files."
        )

    entries = (
        _members(sp, local, absolute, limits)
        if folder
        else [(absolute, ContentStat.from_path(absolute))]
    )
    files = {
        member.relative_to(absolute).as_posix() if folder else member.name: (
            member,
            member_stat,
        )
        for member, member_stat in entries
    }

    limits.check_bytes(sum(stat.size for _path, stat in files.values() if stat))

    return Listing(canonical, sp, absolute, folder, files)


def matches_revision(sp: SearchPath, revision: CaseRevision[str]) -> bool:
    """Check folder membership and member stats with the caller's current filters."""
    try:
        listing = _listing((sp,), revision.folder, Limits(max_cases=LIMITS.max_cases))
    except (Error, Retry, OSError):
        return False

    return listing.revision == revision


def _unbound(path: str, exc: Unbound) -> str:
    return (
        f"The similarity configuration of '{path}' cannot be used: {exc}. Hivegent "
        f"binds the embedder '{EMBEDDER}', with a chat model configured the "
        f"language model '{LANGUAGE_MODEL}', and with a decision model configured "
        f"the model '{DECISION_MODEL}', which fills decisions such as the measure 'fit'."
    )


async def open_listed(
    paths: tuple[SearchPath, ...], path: str, host: CaseHost
) -> tuple[CaseBase, Listing]:
    """The case base at *path* with its listing, whose files are read only if the cache holds no case base of their stats.

    Raises:
        Retry: When it is no accessible case base, too large, or cannot be read or bound.
    """
    bound = await host.bind()

    def build(listing: Listing) -> tuple[Loaded[Any], System[Any, Any]]:
        loaded = load(
            listing.read,
            folder=listing.folder,
            limits=host.limits,
            embedder=bound.embedder,
            cache=host.cache,
            key=listing.key(),
        )

        return loaded, System.from_loaded(
            loaded, bound.embedders, bound.models, host.limits
        )

    try:
        listing = await anyio.to_thread.run_sync(_listing, paths, path, host.limits)
        loaded, system = await anyio.to_thread.run_sync(build, listing)
    except Unbound as exc:
        raise Retry(_unbound(path, exc)) from exc
    except Error as exc:
        raise Retry(f"'{path}' cannot be read as a case base: {exc}") from exc

    return CaseBase(listing.canonical, system, loaded), listing


async def open_case_base(
    paths: tuple[SearchPath, ...], path: str, host: CaseHost
) -> CaseBase:
    """Load the case base at *path* with its effective configuration, writing nothing.

    Args:
        paths: The search paths it is resolved against.
        path: Its full workspace path.
        host: What it may cost and the embedders and language models its configuration may name,
            the embedder an inferred configuration compares long texts with being the one named :data:`EMBEDDER`,
            and where loaded case bases are kept.

    Raises:
        Retry: When it is no accessible case base, too large, or cannot be read or bound.
    """
    return (await open_listed(paths, path, host))[0]
