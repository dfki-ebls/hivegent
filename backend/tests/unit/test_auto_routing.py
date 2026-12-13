"""Tests for AUTO conversion routing and the plain-text projection."""

from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from exar.ingest import registry
from exar.ingest.executors import WorkerCrashed
from exar.ingest.host import IncompleteConversion, Offloaded
from exar.ingest.parsers import (
    Anydoc,
    AsyncWithFallback,
    Docling,
    Pdftotext,
    PlainText,
    WithMacros,
)
from exar.ingest.registry import Registry
from exar.typing import Parsed, Parser, SyncParser

from hivegent import pipelines
from hivegent.pipelines import (
    AUTO,
    converter_fingerprint,
    get_converter,
    plain_text,
    resolve_auto_pipeline,
)
from hivegent.store import WritableWorkspace
from hivegent.workspace import prepare
from tests.conftest import Configure


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        # Raw text routes to plain-text, not docling, which reads only its own
        # DoclingDocument JSON schema and the USPTO/JATS XML dialects.
        ("laws.json", "plain-text"),
        ("catalog.xml", "plain-text"),
        ("notes.txt", "plain-text"),
        ("app.log", "plain-text"),
        ("config.yaml", "plain-text"),
        ("settings.ini", "plain-text"),
        # Unclaimed source code reaches the content-aware plain-text default.
        ("server.py", "plain-text"),
        # Structured text keeps its richer converter.
        ("data.csv", "docling"),
        ("archive.tar.gz", "docling"),
        ("report.docx", "docling"),
        # Office formats docling is not given go to anydoc.
        ("letter.doc", "anydoc"),
        ("sheet.ods", "anydoc"),
        # An unclaimed extension, and a name with none at all, fall back to
        # plain-text, which decides from the content rather than the name.
        ("laws2", "plain-text"),
        ("archive.sbx", "plain-text"),
        # Markup goes to kreuzberg where it reads it.
        ("notes.rst", "kreuzberg"),
        ("paper.typ", "kreuzberg"),
        ("page.textile", "plain-text"),
    ],
)
def test_auto_routes_by_extension(
    monkeypatch: pytest.MonkeyPatch, filename: str, expected: str
) -> None:
    # The routing every converter declares, whichever extras are installed.
    monkeypatch.setattr(registry, "_installed", lambda *_: True)

    assert resolve_auto_pipeline(filename) == expected


def _installed(monkeypatch: pytest.MonkeyPatch, name: str, installed: bool) -> None:
    registration = pipelines.CONVERTERS[name]
    dependencies = () if installed else ("hivegent_missing_module",)
    monkeypatch.setattr(
        pipelines,
        "CONVERTERS",
        Registry(
            {
                **pipelines.CONVERTERS,
                name: replace(registration, dependencies=dependencies),
            }
        ),
    )


def _parser(converter: Parser) -> SyncParser:
    """The parser *converter* runs, whether or not it appends macros."""
    assert isinstance(converter, Offloaded)

    return (
        converter.func.parser
        if isinstance(converter.func, WithMacros)
        else converter.func
    )


def test_auto_uses_next_available_converter(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch, "docling", False)

    converter = get_converter("auto", filename="data.csv")

    assert isinstance(_parser(converter), Anydoc)


def test_auto_falls_back_for_garbled_pdfs(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch, "docling", True)

    converter = get_converter("auto", filename="report.pdf")

    assert isinstance(converter, AsyncWithFallback)
    assert isinstance(_parser(converter.primary), Docling)
    assert _parser(converter.fallback) == Pdftotext()


@pytest.mark.parametrize("macros", [True, False], ids=["macros", "no macros"])
def test_every_converter_of_auto_appends_macros_when_on(
    monkeypatch: pytest.MonkeyPatch, configure: Configure, macros: bool
) -> None:
    _installed(monkeypatch, "docling", True)
    configure(conversion={"extract_macros": macros})

    converter = get_converter("auto", filename="report.pdf")

    assert isinstance(converter, AsyncWithFallback)

    for part in (converter.primary, converter.fallback):
        assert isinstance(part, Offloaded)
        assert isinstance(part.func, WithMacros) == macros


@dataclass(frozen=True, slots=True)
class _Outcome:
    """A converter that returns or raises *outcome*."""

    outcome: Parsed | Exception

    async def __call__(self, source: Path, /) -> Parsed:
        if isinstance(self.outcome, Exception):
            raise self.outcome

        return self.outcome

    async def prepare(self) -> None:
        """Loads nothing."""


_CRASH = WorkerCrashed("The worker exited with code -9")


@pytest.mark.parametrize(
    ("suffix", "error", "recovered"),
    [
        # anydoc reads an Office file in whole.
        (".docx", _CRASH, True),
        (".pdf", ValueError("not a PDF"), True),
        # pdftotext reads only native text, so it never stands in for pages left unread.
        (".pdf", _CRASH, False),
        (".pdf", IncompleteConversion("page 2 timed out"), False),
    ],
    ids=["office crash", "malformed pdf", "pdf crash", "pdf pages unread"],
)
async def test_auto_falls_back_only_where_no_content_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
    configure: Configure,
    tmp_path: Path,
    suffix: str,
    error: Exception,
    recovered: bool,
) -> None:
    def primary(_source: Path, /) -> Parsed:
        raise error

    def fallback(_parser: Anydoc | Pdftotext, _source: Path, /) -> Parsed:
        return Parsed(markdown="recovered")

    monkeypatch.setattr(Anydoc, "__call__", fallback)
    monkeypatch.setattr(Pdftotext, "__call__", fallback)
    registration = replace(
        pipelines.CONVERTERS["docling"],
        dependencies=(),
        build=lambda options, host: Offloaded(primary),
    )
    monkeypatch.setattr(pipelines, "CONVERTERS", Registry({"docling": registration}))
    configure(conversion={"extract_macros": False})
    filename = f"a{suffix}"
    converter = get_converter(AUTO, filename)

    if recovered:
        assert (await converter(tmp_path / filename)).markdown == "recovered"
    else:
        with pytest.raises(type(error)):
            _ = await converter(tmp_path / filename)


async def test_a_conversion_cut_short_fails_rather_than_becoming_a_stub(
    monkeypatch: pytest.MonkeyPatch, user_store: WritableWorkspace
) -> None:
    _installed(monkeypatch, "docling", True)
    monkeypatch.setattr(
        prepare, "_build_converter", lambda *_args, **_kwargs: _Outcome(_CRASH)
    )

    with pytest.raises(prepare.ConversionCutShort) as exc:
        _ = await prepare._prepare_convertible(
            user_store, "scan.pdf", b"%PDF", origin="upload", ctx=None
        )

    assert exc.value.status_code == 500


def test_auto_accepts_undeclared_extension() -> None:
    # The fallback pipeline must survive get_converter's extension check, which
    # would otherwise reject the very inputs it exists to catch.
    converter = get_converter("auto", filename="archive.sbx")

    assert _parser(converter) == PlainText()


async def test_auto_plain_text_uses_plain_text_pipeline(
    monkeypatch: pytest.MonkeyPatch, user_store: WritableWorkspace
) -> None:
    monkeypatch.setattr(
        prepare,
        "get_converter",
        Mock(side_effect=AssertionError("converter must not be constructed")),
    )

    prepared = await prepare._prepare_convertible(
        user_store,
        "notes.txt",
        b"plain text",
        origin="upload",
        ctx=None,
    )

    assert prepared.main is not None
    assert prepared.main.entry_metadata.entry_kind == "convertible"
    assert prepared.main.entry_metadata.converter == converter_fingerprint(plain_text())
    assert "plain text" in prepared.main.markdown


@pytest.mark.parametrize(
    ("filename", "content", "kind", "text"),
    [
        ("settings.ini", "Benutzer = Jörg\n".encode("cp1252"), "convertible", "Jörg"),
        ("logo.bin", b"\x89PNG\r\n\x1a\n", "binary_stub", ""),
    ],
)
def test_auto_fallback_decodes_legacy_text_and_stubs_real_binaries(
    filename: str, content: bytes, kind: str, text: str
) -> None:
    entry = prepare._prepare_plain_text_or_stub(
        filename, content, origin="upload", parser=plain_text(), converter=None
    )

    assert entry.entry_metadata.entry_kind == kind
    assert text in entry.markdown


def test_converter_fingerprint_names_the_converter_auto_routed_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "_installed", lambda *_: True)
    converter = get_converter(AUTO, filename="report.docx")

    assert isinstance(converter, AsyncWithFallback)
    assert converter_fingerprint(converter) == converter_fingerprint(converter.primary)


def test_converter_fingerprint_is_none_for_a_converter_pydantic_cannot_dump() -> None:
    class Arbitrary:
        async def __call__(self, source: Path, /) -> Parsed:
            return Parsed(markdown=source.name)

        async def prepare(self) -> None:
            """Loads nothing."""

    assert converter_fingerprint(Arbitrary()) is None
