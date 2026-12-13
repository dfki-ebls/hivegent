"""Applying a changeset, committing it all or nothing.

:func:`apply_changeset` commits a changeset all or nothing:

1. Resolve every item and convert the uploads and the text originals whose
   markdown projection has to be regenerated, concurrently and without any
   lock, which is skipped when no item uploads or writes a workspace original.
2. Take the locks of every root involved, in ``store_key`` order, so the tasks
   writing one folder (a tool, a program, a spilled result) check and write it
   one at a time.
3. Resolve again, so every text item is derived and every basis, path, filter,
   and quota checked under the locks, and refuse with a 409 when what an item
   converted in step 1 replaces changed meanwhile.
4. Install every file change through one rename journal in a worker thread,
   staged beside every root it changes so each step stays a rename, the
   converted files already ahead of the locks, and apply every row change in
   one SQL transaction, the row of every projection to index among them, so a
   failure in either restores the files and rolls the transaction back.  Deleted and moved units, and the
   files a quota evicts, leave first, deepest first, a moved one parked in the
   staging area with its rows on a temporary stem.  The moved ones then land,
   shallowest first, and the writes and new directories follow.  Rows are only
   ever updated, never recreated, so a moved document keeps its id and its
   embeddings, and the temporary stem (:data:`_PARK_STEM`) exists only inside
   that transaction.  A replaced entry's kept rows take its new metadata in
   that transaction too, so they never name files it no longer has.  The
   journal is logged to disk ahead of every step, so the boot rolls back a
   commit a crash interrupted, and a rollback that failed keeps the staging
   area for the boot to finish.
5. Release the locks, remove the staging area with the journal, and announce
   the commit once to every client following a workspace it changed, with
   those workspaces and the paths it moved and deleted, while search catches
   up with the next step.
6. Index the final projections, keeping chunks for unchanged text and
   chunkers, each landing under the locks only for its write and only while
   its entry still holds what it indexed (:mod:`hivegent.workspace.indexing`).
   Entries run concurrently, each after its assets.

It returns one report per item next to a
:class:`~hivegent.tools.changes.WorkspaceChanged` with those workspaces and paths,
read off the resolved items under the locks, so the caller and the
announcement hold the same record.  A failure in
the last step leaves the new files in place without their chunks, which a
``content_digest`` other than the content's marks for the startup reconcile,
and raises :class:`IndexingFailed`.
A caller's own row write (``record``) joins the transaction of step 4, whose id
the journal names before it commits (:mod:`hivegent.db.changes`), so the files
follow the rows whether a crash or a lost acknowledgement beat the journal's commit.
"""

import logging
import os
import shutil
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Self

import anyio
import anyio.to_thread
from exar.helpers import gather, new_id, shielded
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import settings
from ...db import changes as db_changes
from ...db import documents as db_documents
from ...db import engine as db_engine
from ...metadata import EntryMetadata
from ...shared.tree import tree
from ...store import WritableWorkspace
from ...tools.changes import CaseRevision, ChangeRefused, Edit, WorkspaceChanged, Write
from ...tools.entries import (
    ContentStat,
    EntryPaths,
    Part,
    repoint_asset_refs,
    stem_path_from_reference,
)
from ...workspace_events import announce_workspace_changed
from ..documents import decode_existing
from ..indexing import (
    Pending,
    description_stat,
    index_projection,
    sync_entries_from_disk,
    upsert_pending,
)
from ..locks import locked
from ..metadata import current_entry_metadata
from ..operations import Item, Location, Root, Upload, locations
from ..paths import (
    STAGE_PREFIX,
    Journal,
    WorkspaceChange,
    shown_path,
    write_markdown_file,
    write_workspace_file,
)
from ..prepare import ConversionCutShort, PreparedUpload, prepare_upload
from .model import (
    MakeDir,
    Resolved,
    TextEffect,
    Unit,
    UploadEffect,
    Vacate,
    depth,
    vacate_of,
)
from .plan import Plan
from .report import changed_paths
from .report import fingerprint as fingerprint_of
from .resolve import resolve_all
from .rules import changed_meanwhile, changed_since_approved

__all__ = [
    "AppliedChangeset",
    "ApprovalRefused",
    "IndexingFailed",
    "RowChange",
    "Wipe",
    "apply_changeset",
    "commit_change",
    "logger",
]

logger = logging.getLogger(__name__)

_PARK_STEM = ".changeset-park"
"""The stem a moved unit's rows wait on between leaving and landing.

Never on disk: the rows pass through it inside the one transaction that moves
them, so no listing, index, or reconcile can meet it.
"""


@dataclass(slots=True, frozen=True)
class AppliedChangeset:
    """What the gateway committed.

    Attributes:
        reports: One human-readable report per operation, in order, for the
            tool or person that asked.
        changed: The workspaces it changed and the paths it moved and
            deleted, as resolved, the record the commit announces.
    """

    reports: tuple[str, ...]
    changed: WorkspaceChanged


type _Converting = TextEffect | UploadEffect
"""An item whose projection is converted ahead of the locks."""


@dataclass(slots=True, frozen=True)
class _Converted:
    """An item's projection, converted ahead of the locks from *effect*."""

    store: WritableWorkspace
    effect: _Converting
    prepared: PreparedUpload
    original: tuple[str, bytes] | None
    """The original written beside the projection, if any."""
    modified_at: datetime | None = None
    """When the content last changed, now when unknown."""

    @property
    def stem_path(self) -> str:
        """The stem of the entry it lands."""
        return stem_path_from_reference(self.effect.target.path)


@dataclass(slots=True, frozen=True)
class _Indexing:
    """A projection on disk awaiting its chunks, with the stat it was written at."""

    store: WritableWorkspace
    description_path: str
    markdown: str
    stat: ContentStat | None
    entry_metadata: EntryMetadata | None = None
    """``None`` for a text write, whose row, else its files, supply it at index time."""


async def _convert(item: tuple[WritableWorkspace, _Converting]) -> _Converted:
    """Run an upload's bytes, or a text original's new ones, through the upload conversion.

    A text original goes through the same pipeline as an upload of the edited
    file, so the projection left behind is byte for byte the one uploading it
    would produce, and a failed conversion leaves the previous entry untouched,
    but for one cut short, which drops its stale projection (:func:`_drop_stale`).
    """
    store, effect = item
    stem = stem_path_from_reference(effect.target.path)
    held = await description_stat(store, stem)

    try:
        return await _converted(store, effect)
    except ConversionCutShort:
        await _drop_stale(store, stem, held)
        raise


async def _converted(store: WritableWorkspace, effect: _Converting) -> _Converted:
    if isinstance(effect, UploadEffect):
        upload, original = effect.upload, effect.original
        prepared = await prepare_upload(
            store,
            effect.target.path,
            upload.content,
            origin=effect.origin,
            original_path=None if original is None else original[0],
            ctx=upload.progress,
        )

        return _Converted(store, effect, prepared, original, upload.modified_at)

    path, data = effect.target.path, effect.data
    # A carried original keeps the rows it has until the move lands them here.
    origin = effect.origin
    metadata = None

    if origin is not None and (holder := origin.root.store) is not None:
        async with db_engine.session() as s:
            metadata = await db_documents.get_entry_metadata(holder, origin.path, s=s)

    prepared = await prepare_upload(
        store,
        path,
        data,
        origin=metadata.origin if metadata else "imported",
        original_path=path,
        ctx=None,
    )

    return _Converted(store, effect, prepared, (path, data))


type RowChange = Callable[[AsyncSession], Awaitable[object]]
"""One row write, run inside the changeset's single transaction."""


class ApprovalRefused(ChangeRefused):
    """A missing or invalid approval for the resolved changeset."""


class IndexingFailed(Exception):
    """A changeset committed, but chunking or indexing what it wrote failed.

    The files and rows stand, and a ``content_digest`` other than the content's marks what the
    startup reconcile indexes, so a caller must not retry the changeset.
    """

    def __init__(self, applied: AppliedChangeset) -> None:
        super().__init__("Indexing a committed changeset failed")
        self.applied = applied


def _stage_converted(staging: Path, converted: _Converted) -> list[WorkspaceChange]:
    """Write a converted entry's files under *staging*, returning the swap to make.

    Nothing live is touched: the returned changes name each workspace path the
    entry replaces, its description and ``.assets`` directory always among them,
    by the new one or by nothing, so a reconversion never keeps a stale asset
    and an original the model could not describe keeps no stale description.
    """
    prepared, stem = converted.prepared, converted.stem_path
    description, assets_dir = Part(stem, "description").path, Part(stem, "assets").path
    changes = [
        WorkspaceChange(
            description, None if prepared.main is None else staging / description
        )
    ]

    for asset in prepared.assets:
        write_workspace_file(staging, asset.path, asset.data, sync_folder=False)

    for entry in prepared.entries:
        write_markdown_file(
            staging, entry.description_path, entry.markdown, sync_folder=False
        )

    has_assets = bool(prepared.assets or prepared.asset_entries)
    changes.append(
        WorkspaceChange(assets_dir, staging / assets_dir if has_assets else None)
    )

    if converted.original is not None:
        path, data = converted.original
        changes.append(
            WorkspaceChange(
                path, write_workspace_file(staging, path, data, sync_folder=False)
            )
        )

    if (modified_at := converted.modified_at) is not None:
        for change in changes:
            if change.staged_path is not None:
                _date_tree(change.staged_path, modified_at)

    return changes


def _date_tree(path: Path, modified_at: datetime) -> None:
    """Date *path* and everything below it at *modified_at*."""
    timestamp = modified_at.timestamp()

    for entry in tree(path):
        os.utime(entry, (timestamp, timestamp))


def _stage_all(
    converted: Mapping[int, _Converted], journal: Journal
) -> dict[int, list[WorkspaceChange]]:
    """Stage every converted entry's files ahead of the locks, in the staging area the journal names first.

    Blocking.
    """
    journal.begin()

    return {
        index: _stage_converted(_new_area(journal) / str(index), done)
        for index, done in converted.items()
    }


def _new_area(journal: Journal) -> Path:
    """Where a commit stages the files it lands."""
    return journal.staging / "new"


def _install_converted(
    converted: _Converted, staged: Iterable[WorkspaceChange], journal: Journal
) -> list[_Indexing]:
    """Install a converted entry's staged files, returning its projections in index order.

    Assets come first and the entry last, so the markdown that references the
    assets is only indexed once their own entries are.
    """
    workspace = converted.store.path

    for change in staged:
        journal.apply(workspace, change)

    prepared = converted.prepared

    return [
        _Indexing(
            converted.store,
            entry.description_path,
            entry.markdown,
            ContentStat.from_path(workspace / entry.description_path),
            entry.entry_metadata,
        )
        for entry in prepared.entries
    ]


def _install_text(
    effect: TextEffect, journal: Journal, staging: Path
) -> list[_Indexing]:
    """Install a text item's file as it is, returning its projection to index.

    A plain file is indexed nowhere.
    """
    target, store = effect.target, effect.store
    live = target.full_path
    journal.install(
        write_workspace_file(staging, target.path, effect.data),
        live,
    )

    if store is None or not effect.indexed:
        return []

    stat = ContentStat.from_path(live)

    return [_Indexing(store, target.path, effect.content, stat)]


def _converted_rows(converted: _Converted) -> list[RowChange]:
    """Drop the rows of asset descriptions absent from the new projection, and restamp the rest.

    Its own row goes too when the new original has no description to keep it.
    """
    match converted.effect:
        case UploadEffect(replacing=False, superseded=None) | TextEffect(current=None):
            return []
        case _:
            pass

    store, stem = converted.store, converted.stem_path

    if converted.prepared.main is None:
        entry = EntryPaths(stem, frozenset({"description", "assets"}))

        return [lambda s: _remove_entry_rows(s, store, entry)]

    assets = Part(stem, "assets").path
    keep = tuple(entry.entry_metadata.stem_path for entry in converted.prepared.entries)

    return [lambda s: db_documents.delete_subtree(store, assets, keep=keep, s=s)]


type _Pendings = dict[tuple[str, str], Pending]
"""The row of each projection to index, by store key and description path."""


def _upsert_rows(pending: Sequence[Sequence[_Indexing]], rows: _Pendings) -> RowChange:
    """Upsert the row of every projection to index into *rows*, so a move before its chunks land carries it.

    A text write takes the metadata of its row, else of its files.
    """

    async def upsert(s: AsyncSession) -> None:
        for item in (item for group in pending for item in group):
            store, path = item.store, item.description_path
            entry = item.entry_metadata or await current_entry_metadata(
                store, path, s=s
            )
            rows[store.store_key, path] = await upsert_pending(
                store, entry, item.markdown, item.stat, s=s
            )

    return upsert


def _move_rows(source: Unit, destination: Unit) -> list[RowChange]:
    """Re-key a unit's rows, which keeps their ids, and so their chunks.

    A plain file has none.
    """
    origin, target = source.root.store, destination.root.store

    if origin is None or target is None:
        return []

    if source.entry is None:
        return [
            lambda s: db_documents.move_subtree(
                origin, source.path, target, destination.path, s=s
            )
        ]

    changes: list[RowChange] = [
        lambda s: db_documents.move_document(
            origin, source.path, target, destination.path, s=s
        )
    ]
    old, new = source.entry.assets_dir, destination.paths.path("assets")

    if old is not None:
        changes.append(
            lambda s: db_documents.move_subtree(origin, old, target, new, s=s)
        )

    return changes


async def _remove_entry_rows(
    s: AsyncSession, store: WritableWorkspace, entry: EntryPaths
) -> None:
    """Drop an entry's row and its asset rows inside the caller's transaction."""
    await db_documents.delete_document(store, entry.description_path, s=s)

    if entry.assets_dir:
        await db_documents.delete_subtree(store, entry.assets_dir, s=s)


type _Park = tuple[Path, Unit]
"""Where a moved unit waits between leaving and landing: its files' directory, its rows' stem."""


def _park(unit: Unit, journal: Journal, park: _Park) -> list[RowChange]:
    """Park a move's files in a staging directory and its rows on a stem."""
    parked, stem = park
    workspace = unit.root.path

    for path in unit.files:
        if journal.anchor.lexists(workspace / path):
            journal.rename(workspace / path, parked / PurePosixPath(path).name)

    return _move_rows(unit, stem)


def _remove_rows(unit: Unit) -> list[RowChange]:
    """Drop the rows of a deleted entry or tree. A plain file has none."""
    owner, entry = unit.root.store, unit.entry

    if owner is None:
        return []

    if entry is not None:
        return [lambda s: _remove_entry_rows(s, owner, entry)]

    return [lambda s: db_documents.delete_subtree(owner, unit.path, s=s)]


@dataclass(slots=True, frozen=True)
class _Landed:
    """Units a move landed in another workspace, the rows at *stems* and below *below*.

    The rows still pending there lose their chunks with the move, so its
    readers never find text the files no longer hold, and are indexed there
    once it committed, since the indexing begun in the old workspace lets them go.
    """

    store: WritableWorkspace
    stems: tuple[str, ...]
    below: tuple[str, ...]

    @classmethod
    def of(cls, unit: Unit, destination: Unit) -> Self | None:
        """What a move of *unit* to *destination* lands in another workspace, ``None`` within one or for plain files."""
        origin, target = unit.root.store, destination.root.store

        if origin is None or target is None or origin == target:
            return None

        if unit.entry is None:
            return cls(target, (), (destination.path,))

        assets = (destination.paths.path("assets"),) if unit.entry.assets_dir else ()

        return cls(target, (destination.path,), assets)

    async def drop(self, s: AsyncSession) -> None:
        """Drop the chunks of the pending rows in the transaction of the move."""
        await db_documents.drop_pending_chunks(self.store, self.stems, self.below, s=s)

    async def index(self) -> None:
        """Index the pending rows once the move committed, a failure logged per entry and left to the startup reconcile."""
        stems = await db_documents.pending_stems(self.store, self.stems, self.below)

        if stems:
            _ = await sync_entries_from_disk(
                self.store, [Part(stem, "description").path for stem in stems]
            )


def _land(
    unit: Unit, destination: Unit, journal: Journal, park: _Park, staging: Path
) -> tuple[list[RowChange], list[_Indexing]]:
    """Move a parked unit's files and rows to *destination*, returning the projection to reindex.

    The description addresses its payload as ``<stem>.assets/...``, so its
    references follow a changed basename, and its chunks with them.
    """
    parked, stem = park
    workspace = destination.root.path
    names = PurePosixPath(unit.path).name, PurePosixPath(destination.path).name
    entry = unit.entry
    description = entry.description_path if entry and entry.assets_dir else None
    reindex: list[_Indexing] = []

    for old, new in zip(unit.files, destination.files, strict=True):
        held = parked / PurePosixPath(old).name

        if not journal.anchor.lexists(held):
            continue

        if old == description and names[0] != names[1]:
            text = decode_existing(held, shown_path(unit.root, old)).text
            repointed = repoint_asset_refs(text, *names)
            staged = write_workspace_file(staging, new, repointed.encode("utf-8"))
            # Repointed references leave the content as it was, so its date stays.
            shutil.copystat(held, staged)
            journal.install(staged, workspace / new)

            if (store := destination.root.store) is not None:
                reindex.append(
                    _Indexing(
                        store, new, repointed, ContentStat.from_path(workspace / new)
                    )
                )
        else:
            journal.rename(held, workspace / new)

    return _move_rows(stem, destination), reindex


@dataclass(slots=True)
class _Installed:
    """The commit receipt, projections to index, row changes and units moved across workspaces."""

    applied: AppliedChangeset
    pending: list[list[_Indexing]] = field(default_factory=list[list[_Indexing]])
    rows: list[RowChange] = field(default_factory=list[RowChange])
    landed: list[_Landed] = field(default_factory=list[_Landed])


def _install_files(
    resolved: Sequence[Resolved],
    plan: Plan,
    scopes: tuple[str, ...],
    converted: Mapping[int, _Converted],
    staged: Mapping[int, Iterable[WorkspaceChange]],
    journal: Journal,
) -> _Installed:
    """Land every item's files, returning the projections to index and the row changes to make.

    Blocking, and the caller's journal restores the files on failure.  The
    files a quota evicts leave with the deletes.  The journal is begun by :func:`_stage_all`.
    """
    # Name the moves and deletes while all original paths still exist.
    changed = WorkspaceChanged(
        scopes, *changed_paths(resolved, plan, lambda item: item.indexed)
    )
    reports = tuple(item.report for item in resolved)
    installed = _Installed(AppliedChangeset(reports, changed))
    rows, pending = installed.rows, installed.pending
    staging = _new_area(journal)
    vacates = (
        *(
            (index, vacate)
            for index, item in enumerate(resolved)
            if (vacate := vacate_of(item.effect)) is not None
        ),
        *(
            (i, Vacate(unit, None))
            for i, unit in enumerate(plan.evicted, len(resolved))
        ),
    )
    vacating = sorted(vacates, key=lambda pair: depth(pair[1].unit.path), reverse=True)
    moving: list[tuple[int, Unit, Unit, _Park]] = []
    # Rows wait on a stem no document has, so a swap never meets itself.
    token = f"{_PARK_STEM}/{new_id()}"

    for index, effect in vacating:
        unit = effect.unit

        if effect.destination is None:
            for path in unit.files:
                journal.remove(unit.root.path / path)

            # A superseding upload updates its rows with the new projection.
            if index not in converted:
                rows += _remove_rows(unit)

            continue

        park = (
            staging / "park" / str(index),
            unit.at(unit.root, f"{token}/{index}"),
        )
        rows += _park(unit, journal, park)
        moving.append((index, unit, effect.destination, park))

    moving.sort(key=lambda move: depth(move[2].path))

    for index, unit, destination, park in moving:
        landed, reindex = _land(unit, destination, journal, park, staging / str(index))
        rows += landed

        if reindex:
            pending.append(reindex)

        if (moved := _Landed.of(unit, destination)) is not None:
            rows.append(moved.drop)
            installed.landed.append(moved)

    for index, item in enumerate(resolved):
        match item.effect:
            case TextEffect() | UploadEffect() if index in converted:
                pending.append(
                    _install_converted(converted[index], staged[index], journal)
                )
                rows += _converted_rows(converted[index])
            case TextEffect() as effect:
                pending.append(_install_text(effect, journal, staging / str(index)))
            case MakeDir(target=target):
                journal.mkdir(target.full_path)
            case Vacate():
                pass

    return installed


@asynccontextmanager
async def _journaled(roots: Iterable[Root]) -> AsyncGenerator[Journal]:
    """The journal of a change to *roots*, closed on leaving, see :func:`_commit_journaled`.

    It stages and parks beside every root it changes, so each step stays a
    rename, in an area named afresh per change and created by the first step
    that stages into it.  Leaving removes that area, unless the change is kept.
    """
    parent = os.path.commonpath([root.path.parent for root in roots])
    journal = Journal(Path(parent, f"{STAGE_PREFIX}{new_id()}"))

    try:
        yield journal
    finally:
        _ = await anyio.to_thread.run_sync(journal.close)


async def _index_one(item: _Indexing, rows: _Pendings) -> Exception | None:
    """Index one projection, returning its failure rather than raising it, so the others go on."""
    try:
        await index_projection(
            item.store, rows[item.store.store_key, item.description_path]
        )
    except Exception as exc:
        logger.warning(
            "Indexing %s/%s failed",
            item.store.store_key,
            item.description_path,
            exc_info=True,
        )

        return exc

    return None


async def _index_entry(
    projections: Sequence[_Indexing], rows: _Pendings
) -> Exception | None:
    """Index one entry's projections, its assets concurrently before itself, returning the first failure."""
    *assets, entry = projections
    failures = [
        *await gather(lambda asset: _index_one(asset, rows), assets),
        await _index_one(entry, rows),
    ]

    return next((failure for failure in failures if failure is not None), None)


async def _index_all(
    pending: Sequence[Sequence[_Indexing]], rows: _Pendings
) -> Exception | None:
    """Index each entry's final projections concurrently, returning the first failure.

    One failure does not strand the rest without chunks, since every projection has its turn.
    """
    # A write after a move can supersede the moved description's repointed text.
    final = {
        (item.store, item.description_path): item for group in pending for item in group
    }
    groups = (
        [item for item in group if final[item.store, item.description_path] is item]
        for group in pending
    )
    failures = await gather(
        lambda group: _index_entry(group, rows),
        filter(None, groups),
        limit=settings.jobs.max_concurrency,
    )

    return next((failure for failure in failures if failure is not None), None)


async def _rows_committed(journal: Journal) -> bool | None:
    """Whether the rows of a change that failed committed nonetheless, as when only the acknowledgement was lost.

    None when PostgreSQL cannot tell, since the rows may have committed all the same.
    """
    if journal.xid is None:
        return False

    try:
        return await db_changes.committed(journal.xid)
    except Exception:
        logger.warning(
            "Cannot ask whether transaction %s committed", journal.xid, exc_info=True
        )

        return None


async def _commit_journaled[T](
    journal: Journal, install: Callable[[], Awaitable[tuple[T, Sequence[RowChange]]]]
) -> T:
    """Run *install*, which changes files through *journal* and returns the rows to change with them, and commit both.

    The rows commit in one transaction the journal names before it commits,
    so the files follow the rows whatever cuts it short.  A failure rolls the
    files back unless the rows committed nonetheless, and leaves a change it
    cannot settle kept, all under the caller's locks.

    Returns:
        What *install* returned beside the rows.
    """
    try:
        result, rows = await install()

        if rows:
            async with db_engine.session() as s:
                for change in rows:
                    await change(s)

                # Named before the commit, so the files can follow the rows whatever cuts it short.
                await anyio.to_thread.run_sync(
                    journal.prepare, await db_changes.transaction_id(s)
                )

    except BaseException:
        match await _rows_committed(journal):
            case True:
                await anyio.to_thread.run_sync(journal.commit)
            case False:
                await anyio.to_thread.run_sync(journal.rollback)
            case None:
                # Kept as it is, for the next boot to settle once PostgreSQL answers.
                logger.error(
                    "Cannot tell whether the change staged in %s committed",
                    journal.staging,
                )

        if not journal.settled:
            await anyio.to_thread.run_sync(journal.keep)

        raise

    await anyio.to_thread.run_sync(journal.commit)

    return result


async def commit_change[S, T](
    roots: Sequence[Root],
    stage: Callable[[Journal], S],
    install: Callable[
        [Journal, S],
        Awaitable[tuple[tuple[T, WorkspaceChanged | None], Sequence[RowChange]]],
    ],
) -> T:
    """Commit a change to the files of *roots* and its rows through one journal, then announce it.

    *stage* prepares files in a worker thread ahead of the locks of *roots*,
    and *install*, given what *stage* returned, changes the files under the locks
    and returns the rows to change with them and what changed to announce,
    nothing if None, see :func:`_commit_journaled`.

    Returns:
        What *install* returned beside the rows and the change.
    """

    async def commit() -> T:
        async with _journaled(roots) as journal:
            staged = await anyio.to_thread.run_sync(stage, journal)

            async with locked(*roots):
                result, changed = await _commit_journaled(
                    journal, lambda: install(journal, staged)
                )

        if changed is not None:
            stores = {store for root in roots if (store := root.store) is not None}
            announce_workspace_changed(stores, changed)

        return result

    # Shielded as one unit through the journal's cleanup, since a cancel stops
    # no thread moving files, which a rollback would then miss.
    return await shielded(commit())


@dataclass(slots=True, frozen=True)
class Wipe:
    """A direct request to clear a workspace together with its companion folders and rows."""

    roots: tuple[Root, ...]
    changed: WorkspaceChanged
    rows: tuple[RowChange, ...]

    async def commit(self) -> AppliedChangeset:
        """Park all folders until their rows commit."""

        async def wipe(
            journal: Journal, _: None
        ) -> tuple[tuple[AppliedChangeset, WorkspaceChanged], tuple[RowChange, ...]]:
            for root in self.roots:
                await anyio.to_thread.run_sync(journal.remove, root.path)

            return (AppliedChangeset((), self.changed), self.changed), self.rows

        return await commit_change(self.roots, lambda _: None, wipe)


async def _drop_stale(
    store: WritableWorkspace, stem: str, held: ContentStat | None
) -> None:
    """Delete the description of the entry at *stem* of *store* with the chunks of it and its assets, while it is the one stated at *held*.

    So none of a projection a conversion cut short failed to replace is
    searchable or indexed again from disk, while a newer version committed
    meanwhile is untouched, and the row, pending beside the original, awaits
    the conversion a sync or an upload retries (:func:`~hivegent.workspace.indexing.sync_entries_from_disk`).
    """
    if held is None:
        return

    description = Part(stem, "description").path

    async def drop(
        journal: Journal, _: None
    ) -> tuple[tuple[None, WorkspaceChanged | None], list[RowChange]]:
        if await description_stat(store, stem) != held:
            return (None, None), []

        await anyio.to_thread.run_sync(journal.remove, store.path / description)
        changed = WorkspaceChanged(
            (store.scope.prefix,),
            deletes=(Location(Root.of(store), description).canonical,),
        )

        return (None, changed), [
            lambda s: db_documents.unindex(
                store, [stem], [Part(stem, "assets").path], s=s
            )
        ]

    await commit_change([Root.of(store)], lambda _: None, drop)


async def _commit(
    items: Sequence[Item],
    converted: Mapping[int, _Converted],
    host: bool,
    record: RowChange | None,
    fingerprint: str | None,
    revision: CaseRevision[Location] | None,
    on_commit: Callable[[], None] | None,
) -> AppliedChangeset:
    roots = [location.root for location in locations(items)]
    scopes = tuple(
        sorted({root.store.scope.prefix for root in roots if root.store is not None})
    )

    if revision is not None:
        roots.append(revision.folder.root)

    rows_to_index: _Pendings = {}

    async def install(
        journal: Journal, staged: Mapping[int, Iterable[WorkspaceChange]]
    ) -> tuple[tuple[_Installed, WorkspaceChanged], list[RowChange]]:
        resolved, plan = await resolve_all(items, host=host, revision=revision)

        if fingerprint is not None and (
            await anyio.to_thread.run_sync(fingerprint_of, resolved, plan)
            != fingerprint
        ):
            raise ApprovalRefused(
                status_code=409, detail=changed_since_approved().current
            )

        for index, done in converted.items():
            if resolved[index].effect != done.effect:
                shown = done.effect.target.canonical
                raise ChangeRefused(
                    status_code=409, detail=changed_meanwhile(shown).current
                )

        installed = await anyio.to_thread.run_sync(
            _install_files, resolved, plan, scopes, converted, staged, journal
        )
        rows = installed.rows

        if any(installed.pending):
            rows.append(_upsert_rows(installed.pending, rows_to_index))

        if record is not None:
            rows.append(record)

        return (installed, installed.applied.changed), rows

    installed = await commit_change(
        roots, lambda journal: _stage_all(converted, journal), install
    )

    if on_commit is not None:
        on_commit()

    # Outside the locks, which each landing takes again only for its write.
    failure = await _index_all(installed.pending, rows_to_index)

    for moved in installed.landed:
        await moved.index()

    if failure is not None:
        raise IndexingFailed(installed.applied) from failure

    return installed.applied


async def apply_changeset(
    items: Sequence[Item],
    *,
    host: bool = False,
    record: RowChange | None = None,
    fingerprint: str | None = None,
    revision: CaseRevision[Location] | None = None,
    on_commit: Callable[[], None] | None = None,
) -> AppliedChangeset:
    """Commit *items* all or nothing, see the module docstring for the phases.

    Args:
        items: The operations to apply, planned or as a caller spelled them,
            and the uploads among them.
        host: Whether the host commits, which may change what a root reserves
            and evict what its quota lets go to fit.
        record: A row write of the caller's own in the changeset's transaction,
            which commits with the files or not at all, and whose exception
            rolls the files back.
        fingerprint: The fingerprint the user approved, see
            :func:`~hivegent.workspace.changeset.report.fingerprint`, which
            the items must still have under the locks.
        revision: The case folder snapshot to verify under the locks.
        on_commit: Report success after the transaction and before indexing.

    Returns:
        The reports and how the workspaces changed.

    Raises:
        ChangeRefused: When the changeset is invalid (see
            :func:`plan_changeset`), or what an upload or a text original
            replaces changed while it was being converted.
        IndexingFailed: When the changeset committed but indexing what it wrote failed.
    """
    if not items:
        if record is not None:
            async with db_engine.session() as s:
                await record(s)

            if on_commit is not None:
                on_commit()

        return AppliedChangeset((), WorkspaceChanged(()))

    converted: dict[int, _Converted] = {}

    if any(_converts(op) for op in items):
        planned, _plan = await resolve_all(items, host=host, revision=revision)
        converting = {
            index: (store, effect)
            for index, item in enumerate(planned)
            if isinstance(effect := item.effect, TextEffect | UploadEffect)
            and (isinstance(effect, UploadEffect) or effect.is_original)
            and (store := effect.target.root.store) is not None
        }
        done = await gather(
            _convert, converting.values(), limit=settings.jobs.max_concurrency
        )
        converted = dict(zip(converting, done, strict=True))

    # Indexing what committed runs to completion too, which the startup
    # reconcile would only catch up on otherwise.
    return await shielded(
        _commit(items, converted, host, record, fingerprint, revision, on_commit)
    )


def _converts(op: Item) -> bool:
    """Whether *op* converts ahead of the locks: an upload, or text written to a workspace original."""
    return isinstance(op, Upload) or (
        isinstance(op, Write | Edit)
        and op.target.root.store is not None
        and Part.of(op.target.path).kind == "original"
    )
