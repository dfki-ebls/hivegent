"""Tests for dependency-free pipeline registries."""

import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from importlib.util import find_spec
from typing import Any

import pytest
from exar.ingest.chunkers import RecursiveChunker
from exar.ingest.host import Offloaded
from exar.ingest.registry import Registry
from exar.typing import Chunk
from pydantic import SecretStr

from hivegent import pipelines
from hivegent.config.compute import OcrSettings, RemoteOcrSettings
from hivegent.config.llm import LlmProviderSettings
from hivegent.pipelines import (
    LIGHT_POOL,
    check_pipelines,
    get_chunker,
    prepare_pipelines,
    resolve_auto_pipeline,
)
from tests.conftest import Configure
from tests.helpers import PROVIDER


def test_pipeline_metadata_and_auto_routing_load_no_implementation() -> None:
    """The registries stay dependency-free, which only a fresh interpreter can show."""
    code = (
        "import sys\n"
        "sys.path[:] = sys.argv[1:]\n"
        "from hivegent.pipelines import chunking_pipelines, conversion_pipelines, get_converter\n"
        "chunking_pipelines()\n"
        "conversion_pipelines()\n"
        "get_converter('auto', 'report.docx')\n"
        "print([m for m in ('chonkie', 'docling', 'anydoc') if m in sys.modules])\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, *sys.path],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "[]"


def test_pipeline_options_come_from_the_operator_alone(configure: Configure) -> None:
    configure(chunking={"pipelines": {"recursive": {"size": 512}}})
    chunker = get_chunker("recursive")

    assert isinstance(chunker, Offloaded)
    assert chunker.func == RecursiveChunker(size=512)


@pytest.mark.parametrize(
    "options",
    [
        {"recursive": {"sise": 512}},
        {"recursiv": {}},
        {"none": {"x": 1}},
        {"recursive": {"size": 0}},
        {"slumber": {"size": 0}},
    ],
)
def test_the_boot_refuses_options_no_pipeline_takes(
    configure: Configure, options: dict[str, dict[str, int]]
) -> None:
    """A misspelled option or pipeline, or options to one without any, stop the boot."""
    configure(chunking={"pipelines": options})

    with pytest.raises(ValueError):
        check_pipelines()


def test_the_boot_refuses_an_unavailable_pipeline_it_configures(
    monkeypatch: pytest.MonkeyPatch, configure: Configure
) -> None:
    missing = replace(
        pipelines.CHUNKERS["recursive"], dependencies=("hivegent_missing",)
    )
    monkeypatch.setattr(pipelines, "CHUNKERS", Registry({"recursive": missing}))
    configure(chunking={"pipelines": {"recursive": {}}})

    with pytest.raises(ValueError, match="not available"):
        check_pipelines()


@dataclass(frozen=True, slots=True)
class _Recorded:
    """A chunker that records the options it was built with when prepared."""

    options: Mapping[str, Any]
    prepared: list[Mapping[str, Any]]

    async def __call__(self, text: str, /) -> list[Chunk]:
        return []

    async def prepare(self) -> None:
        self.prepared.append(self.options)


async def test_fetching_prepares_each_local_installed_pipeline_with_its_options(
    monkeypatch: pytest.MonkeyPatch, configure: Configure
) -> None:
    prepared: list[Mapping[str, Any]] = []
    local = replace(
        pipelines.CHUNKERS["recursive"],
        build=lambda options, host: _Recorded(options, prepared),
    )
    monkeypatch.setattr(pipelines, "CONVERTERS", Registry())
    monkeypatch.setattr(
        pipelines,
        "CHUNKERS",
        Registry(
            {
                "local": local,
                "missing": replace(local, dependencies=("hivegent_missing",)),
                # Its condition would import the LLM clients, so it is never asked.
                "remote": replace(
                    local,
                    remote=True,
                    requires=lambda: pytest.fail("asked a remote one"),
                ),
            }
        ),
    )
    configure(chunking={"pipelines": {"local": {"size": 512}}})

    await prepare_pipelines()

    assert prepared == [{"size": 512}]


@pytest.mark.parametrize("direct", [True, False])
def test_the_ocr_model_is_served_by_its_provider(
    configure: Configure, direct: bool
) -> None:
    configure(
        security={
            "operator_proxy_url": "http://operator:4750",
            "operator_direct_hosts": ["xn--bcher-kva.test"] if direct else [],
        },
        conversion={
            "ocr": OcrSettings(
                model=RemoteOcrSettings(
                    endpoint="gpu", model="ocr", preset="lightonocr3_4b"
                )
            )
        },
        llm={
            "providers": {
                "gpu": LlmProviderSettings.model_validate(
                    {
                        "base_url": "https://bücher.test/v1",
                        "inference_provider": "vllm",
                        "api_key": SecretStr("k"),
                    }
                )
            }
        },
    )
    remote = pipelines._remote_ocr()

    assert remote is not None
    assert remote.proxy == (None if direct else "http://operator:4750")
    assert (remote.base_url, remote.model, remote.api_key) == (
        "https://bücher.test/v1",
        "ocr",
        "k",
    )


@pytest.mark.skipif(find_spec("docling") is None, reason="docling extra absent")
def test_docling_extensions_are_upstream_formats() -> None:
    # DOCLING_EXTENSIONS is copied from upstream so routing stays dependency-free,
    # this stops the copy from naming a format docling no longer reads.
    from docling.datamodel.base_models import FormatToExtensions

    from hivegent.pipelines.formats import DOCLING_EXTENSIONS

    # Casefolded, as match_extension lowercases and upstream spells some in mixed case (".Rmd").
    upstream = {
        f".{extension}".casefold()
        for extensions in FormatToExtensions.values()
        for extension in extensions
    }

    assert DOCLING_EXTENSIONS <= upstream


def test_whole_chunking_runs_in_the_light_pool() -> None:
    # Descriptions are chunked whole without queueing behind conversions in the pool.
    whole = get_chunker("none")
    assert isinstance(whole, Offloaded) and whole.executor is LIGHT_POOL


def test_auto_never_routes_to_the_explicit_converters() -> None:
    routed = {resolve_auto_pipeline(name) for name in ("a.eml", "a.json", "a.jsonl")}

    assert routed.isdisjoint({"email", "json"})


async def test_coref_chunking_needs_the_decision_model(
    monkeypatch: pytest.MonkeyPatch, configure: Configure
) -> None:
    from exar.typing import Question

    from hivegent.llm_config import LlmConfig
    from hivegent.pipelines import coref

    configure(llm={"decision": None})

    assert not pipelines.CHUNKERS["markdown-coref"].available()

    async def pronoun(question: Question) -> float:
        return float("<current>\nIt " in question.text)

    monkeypatch.setattr(
        coref, "decision_llm", lambda: LlmConfig(model="judge", provider=PROVIDER)
    )
    monkeypatch.setattr(coref, "judge_from_config", lambda _: pronoun)
    paris = "Paris is a large city in the north of France."
    museums = "It is old and famous for its many museums."
    rome = "Rome is an old city in the middle of Italy."
    text = f"{paris}\n\n{museums}\n\n{rome}"
    chunks = await coref.MarkdownCoref(size=128, base=64)(text)

    assert [chunk.text.strip() for chunk in chunks] == [f"{paris}\n\n{museums}", rome]
