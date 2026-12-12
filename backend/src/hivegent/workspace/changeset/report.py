"""What a resolved changeset reports to a person approving it and to the clients following it."""

from collections.abc import Callable, Sequence
from functools import cache
from hashlib import sha256
from pathlib import Path
from typing import assert_never

from exar.helpers import canonical_json
from exar.memory import digest

from ...tools.changes import (
    MAX_DIFF_CHARS,
    MAX_SUMMARY_DIFF_CHARS,
    ChangeReason,
    ChangesetSummary,
    FileDiff,
    PathMove,
    capped_diff,
)
from ...tools.entries import ContentStat, TreeStat
from ..operations import Location, Root
from ..paths import shown_path
from .model import MakeDir, Resolved, TextEffect, Unit, UploadEffect, Vacate, vacate_of
from .plan import Plan


def _shown_files(unit: Unit) -> tuple[str, ...]:
    """The paths of *unit* a person sees go: a tree's root, an entry's files on disk.

    An entry's description and original, or its description alone when only
    its row is left of it.
    """
    if (entry := unit.entry) is None:
        return (unit.path,)

    root = unit.root.path
    present = (entry.description_path, entry.original_path)

    return tuple(
        path for path in present if path is not None and (root / path).exists()
    ) or (entry.description_path,)


def changed_paths(
    resolved: Sequence[Resolved],
    plan: Plan,
    include: Callable[[Resolved], bool],
) -> tuple[tuple[PathMove, ...], tuple[str, ...]]:
    """The paths moved and deleted by the included items.

    Blocking, and named before anything changed.  What a client follows takes
    the items of a workspace, and what an approval shows those of every root
    a person may be asked about.
    """
    moves: list[PathMove] = []
    deletes: list[str] = []

    def replaces(root: Root, path: str) -> bool:
        """Whether a file there now goes, deleted by another item."""
        hit = plan.holder(plan.vacated, root, path)
        vacate = None if hit is None else vacate_of(resolved[hit[0]].effect)

        return (
            vacate is not None
            and vacate.destination is None
            and Location(root, path).full_path.exists()
        )

    for item in resolved:
        match vacate_of(item.effect) if include(item) else None:
            case None:
                pass
            case Vacate(unit=unit, destination=None):
                deletes.extend(
                    shown_path(unit.root, path) for path in _shown_files(unit)
                )
            case Vacate(unit=unit, destination=Unit() as destination):
                moved = dict(zip(unit.files, destination.files, strict=True))
                moves.extend(
                    PathMove(
                        shown_path(unit.root, path),
                        shown_path(destination.root, moved[path]),
                        is_dir=unit.entry is None,
                        replaces=replaces(destination.root, moved[path]),
                    )
                    for path in _shown_files(unit)
                )

    return tuple(moves), tuple(deletes)


def _stamp(path: Path) -> ContentStat | TreeStat | None:
    return TreeStat.from_path(path) if path.is_dir() else ContentStat.from_path(path)


def fingerprint(resolved: Sequence[Resolved], plan: Plan) -> str:
    """Bind the whole resolved mutation to the versions of the files it touches."""
    stamp = cache(_stamp)

    def at(location: Location) -> tuple[str, str, ContentStat | TreeStat | None]:
        return location.root.store_key, location.path, stamp(location.full_path)

    def unit_files(unit: Unit) -> list[tuple[str, str, ContentStat | TreeStat | None]]:
        return [at(Location(unit.root, path)) for path in unit.files]

    effects: list[object] = []

    if plan.revision is not None:
        effects.append(("cases", plan.revision.folder.canonical, plan.revision.digest))

    for item in resolved:
        match item.effect:
            case TextEffect(target=target, content=content, origin=origin):
                effects.append(
                    ("text", at(target), digest(content), origin and at(origin))
                )
            case MakeDir(target=target):
                effects.append(("mkdir", at(target)))
            case Vacate(unit=source, destination=destination):
                effects.append(
                    (
                        "vacate",
                        unit_files(source),
                        destination and unit_files(destination),
                    )
                )
            case UploadEffect(
                upload=upload, target=target, original=original, superseded=old
            ):
                effects.append(
                    (
                        "upload",
                        at(target),
                        sha256(upload.content).hexdigest(),
                        None
                        if original is None
                        else (original[0], sha256(original[1]).hexdigest()),
                        old and unit_files(old),
                    )
                )
            case _:
                assert_never(item.effect)

    written = [at(path) for path in plan.written.values()]
    evicted = [unit_files(unit) for unit in plan.evicted]

    return digest(canonical_json((effects, written, evicted)).decode())


def summarize(
    resolved: Sequence[Resolved], plan: Plan, reasons: tuple[ChangeReason, ...]
) -> ChangesetSummary:
    """What *resolved* does as a person approving it reads it, before anything changed.

    A direct folder's change is never put to a person, so it is left out.
    """
    moves, deletes = changed_paths(resolved, plan, lambda item: item.shown)
    creates: list[FileDiff] = []
    updates: list[FileDiff] = []
    mkdirs: list[str] = []
    budget = MAX_SUMMARY_DIFF_CHARS

    for item in resolved:
        match item.effect:
            case _ if not item.shown:
                pass
            case TextEffect(target=target, current=current, content=content):
                shown = target.canonical
                diff = capped_diff(shown, current, content, min(budget, MAX_DIFF_CHARS))
                budget -= len(diff)
                (creates if current is None else updates).append(FileDiff(shown, diff))
            case MakeDir(target=target):
                mkdirs.append(target.canonical)
            case Vacate():
                pass

    return ChangesetSummary(
        fingerprint(resolved, plan),
        tuple(creates),
        tuple(updates),
        moves,
        deletes,
        tuple(mkdirs),
        reasons,
    )
