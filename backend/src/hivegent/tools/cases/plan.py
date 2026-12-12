"""Retaining and maintaining cases, planned as a changeset the host commits.

`exar.cbrkit.case_base_tools` plans on the loaded cases of the case base at
the path a call names, and `cbrkit.io.render` turns the planned changes into
the files they write, a changeset the host commits like any other write, so the
user approves exactly the files that change.
"""

from collections.abc import Mapping
from typing import Any

import anyio
import anyio.to_thread
from cbrkit.errors import Error
from cbrkit.io import render
from cbrkit.model import Changes
from exar.cbrkit import CaseBaseTool, Resolved, case_base_tools
from exar.errors import Retry
from exar.helpers import effect_of
from exar.tools import as_tool

from ..base import SearchPath
from ..changes import ChangeReason, Changeset
from ..changeset import CommitChanges, changes_report
from .casebase import CaseHost, open_listed

__all__ = ["case_changes"]

_PATH = (
    "Full workspace path of the case base to {}: a CSV, JSON, or JSON Lines "
    "file, or a folder of JSON files."
)

_DRY_RUN = (
    "Only plan the changes and write nothing. Run it first, then call again "
    "with false to make them."
)

_RETAIN = """Store accepted solutions of a problem as new cases of a case base.

The retain section of the case base's similarity configuration decides
how, by default every solution becomes a new case.  Every change comes
with its reason.  Plan with the default dry run first and show the
plan, then call again with dry_run=false, which writes the changed files
once the user approved them.
"""

_MAINTAIN = """Review a case base and merge duplicates or remove cases it does not need.

The maintain section of the case base's similarity configuration decides
what is reviewed: duplicates, the competence of every case, and the
consistency of their solutions.  Without one, it is refused.  Every
change comes with its reason.
Plan with the default dry run first and show the plan, then call again
with dry_run=false, which writes the changed files once the user
approved them.
"""


def case_changes(
    paths: tuple[SearchPath, ...],
    *,
    commit: CommitChanges,
    host: CaseHost,
) -> list[CaseBaseTool[Any]]:
    """The tools that store accepted solutions in a case base below *paths* and review its cases, merging or removing those it does not need.

    Args:
        paths: The search paths case bases are resolved against.
        commit: Writes the changeset or stages it for the user's approval.
        host: What the case bases and the run may cost, the models they are bound to, and where they are kept.
    """

    async def resolve(path: str) -> Resolved[Any]:
        case_base, listing = await open_listed(paths, path, host)
        source = case_base.config.source

        # A changeset writes text the user reviews as a diff.
        if not source.diffable or source.graphs and not source.folder:
            raise Retry(
                f"'{case_base.path}' cannot store cases. Only CSV, JSON, and JSON Lines "
                "files of records and folders of JSON files can."
            )

        async def write(changes: Changes[Any, Any]) -> str:
            # The planned files are compared with what the stats of the listing name,
            # so a change made since is refused on commit.
            files = await anyio.to_thread.run_sync(listing.read)

            try:
                rendered = await anyio.to_thread.run_sync(
                    render,
                    listing.name,
                    source,
                    case_base.cases,
                    changes.patch(None),
                    None if source.folder else files[listing.name].data,
                )
            except Error as exc:
                raise Retry(f"'{case_base.path}' refused the run: {exc}") from exc

            changeset = Changeset(
                tuple(listing.operations(files, rendered)),
                tuple(
                    ChangeReason(change.op, change.key, change.reason)
                    for change in changes.items
                ),
            )

            if not changeset.operations:
                return "Nothing was written."

            return changes_report(await commit(changeset))

        return Resolved(system=case_base.system, commit=write)

    tools = case_base_tools(resolve, dry_run=True)
    arguments: Mapping[str, str] = {"dry_run": _DRY_RUN}

    return [
        as_tool(
            tools["retain"],
            name="retain_cases",
            effect=effect_of(tools["retain"]),
            description=_RETAIN,
            arguments={
                **arguments,
                "path": _PATH.format("store the solutions in"),
                "query": "The problem the solutions solve, a partial record or a graph.",
                "solutions": "The accepted solutions to store, each a record or a graph.",
            },
            max_items=20,
        ),
        as_tool(
            tools["maintain"],
            name="maintain_case_base",
            effect=effect_of(tools["maintain"]),
            description=_MAINTAIN,
            arguments={**arguments, "path": _PATH.format("maintain")},
        ),
    ]
