"""The tool ranking a case base by example, exar's `retrieve` and `describe` tools of cbrkit over the case bases of the workspace."""

from typing import Annotated, Any

import anyio
import anyio.to_thread
from cbrkit.errors import Error, Refused
from cbrkit.io import malformed
from cbrkit.limits import Limits
from cbrkit.model.graph import Graph, from_bpmn, from_json, parse_bpmn
from cbrkit.system import Description, Outcome, System
from exar.cbrkit import CaseBaseTool, case_base_tools
from exar.errors import Retry
from exar.tools import effect
from exar.tools.common import read_bytes_or_retry
from exar.typing import ToolResult
from pydantic import Field, JsonValue
from pydantic_core import to_jsonable_python

from ..base import SearchPath, resolve_file_or_retry
from .casebase import LIMITS, CaseHost, open_case_base

__all__ = ["example", "similar_cases"]

SimilarCasesPathArg = Annotated[
    str,
    Field(
        description=(
            "Full workspace path of the case base: a CSV, XLSX, Parquet, JSON, JSON Lines, "
            "or BPMN file, or a folder of JSON or BPMN files."
        )
    ),
]

SimilarCasesQueryArg = Annotated[
    dict[str, JsonValue] | None,
    Field(
        description=(
            "The example to rank by: a partial record of the case base's attributes, "
            "or for graphs an inline graph. Omit every query argument to get the "
            "attributes and how each is compared."
        )
    ),
]

SimilarCasesQueryPathArg = Annotated[
    str | None,
    Field(
        description="Full workspace path of a BPMN or cbrkit graph file to rank graphs by."
    ),
]

SimilarCasesQueryKeyArg = Annotated[
    str | None,
    Field(
        description="Key of a case of the case base to find the cases most similar to it."
    ),
]

SimilarCasesLimitArg = Annotated[
    int, Field(description="Number of cases to return.", ge=1, le=LIMITS.max_limit)
]


def _graph_file(
    paths: tuple[SearchPath, ...], path: str, limits: Limits
) -> Graph[Any, Any, Any, Any]:
    """The graph of the BPMN or cbrkit graph file *path* of at most `Limits.max_bytes`, following no symlink.  Blocking."""
    sp, local, absolute = resolve_file_or_retry(paths, path)

    def check(size: int) -> None:
        try:
            limits.check_bytes(size)
        except Refused as exc:
            raise Retry(f"'{path}' cannot be a query: {exc}") from exc

    data = read_bytes_or_retry(sp.mount, local, path, check)

    try:
        with malformed(path):
            return (
                from_bpmn(parse_bpmn(data))
                if absolute.suffix.lower() == ".bpmn"
                else from_json(data)
            )
    except (Error, KeyError, TypeError) as exc:
        raise Retry(f"'{path}' is no BPMN or cbrkit graph file: {exc}") from exc


async def example(
    paths: tuple[SearchPath, ...],
    limits: Limits,
    query: dict[str, JsonValue] | None,
    query_path: str | None,
    query_key: str | None,
) -> tuple[dict[str, JsonValue] | None, str | None]:
    """The query and the key of a call for `retrieve`, a graph file of the workspace being an inline graph.

    Raises:
        Retry: When not exactly one of the three is given or the graph file cannot be read.
    """
    if sum(arg is not None for arg in (query, query_path, query_key)) != 1:
        raise Retry("Pass exactly one of query, query_path, and query_key.")

    if query_path is None:
        return query, query_key

    graph = await anyio.to_thread.run_sync(_graph_file, paths, query_path, limits)

    return to_jsonable_python(graph), None


def similar_cases(
    paths: tuple[SearchPath, ...], host: CaseHost
) -> CaseBaseTool[JsonValue]:
    """The tool that ranks the cases of a case base below *paths* by their similarity to an example, writing nothing.

    It is exar's `case_base_tools` over the case bases below *paths*, of which only the `describe` and `retrieve` tools are used.

    Args:
        paths: The search paths case bases and query graphs are resolved against.
        host: What one case base and one query may cost, the models the case bases are bound to, and where they are kept.
    """

    async def resolve(path: SimilarCasesPathArg) -> System[Any, Any]:
        return (await open_case_base(paths, path, host)).system

    tools = case_base_tools(resolve)

    @effect("read")
    async def similar_cases(
        path: SimilarCasesPathArg,
        query: SimilarCasesQueryArg = None,
        query_path: SimilarCasesQueryPathArg = None,
        query_key: SimilarCasesQueryKeyArg = None,
        limit: SimilarCasesLimitArg = 5,
    ) -> ToolResult[Outcome[int | str, JsonValue] | Description]:
        """Find the most similar cases of a case base by example, with why each one matched.

        Use it to find past records like a new one (offers, tickets, machines,
        projects) where "about" and "similar" matter rather than exact values,
        or processes that contain a pattern.  Every case gets a similarity in
        [0, 1], broken down by queried attribute, or by the mapping of the
        query's nodes for graphs.  Call it with only the path first to learn
        the attributes, their values, and how each is compared.
        """
        if query is None and query_path is None and query_key is None:
            return await tools["describe"](path)

        query, key = await example(paths, host.limits, query, query_path, query_key)

        return await tools["retrieve"](path, query=query, key=key, limit=limit)

    return similar_cases
