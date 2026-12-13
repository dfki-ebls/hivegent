"""Similarity search over case bases and storing cases into them."""

import inspect
import threading
from dataclasses import replace
from pathlib import Path
from time import time
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import openpyxl
import pytest
from cbrkit.io import FileKey
from cbrkit.model import Changes
from cbrkit.spec import dumps
from cbrkit.system import CaseBaseCache, OperationResult, Outcome
from cbrkit.typing import Remove
from exar.errors import Retry
from exar.helpers import get_name
from exar.typing import ToolResult
from fastapi import HTTPException
from pydantic import BaseModel, JsonValue
from pydantic_core import to_jsonable_python

from hivegent import staging
from hivegent.cases import case_host
from hivegent.media import ISOLATED
from hivegent.server.routes import cases as routes
from hivegent.server.routes.cases import (
    CaseQueryRequest,
    get_case_base,
    query_case_base,
)
from hivegent.store import User
from hivegent.tools.base import Reviewed, SearchPath
from hivegent.tools.cases import (
    Bindings,
    CaseHost,
    case_changes,
    casebase,
    host_limits,
    open_case_base,
    similar_cases,
)
from hivegent.tools.cases.casebase import CaseBase, CaseValue, Listing
from hivegent.tools.changes import (
    ChangeReason,
    ChangeRefused,
    Changeset,
    Write,
    WriteApproval,
)
from hivegent.tools.changeset import AppliedChanges, ChangesetOutcome
from hivegent.workspace import Gateway
from hivegent.workspace.operations import Root
from tests.helpers import owned

_BPMN = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL" id="d">
<process id="p"><startEvent id="s" name="Start"/><task id="t" name="{task}"/>
<endEvent id="e" name="End"/><sequenceFlow id="f1" sourceRef="s" targetRef="t"/>
<sequenceFlow id="f2" sourceRef="t" targetRef="e"/></process></definitions>"""

_COLLABORATION = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL" id="d">
<collaboration id="c">
<participant id="a" name="Shop" processRef="pa"/><participant id="b" name="Bank" processRef="pb"/>
<messageFlow id="m" sourceRef="t1" targetRef="t2"/></collaboration>
<process id="pa"><startEvent id="s1"/><sendTask id="t1" name="{task}"/>
<sequenceFlow sourceRef="s1" targetRef="t1"/></process>
<process id="pb"><receiveTask id="t2" name="Receive payment"/></process></definitions>"""

_CARS = "model,price,fuel\nGolf,20000,petrol\nPolo,15000,diesel\nPassat,35000,petrol\n"


async def _unbound() -> Bindings:
    return Bindings({}, {})


def _host(cache: CaseBaseCache | None = None) -> CaseHost:
    """The host of the tests, which binds nothing and keeps case bases in *cache*."""
    return CaseHost(host_limits(), _unbound, cache or CaseBaseCache())


def _keys(
    result: ToolResult[OperationResult[FileKey, CaseValue]],
) -> list[FileKey]:
    """The keys of the cases *result* ranks."""
    assert isinstance(result.data, Outcome)

    return [hit.key for hit in result.data.hits]


async def test_workbook_cases_use_the_isolation_pool_only_on_cache_misses(
    tmp_path: Path,
) -> None:
    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["model", "price"])
    sheet.append(["Golf", 20000])
    book.save(tmp_path / "cars.xlsx")
    paths = (SearchPath.of(tmp_path),)
    host = replace(case_host(), bind=_unbound, cache=CaseBaseCache())
    assert host.executor is ISOLATED
    worker = Mock(wraps=host.executor)
    host = replace(host, executor=worker)
    first = await open_case_base(paths, "cars.xlsx", host)
    worker.submit.side_effect = TimeoutError()
    cached = await open_case_base(paths, "cars.xlsx", host)

    assert first.cases[0] == {"model": "Golf", "price": 20000}
    assert cached.loaded is first.loaded
    worker.submit.assert_called_once()

    with pytest.raises(Retry, match="worker"):
        await open_case_base(paths, "cars.xlsx", replace(host, cache=CaseBaseCache()))


async def test_ranks_records_by_example_without_writing_and_caches_by_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "cars.csv").write_text(_CARS)
    paths = (SearchPath.of(tmp_path),)
    host = _host()
    tool = similar_cases(paths, host)
    reads: list[str] = []
    read = Listing.read

    def counting(self: Listing) -> dict[str, bytes]:
        reads.append(self.canonical)

        return read(self)

    monkeypatch.setattr(Listing, "read", counting)

    schema = await tool("cars.csv")
    output = await tool("cars.csv", query={"price": 21000, "fuel": "Petrol"}, limit=2)

    keyed = await tool("cars.csv", query_key="2", limit=1)

    assert "| price | linear " in schema.text
    assert _keys(output) == [0, 2]
    assert "| 1 | 0 | 0.97 | 20000 (0.94) | petrol (1.00) | Golf |" in output.text
    assert _keys(keyed) == [0]
    assert "| query |" in keyed.text and "Passat" in keyed.text
    assert "20000 (0.17)" in keyed.text and "petrol (1.00)" in keyed.text
    assert sorted(path.name for path in tmp_path.iterdir()) == ["cars.csv"]

    first = await open_case_base(paths, "cars.csv", host)
    await open_case_base(paths, "cars.csv", host)

    # A sidecar is never read, so it neither changes the configuration nor the cache key.
    (tmp_path / "cars.csv.cbrkit.json").write_text(dumps(first.config))
    await open_case_base(paths, "cars.csv", host)

    assert reads == ["cars.csv"]

    with pytest.raises(Retry, match="unknown attributes colour"):
        await tool("cars.csv", query={"colour": "red"})

    with pytest.raises(Retry, match="Pass exactly one"):
        await tool("cars.csv", query={"price": 1}, query_key="0")


async def test_ranks_graphs_of_a_folder_without_reading_sidecars_as_cases(
    tmp_path: Path,
) -> None:
    flows = tmp_path / "flows"
    flows.mkdir()
    (flows / "ship.bpmn").write_text(_BPMN.format(task="Ship order"))
    (flows / "bill.bpmn").write_text(_BPMN.format(task="Bill customer"))
    (tmp_path / "query.bpmn").write_text(_BPMN.format(task="Ship orders"))
    tool = similar_cases((SearchPath.of(tmp_path),), _host())
    output = await tool("flows", query_path="query.bpmn")

    assert _keys(output) == ["ship.bpmn", "bill.bpmn"]
    assert "node t -> t" in output.text

    (tmp_path / "broken.bpmn").write_text("<definitions><unclosed>")

    with pytest.raises(Retry, match="no BPMN or cbrkit graph file"):
        await tool("flows", query_path="broken.bpmn")


async def test_ranks_collaborations_with_message_flows_between_pools(
    tmp_path: Path,
) -> None:
    flows = tmp_path / "flows"
    flows.mkdir()
    (flows / "pay.bpmn").write_text(_COLLABORATION.format(task="Request payment"))
    (tmp_path / "query.bpmn").write_text(_COLLABORATION.format(task="Request payment"))
    output = await similar_cases((SearchPath.of(tmp_path),), _host())(
        "flows",
        query_path="query.bpmn",
    )

    assert _keys(output) == ["pay.bpmn"]


async def test_the_route_ranks_by_the_same_tools_and_shows_the_query_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flows = tmp_path / "flows"
    flows.mkdir()
    (flows / "ship.bpmn").write_text(_BPMN.format(task="Ship order"))
    (tmp_path / "cars.csv").write_text(_CARS)
    (tmp_path / "query.bpmn").write_text(_BPMN.format(task="Ship orders"))

    host = _host()
    paths = (SearchPath.of(tmp_path),)
    monkeypatch.setattr(routes, "_paths", lambda user: paths)
    monkeypatch.setattr(routes, "case_host", lambda: host)
    loads: list[str] = []

    async def counting(
        paths: tuple[SearchPath, ...], path: str, host: CaseHost
    ) -> CaseBase:
        loads.append(path)

        return await open_case_base(paths, path, host)

    monkeypatch.setattr(routes, "open_case_base", counting)

    graphs = await query_case_base(
        "flows", CaseQueryRequest(query_path="query.bpmn"), User("u")
    )

    assert loads == ["flows"]

    keyed = await query_case_base(
        "flows", CaseQueryRequest(query_key="ship.bpmn"), User("u")
    )
    records = await query_case_base(
        "cars.csv", CaseQueryRequest(query_key="2", limit=1), User("u")
    )
    tool = await similar_cases(paths, host)("cars.csv", query_key="2", limit=1)

    assert graphs.matches[0].key == "ship.bpmn"
    assert graphs.matches[0].explanation is not None
    assert graphs.matches[0].explanation.graph is not None
    assert isinstance(graphs.query, dict) and "nodes" in graphs.query
    assert keyed.matches == [] and isinstance(keyed.query, dict)
    assert [match.key for match in records.matches] == [0] and records.query is None
    assert isinstance(tool.data, Outcome)
    [hit] = tool.data.hits
    [match] = records.matches
    assert (match.key, match.value, match.score, match.explanation) == (
        hit.key,
        to_jsonable_python(hit.value),
        float(hit.score),
        hit.explanation,
    )
    assert "| query |" in tool.text and "Passat" in tool.text

    with pytest.raises(HTTPException, match="unknown attributes"):
        await query_case_base(
            "cars.csv", CaseQueryRequest(query={"colour": "red"}), User("u")
        )

    with pytest.raises(HTTPException, match="price") as bad:
        await query_case_base(
            "cars.csv", CaseQueryRequest(query={"price": "abc"}), User("u")
        )

    assert bad.value.status_code == 400

    with pytest.raises(HTTPException, match="no key of the case base"):
        await query_case_base("cars.csv", CaseQueryRequest(query_key="red"), User("u"))


async def test_the_route_builds_the_query_schema_once_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "cars.csv").write_text(_CARS)

    host = _host()
    threads: list[int] = []
    from cbrkit.spec import case_model

    def spy(*args: Any, **kwargs: Any) -> type[BaseModel]:
        threads.append(threading.get_ident())

        return case_model(*args, **kwargs)

    monkeypatch.setattr(routes, "_paths", lambda user: (SearchPath.of(tmp_path),))
    monkeypatch.setattr(routes, "case_host", lambda: host)
    monkeypatch.setattr("cbrkit.system._loaded.case_model", spy)

    response = await get_case_base("cars.csv", User("u"))
    await get_case_base("cars.csv", User("u"))

    assert "properties" in response.query_schema
    assert len(threads) == 1 and threading.get_ident() not in threads


async def test_refuses_an_empty_query_and_notes_what_no_case_can_match(
    tmp_path: Path,
) -> None:
    rows = [(1, "petrol"), (2, "diesel")] * 2
    (tmp_path / "cars.csv").write_text(
        "price,fuel\n" + "".join(f"{p},{f}\n" for p, f in rows)
    )
    tool = similar_cases((SearchPath.of(tmp_path),), _host())

    for query in ({}, {"fuel": " ", "price": None}):
        with pytest.raises(Retry, match="names no attribute"):
            await tool("cars.csv", query=query)

    output = (await tool("cars.csv", query={"fuel": "hybrid", "price": 9})).text

    assert output.startswith("No case shares anything with the query")
    assert "Note: fuel hybrid is none of its values (diesel, petrol)" in output
    assert "Note: price 9 is above the largest value 2 of the records." in output


@pytest.mark.usefixtures("index")
async def test_retains_a_solution_through_the_workspace_gateway(tmp_path: Path) -> None:
    cars = _CARS.replace("20000", "20000.50")
    path = tmp_path / "cars.csv"
    path.write_text(cars)
    paths = (SearchPath.of(tmp_path, "~", implied=True),)
    gateway = Gateway((Root(paths[0]),))
    host = _host()
    committed: list[Changeset[str]] = []

    async def commit(changeset: Changeset[str]) -> ChangesetOutcome:
        committed.append(changeset)
        applied = await gateway.apply(changeset)

        return AppliedChanges(applied.reports)

    tools = {
        get_name(tool): tool for tool in case_changes(paths, commit=commit, host=host)
    }
    tool = tools["retain_cases"]
    parameters = inspect.signature(tool).parameters

    assert list(tools) == ["retain_cases", "maintain_case_base"]
    assert list(parameters) == ["path", "query", "solutions", "dry_run"]
    assert parameters["dry_run"].default is True
    solution: dict[str, JsonValue] = {"model": "Up", "price": 12000, "fuel": "petrol"}

    planned = await tool("cars.csv", query={"price": 12000}, solutions=[solution])

    assert committed == []
    assert "add (solution)" in planned.text
    assert path.read_text() == cars

    applied = await tool(
        "cars.csv", query={"price": 12000}, solutions=[solution], dry_run=False
    )
    [write] = committed[0].operations
    [reason] = committed[0].reasons

    assert isinstance(write, Write)
    assert reason == ChangeReason("add", None, reason.reason)
    assert reason.reason
    assert write.target == "~/cars.csv"
    assert path.read_text() == write.content == cars + "Up,12000,petrol\n"
    assert "Applied 1 change" in applied.text
    ranked = await similar_cases(paths, host)(
        "cars.csv", query={"price": 12000}, limit=1
    )

    assert _keys(ranked) == [3]

    with pytest.raises(Retry, match="does not enable maintain"):
        await tools["maintain_case_base"]("cars.csv")


@pytest.mark.parametrize("changed", ["a.json", "new.json"])
@pytest.mark.usefixtures("index")
async def test_staged_duplicate_removal_depends_on_the_whole_folder(
    tmp_path: Path, changed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "cars"
    folder.mkdir()

    for name in ("a.json", "b.json"):
        (folder / name).write_text('{"price": 100}')

    path = SearchPath.of(tmp_path, "~", policy=Reviewed())
    gateway = Gateway((Root(path),))
    base = await open_case_base((path,), "~/cars", _host())
    removal = Remove[FileKey](key="b.json", reason="duplicate")
    read = Mock(wraps=casebase.read_bytes_or_retry)
    monkeypatch.setattr(casebase, "read_bytes_or_retry", read)
    changes = base.changeset(Changes[FileKey, CaseValue](items=(removal,)))
    read.assert_not_called()

    conversation = owned("c1")
    key = await staging.stage(conversation, changes)
    staged = await staging.load_staged(conversation, key)

    assert staged is not None
    summary = await gateway.plan(staged)

    assert summary.reasons == (ChangeReason("remove", "b.json", "duplicate"),)

    with pytest.raises(ChangeRefused) as missing:
        await gateway.apply(staged)

    assert missing.value.status_code == 403
    approval = WriteApproval(uuid4(), int(time()) + 60, summary.fingerprint)
    (folder / changed).write_text('{"price": 2500}')

    with pytest.raises(ChangeRefused) as exc:
        await gateway.apply(staged, approval)

    assert exc.value.status_code == 409
    assert (folder / "b.json").read_text() == '{"price": 100}'
