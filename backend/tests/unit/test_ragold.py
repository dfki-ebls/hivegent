"""Tests for the RAGold export of a reply and the loading of RAGold archives."""

import hashlib
import io
import os
from importlib.metadata import version
from pathlib import Path
from typing import Any, get_args
from zipfile import ZipFile

import exar.eval
import jsonschema
import pytest
from exar.text import fenced
from fastapi import HTTPException
from pydantic import HttpUrl, ValidationError
from pydantic_ai.ui.vercel_ai.request_types import UIMessage
from pydantic_core import from_json, to_json
from starlette.requests import Request

from hivegent.config import settings
from hivegent.db.conversations import OwnedConversation
from hivegent.ragold import (
    Archive,
    File,
    KeyFactImportance,
    LineLocation,
    Origin,
    PassageGrade,
    QuestionType,
    RagoldCitedPassage,
    RagoldExcerpt,
    RagoldRequest,
    load,
    plain_lines,
)
from hivegent.server.routes import ragold as routes
from hivegent.server.routes.ragold import (
    cite_ragold_source,
    export_ragold_route,
    get_ragold_source,
)
from hivegent.shared.zips import member_mtime
from hivegent.store import User

from ..conftest import Configure
from ..helpers import FakeIndex, owned

SCHEMA: dict[str, Any] = from_json(
    (Path(__file__).parents[3] / "schemas" / "ragold.json").read_bytes()
)
_HTTP = Request({"type": "http", "headers": [(b"origin", b"https://hivegent.test")]})
_REPLIED_AT = "2026-01-02T03:04:05.678Z"


@pytest.fixture(autouse=True)
def _ragold(
    data_dir: Path,
    configure: Configure,
    index: FakeIndex,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enable the export over a workspace and a conversation that have no database rows."""
    _ = data_dir, index
    configure(ragold={"url": HttpUrl("https://ragold.test")})

    async def active_messages(_: OwnedConversation) -> list[UIMessage]:
        return [
            UIMessage(
                id="m1",
                role="assistant",
                parts=[],
                metadata={"pydantic_ai": {"timestamp": "2026-01-02T03:04:05.678901Z"}},
            )
        ]

    monkeypatch.setattr(routes, "active_messages", active_messages)


def _request(**changes: object) -> RagoldRequest:
    return RagoldRequest.model_validate(
        {
            "query": " What is the report about? ",
            "response": "Bees.",
            "questionType": "simple",
            "answerability": "answerable",
            "messageId": "m1",
            "keyFacts": [{"text": "Bees", "importance": "must"}],
            "documents": [
                {
                    "kind": "file",
                    "path": "~/report.md",
                    "passages": [{"text": "Wasps", "grade": "misleading"}],
                },
                {
                    "kind": "file",
                    "path": "~/notes.md",
                    "passages": [
                        {
                            "text": "Bees ",
                            "grade": "needed",
                            "location": {"type": "line", "from": 1, "to": 1},
                        }
                    ],
                },
                {"kind": "file", "path": "~/copy.md"},
                {
                    "kind": "web",
                    "url": "https://bees.test",
                    "name": "bees.test",
                    "passages": [{"text": "Bees fly", "grade": "helpful"}],
                },
            ],
        }
        | changes
    )


def _workspace(user: User) -> Path:
    workspace = user.home.path
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "report.pdf").write_bytes(b"%PDF-1.7 bees")
    (workspace / "report.md").write_text("# Report\n\n**Bees** and wasps")
    (workspace / "notes.md").write_text("Bees")
    (workspace / "copy.md").write_text("Bees")
    os.utime(workspace / "notes.md", (0, 0))
    os.utime(workspace / "copy.md", (0, 0))

    return workspace


async def _export(
    request: RagoldRequest, user: User | None = None, conversation: str = "c1"
) -> ZipFile:
    user = user or User("u")
    response = await export_ragold_route(
        owned(conversation, user), user, request, settings.ragold, _HTTP
    )
    body = io.BytesIO()

    async for chunk in response.body_iterator:
        assert isinstance(chunk, bytes)
        body.write(chunk)

    return ZipFile(body)


async def test_archive_matches_the_ragold_schema() -> None:
    """The zip ships originals once per content and web pages without file, under a schema-valid envelope."""
    _workspace(User("u"))

    with await _export(_request()) as archive:
        data = from_json(archive.read("annotations.json"))
        jsonschema.validate(
            data, SCHEMA, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        documents = data["documents"]
        by_name = {document["name"]: key for key, document in documents.items()}
        (annotation,) = data["annotations"].values()
        files = {
            name: documents[key]["file"]
            for name, key in by_name.items()
            if name != "bees.test"
        }
        notes = archive.getinfo(f"files/{files['notes.md']['sha256']}")

        assert sorted(by_name) == ["bees.test", "copy.md", "notes.md", "report.pdf"]
        assert documents[by_name["bees.test"]]["url"] == "https://bees.test/"
        assert "file" not in documents[by_name["bees.test"]]
        assert annotation["passages"][2]["documentId"] == by_name["bees.test"]
        assert annotation["passages"][0]["documentId"] == by_name["report.pdf"]
        assert files["copy.md"]["sha256"] == files["notes.md"]["sha256"]
        assert sorted(archive.namelist()) == sorted(
            [
                "annotations.json",
                *{f"files/{file['sha256']}" for file in files.values()},
            ]
        )
        assert (
            files["report.pdf"]["sha256"]
            == hashlib.sha256(b"%PDF-1.7 bees").hexdigest()
        )
        assert (notes.date_time, member_mtime(notes)) == ((1980, 1, 1, 0, 0, 0), 0)
        assert annotation["query"] == "What is the report about?"
        assert annotation["passages"][1]["text"] == "Bees"
        assert annotation["passages"][1]["location"] == {
            "type": "line",
            "from": 1,
            "to": 1,
        }
        origin = {"name": "hivegent", "version": version("hivegent-backend")}

        assert annotation["origin"] == origin | {
            "url": f"https://hivegent.test/conversations/{owned('c1').id}#m1"
        }
        assert all(document["origin"] == origin for document in documents.values())
        assert all(
            (record["createdAt"], record["updatedAt"]) == (_REPLIED_AT, _REPLIED_AT)
            for record in [annotation, *documents.values()]
        )
        assert "notes" not in annotation and "language" not in data
        assert (data["author"], data["project"]) == ("Anonymous", "Hivegent")


async def test_ids_are_stable() -> None:
    """Ids repeat for the same reply and content only, and a URL has no length cap.

    The same path of two users, a changed file, and the same reply in another conversation get new ids.
    """
    url = f"https://bees.test/{'a' * 3000}"
    request = _request(
        documents=[
            {"kind": "file", "path": "~/notes.md"},
            {
                "kind": "web",
                "url": url,
                "name": "Bees",
                "passages": [{"text": "Bees", "grade": "needed"}],
            },
        ]
    )
    exports: list[dict[str, str]] = []

    for user, conversation, notes in (
        ("u", "c1", "Bees"),
        ("u", "c1", "Bees"),
        ("v", "c1", "Bees"),
        ("u", "c1", "Wasps"),
        ("u", "c2", "Wasps"),
    ):
        (_workspace(User(user)) / "notes.md").write_text(notes)

        with await _export(request, User(user), conversation) as archive:
            data = from_json(archive.read("annotations.json"))

        jsonschema.validate(
            data, SCHEMA, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        (annotation,) = data["annotations"]
        documents = {d["name"]: key for key, d in data["documents"].items()}
        exports.append({"annotation": annotation} | documents)

    first, again, other, changed, restored = exports

    assert first == again
    assert first["Bees"] == other["Bees"] == changed["Bees"]
    assert first["notes.md"] != other["notes.md"]
    assert first["notes.md"] != changed["notes.md"] == restored["notes.md"]
    assert first["annotation"] == changed["annotation"] != restored["annotation"]


async def test_refuses_what_ragold_would() -> None:
    """Unreachable documents, unknown replies, caps, and invalid entries are refused."""
    _workspace(User("u"))

    with pytest.raises(HTTPException) as refused:
        await _export(
            _request(documents=[{"kind": "file", "path": "@secret/report.md"}])
        )

    assert refused.value.status_code == 403

    with pytest.raises(HTTPException) as refused:
        await _export(_request(messageId="m2"))

    assert refused.value.status_code == 404

    for cap in ({"max_documents": 3}, {"max_file_bytes": 10}, {"max_bytes": 10}):
        settings_with_cap = settings.ragold.model_copy(update=cap)
        user = User("u")

        with pytest.raises(HTTPException) as refused:
            await export_ragold_route(
                owned("c1", user), user, _request(), settings_with_cap, _HTTP
            )

        assert refused.value.status_code == 413

    def passage(**changes: object) -> dict[str, object]:
        return {"text": "Bees", "grade": "needed"} | changes

    for changes in (
        {"documents": [{"kind": "web", "url": "bees.test", "name": "Bees"}]},
        {"documents": [{"kind": "web", "url": "ftp://bees.test", "name": "Bees"}]},
        {
            "documents": [
                {
                    "kind": "web",
                    "url": "https://bees.test",
                    "name": "Bees",
                    "passages": [
                        passage(location={"type": "line", "from": 1, "to": 1})
                    ],
                }
            ]
        },
        {"documents": [{"path": "~/notes.md"}]},
        {"keyFacts": [{"text": "Wasps", "importance": "must"}]},
        {"keyFacts": [{"text": "Bees", "importance": "must"}] * 2},
        {"query": "   "},
        {
            "documents": [
                {"kind": "file", "path": "~/notes.md", "passages": [passage(text=" ")]}
            ]
        },
        {
            "documents": [
                {
                    "kind": "file",
                    "path": "~/notes.md",
                    "passages": [
                        passage(location={"type": "line", "from": 2, "to": 1})
                    ],
                }
            ]
        },
    ):
        with pytest.raises(ValidationError):
            _request(**changes)


@pytest.mark.parametrize(
    ("url", "valid"),
    [
        ("http://localhost:8080/x", True),
        ("http://10.0.0.1/", True),
        ("ftp://x", False),
    ],
)
def test_web_documents_take_any_http_url(url: str, valid: bool) -> None:
    documents = [{"kind": "web", "url": url, "name": "Bees"}]

    if valid:
        assert _request(documents=documents).documents
    else:
        with pytest.raises(ValidationError):
            _request(documents=documents)


async def test_source_is_the_plain_text_of_the_shipped_document() -> None:
    """The picker gets the plain text with its markdown lines, located in the shipped file only when its lines are the text's."""
    user = User("u")
    workspace = _workspace(user)
    (workspace / "hive.py").write_text("a = 1\n\nb = 2")
    (workspace / "hive.md").write_text(fenced("a = 1\n\nb = 2", "py"))

    report = await get_ragold_source("~/report.md", user, settings.ragold)
    notes = await get_ragold_source("~/notes.md", user, settings.ragold)
    code = await get_ragold_source("~/hive.md", user, settings.ragold)

    assert (report.name, report.text, report.lines) == (
        "report.pdf",
        "Report\nBees and wasps",
        [(1, 1), (3, 3)],
    )
    assert (report.file_lines, notes.file_lines) == (None, [(1, 1)])
    assert (code.name, code.text, code.lines) == (
        "hive.py",
        "a = 1\n\nb = 2",
        [(2, 2), (3, 3), (4, 4)],
    )
    assert code.file_lines == [(1, 1), (2, 2), (3, 3)]


async def test_cited_passages_are_the_captured_text() -> None:
    """Captured lines render in their context, located only while the document still holds them."""
    user = User("u")
    workspace = _workspace(user)
    (workspace / "hive.py").write_text("# queen\nb = 2")
    (workspace / "hive.md").write_text(fenced("# queen\nb = 2", "py"))
    captured = [RagoldExcerpt.model_validate({"from": 2, "text": "# queen"})]

    unchanged = await cite_ragold_source("~/hive.md", captured, user, settings.ragold)
    (workspace / "hive.md").write_text(fenced("# king\nb = 2", "py"))
    edited = await cite_ragold_source("~/hive.md", captured, user, settings.ragold)
    source = await get_ragold_source("~/hive.md", user, settings.ragold)

    assert unchanged == [
        RagoldCitedPassage(
            text="# queen",
            location=LineLocation.model_validate({"from": 1, "to": 1}),
        )
    ]
    assert edited == [RagoldCitedPassage(text="# queen")]
    assert edited[0].text not in source.text


@pytest.mark.parametrize(
    ("markdown", "text"),
    [
        ("Some *bees* and __wasps__", "Some bees and wasps"),
        ("## Hive\n\nQueen", "Hive\nQueen"),
        ("| a | b |\n| :- | -: |\n| 1 | 2 |", "a\tb\n1\t2"),
        ("- one\n- [two](https://two.test) `three`", "one\ntwo three"),
        ("```py\nx = **y**\n\nz\n```", "x = **y**\n\nz"),
        ("<b>A</b><br>B \\* \\_c\\_", "A\nB * _c_"),
        ("old** news\n|---|---|\n| 3 | 4 |", "old** news\n3\t4"),
    ],
)
def test_plain_lines(markdown: str, text: str) -> None:
    """Markdown syntax is dropped, cut-off constructs degrade to their text."""
    assert "\n".join(line.text for line in plain_lines(markdown)) == text


def test_enums_match_the_schema() -> None:
    """The literal types list exactly the values of the vendored schema."""
    defs = SCHEMA["$defs"]
    annotation = defs["Annotation"]["properties"]

    assert list(get_args(QuestionType.__value__)) == annotation["questionType"]["enum"]
    assert (
        list(get_args(PassageGrade.__value__))
        == defs["Passage"]["properties"]["grade"]["enum"]
    )
    assert (
        list(get_args(KeyFactImportance.__value__))
        == defs["KeyFact"]["properties"]["importance"]["enum"]
    )
    assert (
        list(get_args(exar.eval.Answerability.__value__))
        == annotation["answerability"]["enum"]
    )


async def test_load_reads_a_full_ragold_export() -> None:
    """An archive with every optional field and free-form ids, names, and language loads as a dataset whose cases check their key facts."""
    stamps = {
        "createdAt": "2026-01-01T00:00:00.000Z",
        "updatedAt": "2026-01-02T00:00:00.000Z",
    }
    metadata = {"metadata": {"tool": {"id": 1, "tags": [None, True]}}}
    annotation = (
        {
            "query": "Capital of France?",
            "response": "Paris is the capital of France.",
            "questionType": "simple",
            "answerability": "answerable",
            "origin": {
                "name": "chat",
                "version": "1.0",
                "url": "https://chat.test/conversations/1#m1",
            }
            | metadata,
            "notes": "Checked.",
            "keyFacts": [{"text": "Paris", "importance": "must"} | metadata],
            "passages": [
                {
                    "documentId": "d1",
                    "text": "Paris is the capital.",
                    "grade": "needed",
                    "location": {"type": "page", "from": 1, "to": 2} | metadata,
                },
                {"documentId": "d1", "text": "Lyon is a city.", "grade": "misleading"},
                {
                    "documentId": "d2",
                    "text": "Bees",
                    "grade": "misleading",
                    "location": {"type": "heading", "text": "Fauna"},
                },
                {"documentId": "d2", "text": "Paris", "grade": "helpful"} | metadata,
                {
                    "documentId": "wiki/3",
                    "text": "Paris",
                    "grade": "misleading",
                    "location": {"type": "line", "from": 3, "to": 4},
                },
            ],
        }
        | stamps
        | metadata
    )
    archive = (
        {
            "version": 4,
            "author": "ada",
            "project": "geo",
            "language": "British English",
            "notes": "Pilot.",
            "annotations": {"a1": annotation},
            "documents": {
                "d1": {
                    "name": "France",
                    "url": "https://france.test",
                    "notes": "Atlas.",
                    "file": {"name": "france/atlas.md", "size": 21, "sha256": "0" * 64}
                    | metadata,
                }
                | stamps
                | metadata,
                "d2": {"name": "Reference"} | stamps,
                "wiki/3": {
                    "name": "Wiki",
                    "url": "https://wiki.test",
                    "origin": {"name": "crawler"},
                }
                | stamps,
            },
        }
        | stamps
        | metadata
    )
    jsonschema.validate(archive, SCHEMA)
    buffer = io.BytesIO()

    with ZipFile(buffer, "w") as zip:
        zip.writestr("annotations.json", to_json(archive))

    dataset = load(buffer)
    [case] = dataset.cases

    assert (dataset.name, case.name, case.inputs) == ("geo", "a1", "Capital of France?")
    assert case.metadata is not None and case.metadata.qrels() == {
        "d1": 2,
        "d2": 1,
        "wiki/3": 0,
    }
    assert case.metadata.origin is not None
    assert (case.metadata.origin.version, str(case.metadata.origin.url)) == (
        "1.0",
        "https://chat.test/conversations/1#m1",
    )
    assert Archive.model_validate(archive).documents["wiki/3"].origin == Origin(
        name="crawler"
    )

    report = await dataset.evaluate(lambda query: "Paris", progress=False)

    assert report.cases[0].assertions["KeyFacts_passed"].value is True

    with pytest.raises(ValidationError):
        Archive.model_validate(archive | {"annotations": {" ": annotation}})

    with pytest.raises(ValidationError):
        File(name="france.md", size=21, sha256="0" * 63)
