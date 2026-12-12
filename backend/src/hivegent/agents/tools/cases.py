"""Agent tools that store cases into a case base and maintain it.

Both plan with cbrkit and land what changed like a ``run_python`` program's
changes (:func:`~.write.program_writes`): at once where no root asks,
else staged for ``apply_changes``, whose approval shows every changed file.
A dry run, their default, only plans.
"""

from collections.abc import Sequence

from exar.typing import Tool
from pydantic_ai import RunContext

from ...cases import case_host
from ...tools.cases import case_changes
from ..common import AgentTools, UserDeps
from .write import program_writes

__all__ = ["cases_tools", "cases_toolset"]


def cases_tools(ctx: RunContext[UserDeps]) -> Sequence[Tool]:
    """The tools that change case bases, for one run."""
    writes = program_writes(ctx.deps)

    return case_changes(
        writes.paths, commit=writes.commit, host=case_host(ctx.deps.llm)
    )


cases_toolset = AgentTools(factory=cases_tools, gateway=True)
"""The case base tools, every write landing through the changeset gateway."""
