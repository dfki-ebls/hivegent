"""Routes for case bases: their similarity configuration and test queries.

A case base is addressed by its canonical workspace path like any document.
Its configuration is inferred from its data in memory (see
:mod:`hivegent.tools.cases`), so reading and querying one write nothing.
"""

import anyio.to_thread
from cbrkit.errors import Error
from cbrkit.model import Hit
from cbrkit.system import RETRIEVE
from exar.errors import Retry
from fastapi import APIRouter, HTTPException
from pydantic import Field, JsonValue, ValidationError
from pydantic_core import to_jsonable_python

from ...auth import CurrentUser
from ...cases import case_host
from ...reach import Reach
from ...shared.models import ApiModel
from ...store import User
from ...tools.base import SearchPath
from ...tools.cases import CaseBase, CaseHost, example, open_case_base
from ..rate_limit import GENERATION_LIMIT

__all__ = ["router"]

router = APIRouter()


type Key = int | str
"""The key of a case of a case base file, its position or its name."""

type CaseMatch = Hit[Key, JsonValue, float]
"""A case of a ranking with its similarity as its score and why, its value as JSON."""


class CaseBaseResponse(ApiModel, frozen=True):
    """A case base with the configuration inferred from its data that a query is ranked by."""

    path: str = Field(description="Canonical path of the case base")
    count: int = Field(description="Number of cases")
    graphs: bool = Field(description="Whether the cases are graphs")
    config: dict[str, JsonValue] = Field(
        description="The configuration inferred from the data, a `cbrkit.spec.Config`"
    )
    query_schema: dict[str, JsonValue] = Field(
        description="JSON Schema of a query, every attribute optional"
    )


class CaseQueryRequest(ApiModel, frozen=True):
    """An example to rank the cases by, exactly one of the three."""

    query: dict[str, JsonValue] | None = Field(
        default=None, description="A partial record, or an inline graph"
    )
    query_path: str | None = Field(
        default=None, description="A BPMN or cbrkit graph file"
    )
    query_key: str | None = Field(default=None, description="A case of the case base")
    limit: int = Field(default=5, ge=1, le=50)


class CaseQueryResponse(ApiModel, frozen=True):
    """The most similar cases, each with its explanation."""

    matches: list[CaseMatch]
    query: JsonValue = Field(
        default=None, description="The query graph, none for a record"
    )


def _match[V](hit: Hit[Key, V]) -> CaseMatch:
    return Hit(
        key=hit.key,
        value=to_jsonable_python(hit.value),
        score=float(hit.score),
        explanation=hit.explanation,
    )


def _bad_request(exc: Error | Retry) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _paths(user: User) -> tuple[SearchPath, ...]:
    return Reach(user, {}).search_paths()


async def _open(
    paths: tuple[SearchPath, ...], filepath: str, host: CaseHost
) -> CaseBase:
    try:
        return await open_case_base(paths, filepath, host)
    except Retry as exc:
        raise _bad_request(exc) from exc


@router.post("/case-bases/query/{filepath:path}", dependencies=[GENERATION_LIMIT])
async def query_case_base(
    filepath: str, request: CaseQueryRequest, user: CurrentUser
) -> CaseQueryResponse:
    """Rank the cases of a case base by their similarity to an example."""
    host = case_host()
    paths = _paths(user)
    case_base = await _open(paths, filepath, host)
    system = case_base.system

    try:
        query, query_key = await example(
            paths, host.limits, request.query, request.query_path, request.query_key
        )
        arguments = RETRIEVE.bind(system).arguments(
            {"query": query, "key": query_key, "limit": request.limit, "explain": True}
        )

        # Rank and display the query from the same snapshot.
        ranking = await system.retrieve(**arguments)
    except (Retry, Error) as exc:
        raise _bad_request(exc) from exc
    except ValidationError as exc:
        detail = (
            "query_key is no key of the case base"
            if any(error["loc"] == ("key",) for error in exc.errors())
            else f"Malformed query: {exc}"
        )

        raise HTTPException(status_code=400, detail=detail) from exc

    shown = None

    if case_base.graphs:
        key = arguments["key"]
        shown = to_jsonable_python(
            arguments["query"] if key is None else case_base.cases.get(key)
        )

    return CaseQueryResponse(
        matches=[_match(hit) for hit in ranking.hits],
        query=shown,
    )


@router.get("/case-bases/{filepath:path}")
async def get_case_base(filepath: str, user: CurrentUser) -> CaseBaseResponse:
    """A case base with the configuration inferred from its data."""
    case_base = await _open(_paths(user), filepath, case_host())
    query_schema = await anyio.to_thread.run_sync(case_base.loaded.query_schema)

    return CaseBaseResponse(
        path=case_base.path,
        count=len(case_base.cases),
        graphs=case_base.graphs,
        config=case_base.config.model_dump(mode="json"),
        query_schema=query_schema,
    )
