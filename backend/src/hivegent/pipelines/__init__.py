"""The conversion and chunking pipelines, keyed by the id a document records.

A pipeline is an `exar.ingest` parser or chunker, or one of the app's own that call the operator's models,
built with the operator's options for it (`conversion.pipelines`, `chunking.pipelines`)
over what the host tells every pipeline (`HOST`).
The registries merge the built-in pipelines with every enabled plugin's.
Every registration is static metadata and exar imports each backend on its first call,
so listing and routing import no backend.
The synchronous exar components run in the worker pool (`POOL`), the cheap ones in `LIGHT_POOL`, which isolate their native crashes.

`auto` is no registration but a choice made per file: conversion routes by
the extensions each converter declares for it, with a fallback for the documents its first choice mishandles,
and chunking takes `DEFAULT_CHUNKING`.
"""

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Executor
from dataclasses import replace
from functools import cache, partial
from pathlib import PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

from exar.ingest import (
    Anydoc,
    AsyncWithFallback,
    Docling,
    Email,
    Host,
    Json,
    Kreuzberg,
    LazyPool,
    MarkdownChunker,
    MarkItDown,
    Offloaded,
    Pandoc,
    PdfInspector,
    PdfOxide,
    Pdftotext,
    PlainText,
    ProcessPool,
    RecursiveChunker,
    Registry,
    RemoteOcr,
    SemanticChunker,
    SentenceChunker,
    TableChunker,
    TokenChunker,
    Whole,
    WithMacros,
    configure,
    failed,
    fingerprint,
    garbled,
    limit_worker,
    match_extension,
    offloaded,
    prepare,
    release_device_memory,
)
from exar.typing import Chunker, Parsed, Parser, SyncParser

from ..config import model_settings, reveal
from ..config.compute import PipelineOption
from ..plugins.loader import LoadedPlugin, merge
from ..shared.formats import LLM_MEDIA_TYPES
from ..shared.l10n import Localized
from ..shared.models import ApiModel
from ..shared.pipeline_registry import ChunkerPipeline, ConverterPipeline, Pipeline
from .formats import (
    ANYDOC_EXTENSIONS,
    DOCLING_EXTENSIONS,
    KREUZBERG_EXTENSIONS,
    KREUZBERG_MARKUP_EXTENSIONS,
    MARKITDOWN_EXTENSIONS,
    PANDOC_EXTENSIONS,
    PANDOC_FORMAT_OVERRIDES,
    PLAIN_TEXT_EXTENSIONS,
)

__all__ = [
    "AUTO",
    "CHUNKERS",
    "CONVERTERS",
    "DEFAULT_CHUNKING",
    "HOST",
    "LIGHT_POOL",
    "NO_CHUNKING",
    "PLAIN_TEXT",
    "POOL",
    "PipelineInfo",
    "check_pipelines",
    "chunker_fingerprint",
    "chunking_pipelines",
    "conversion_pipelines",
    "converter_fingerprint",
    "get_chunker",
    "get_converter",
    "plain_text",
    "prepare_pipelines",
    "resolve_auto_pipeline",
    "shutdown_pools",
]

logger = logging.getLogger(__name__)

AUTO = "auto"
"""The pipeline chosen per file rather than registered."""

PLAIN_TEXT = "plain-text"
"""The converter AUTO falls back to, which decides from the bytes."""

NO_CHUNKING = "none"
"""The chunker that keeps a document whole, for generated descriptions."""

DEFAULT_CHUNKING = "markdown"
"""What AUTO chunks with.

Every converter yields Markdown, which tree-sitter parses fast enough that the
chunks follow its sections and blocks for documents of any size.
"""

_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
"""A pipeline id, kebab-case since it is persisted and shown."""


def _pool(processes: int, threads: int, max_tasks: int | None = None) -> ProcessPool:
    """A pool of *processes* of *threads* each, under the limits of the settings."""
    return ProcessPool(
        processes,
        timeout=model_settings.compute.task_timeout_seconds,
        max_tasks=max_tasks,
        initializer=partial(
            limit_worker,
            threads,
            model_settings.limits.max_image_pixels,
            model_settings.compute.worker_max_memory_bytes,
        ),
        # Leaves an idle worker only its models on the GPU it shares.
        finalizer=release_device_memory,
    )


POOL = LazyPool(
    lambda: _pool(
        model_settings.compute.worker_processes,
        model_settings.compute.threads_per_worker,
        model_settings.compute.worker_max_tasks,
    )
)
"""The persistent worker processes of the synchronous pipelines, whose models stay warm in them.

A task that hangs or crashes takes its worker down, which the next task replaces.
"""

LIGHT_POOL = LazyPool(lambda: _pool(model_settings.compute.light_processes, 1))
"""The worker processes of the cheap pipelines, which load no model.

They keep the GIL of the server free, and never queue behind conversions or
count toward a worker's `worker_max_tasks`, whose replacement reloads the
conversion models.
"""


def shutdown_pools(*, wait: bool = True, cancel_futures: bool = False) -> None:
    """Shuts down the worker processes of the current lifespan."""
    for pool in (POOL, LIGHT_POOL):
        pool.shutdown(wait, cancel_futures=cancel_futures)


def _remote_ocr() -> RemoteOcr | None:
    """The model of `conversion.ocr.model` at the provider it names, over its socket of `network.unix_sockets` if any, else through the operator's proxy."""
    config = model_settings.conversion.ocr.model

    if config is None:
        return None

    provider = model_settings.llm.providers[config.endpoint]
    socket = model_settings.network.unix_sockets.get(
        urlsplit(provider.base_url).hostname or ""
    )

    return configure(
        RemoteOcr,
        config.model_dump(exclude={"endpoint"}, exclude_none=True),
        base_url=provider.base_url,
        api_key=reveal(provider.api_key),
        timeout=model_settings.llm.request_timeout_seconds,
        unix_socket=None if socket is None else str(socket),
        proxy=model_settings.security.operator_proxy_url,
    )


HOST = Host(
    executor=POOL,
    threads=model_settings.compute.threads_per_worker,
    batch_size=model_settings.compute.batch_size,
    max_image_pixels=model_settings.limits.max_image_pixels,
    ocr_languages=tuple(model_settings.conversion.ocr.languages),
    skip_ocr_with_text=model_settings.conversion.ocr.skip_native_text,
    remote_ocr=_remote_ocr(),
    extract_assets=model_settings.conversion.extract_assets,
    device=model_settings.compute.device,
)
"""What the server tells every pipeline it builds."""


def _registry[R: ChunkerPipeline | ConverterPipeline](
    kind: str,
    built_in: Mapping[str, R],
    contributed: Callable[[LoadedPlugin], Mapping[str, R]],
) -> Registry[R]:
    """*built_in* merged with every plugin's pipelines of *kind*.

    Raises:
        ValueError: For a duplicate id, `auto`, or one that is not kebab-case.
    """
    registry = merge(kind, built_in.items(), lambda loaded: contributed(loaded).items())

    if malformed := sorted(
        name for name in registry if name == AUTO or not _ID.fullmatch(name)
    ):
        raise ValueError(f"The {kind} ids are reserved or malformed: {malformed}")

    return Registry(registry)


type _Options = Mapping[str, PipelineOption]


# The LLM pipelines import the LLM clients on use, which read the full
# settings that the registries leave out.
def _vision(options: _Options, host: Host) -> Parser:
    from .vision import VisionParser

    return configure(VisionParser, options, host)


def _decides() -> bool:
    from ..llm_config import decision_llm

    return decision_llm() is not None


class _Component[A, R](Protocol):
    def __call__(self, arg: A, /) -> R: ...


def _light[A, R](
    cls: type[_Component[A, R]], /, **defaults: PipelineOption
) -> Callable[[_Options, Host], Offloaded[A, R]]:
    """The :func:`offloaded` *cls* of a cheap component, which runs in `LIGHT_POOL`."""
    build = offloaded(cls, **defaults)

    return lambda options, host: build(options, replace(host, executor=LIGHT_POOL))


def _coref(options: _Options, host: Host) -> Chunker:
    from .coref import MarkdownCoref

    return configure(MarkdownCoref, options, host)


def _slumber(options: _Options, host: Host) -> Chunker:
    # Imported on use, since chonkie is too heavy for listing the pipelines.
    from .slumber import Slumber

    return configure(Slumber, options, host)


# AUTO tries the converters declaring `auto_extensions` in this order,
# so plain text, docling, anydoc, and kreuzberg lead.
CONVERTERS: Registry[ConverterPipeline] = _registry(
    "converter",
    {
        PLAIN_TEXT: Pipeline(
            label=Localized(en="Plain Text", de="Reiner Text"),
            description=Localized(
                en="Text, configuration, data-serialization, and source files as-is",
                de="Text-, Konfigurations-, Datenserialisierungs- und Quelldateien unverändert",
            ),
            build=offloaded(PlainText),
            auto_extensions=PLAIN_TEXT_EXTENSIONS,
        ),
        "docling": Pipeline(
            label=Localized(en="Docling", de="Docling"),
            description=Localized(
                en="Best for Office documents", de="Ideal für Office-Dokumente"
            ),
            build=offloaded(Docling),
            extensions=DOCLING_EXTENSIONS,
            auto_extensions=DOCLING_EXTENSIONS,
            dependencies=("docling", "tesserocr"),
        ),
        "anydoc": Pipeline(
            label=Localized(en="anydoc", de="anydoc"),
            description=Localized(
                en="Fast structural converter for Office, OpenDocument, RTF, EPUB, and CSV",
                de="Schneller struktureller Konverter für Office, OpenDocument, RTF, EPUB und CSV",
            ),
            build=offloaded(Anydoc),
            extensions=ANYDOC_EXTENSIONS,
            auto_extensions=ANYDOC_EXTENSIONS,
            dependencies=("anydoc",),
        ),
        "kreuzberg": Pipeline(
            label=Localized(en="Kreuzberg", de="Kreuzberg"),
            description=Localized(
                en="Text extraction from 75+ formats with OCR support",
                de="Textextraktion aus über 75 Formaten mit OCR-Unterstützung",
            ),
            build=offloaded(Kreuzberg),
            extensions=KREUZBERG_EXTENSIONS,
            auto_extensions=KREUZBERG_MARKUP_EXTENSIONS,
            dependencies=("kreuzberg",),
        ),
        # An explicit choice only, never AUTO's: the Nix builds leave pandoc out,
        # so AUTO would route differently in development and production.
        "pandoc": Pipeline(
            label=Localized(en="Pandoc", de="Pandoc"),
            description=Localized(
                en="Universal converter for ODT, RST, RTF, EPUB, LaTeX, Org, DocBook, Typst, and more",
                de="Universeller Konverter für ODT, RST, RTF, EPUB, LaTeX, Org, DocBook, Typst und mehr",
            ),
            build=offloaded(Pandoc, formats=PANDOC_FORMAT_OVERRIDES),
            extensions=PANDOC_EXTENSIONS,
            executables=("pandoc",),
        ),
        "markitdown": Pipeline(
            label=Localized(en="MarkItDown", de="MarkItDown"),
            description=Localized(
                en="Microsoft's converter for Office, PDF, images, and more",
                de="Konverter von Microsoft für Office, PDF, Bilder und mehr",
            ),
            build=offloaded(MarkItDown),
            extensions=MARKITDOWN_EXTENSIONS,
            dependencies=("markitdown",),
        ),
        "pdf-inspector": Pipeline(
            label=Localized(en="pdf-inspector", de="pdf-inspector"),
            description=Localized(
                en="Fast layout-aware PDF to markdown converter, no OCR",
                de="Schneller, layoutbewusster Konverter von PDF zu Markdown, ohne OCR",
            ),
            build=offloaded(PdfInspector),
            extensions=frozenset({".pdf"}),
            dependencies=("pdf_inspector",),
        ),
        "pdf-oxide": Pipeline(
            label=Localized(en="pdf_oxide", de="pdf_oxide"),
            description=Localized(
                en="High-performance Rust-based PDF to markdown converter",
                de="Leistungsstarker, Rust-basierter Konverter von PDF zu Markdown",
            ),
            build=offloaded(PdfOxide),
            extensions=frozenset({".pdf"}),
            dependencies=("pdf_oxide",),
        ),
        # Explicit choices only, never AUTO's, which routes these formats elsewhere.
        "email": Pipeline(
            label=Localized(en="Email", de="E-Mail"),
            description=Localized(
                en="Emails with their subject, senders, recipients, date, body, and attachment names",
                de="E-Mails mit Betreff, Absendern, Empfängern, Datum, Text und Namen der Anhänge",
            ),
            build=_light(Email),
            extensions=frozenset({".eml"}),
            dependencies=("markdownify",),
        ),
        "json": Pipeline(
            label=Localized(en="JSON Tables", de="JSON-Tabellen"),
            description=Localized(
                en="JSON and JSON Lines as tables, a row per object and a column per key",
                de="JSON und JSON Lines als Tabellen, eine Zeile je Objekt und eine Spalte je Schlüssel",
            ),
            build=_light(Json),
            extensions=frozenset({".json", ".jsonl", ".ndjson"}),
        ),
        "llm": Pipeline(
            label=Localized(en="LLM", de="LLM"),
            description=Localized(
                en="Uses vision model for all files",
                de="Verwendet das Vision-Modell für alle Dateien",
            ),
            build=_vision,
            remote=True,
            extensions=frozenset(LLM_MEDIA_TYPES),
        ),
    },
    lambda loaded: loaded.plugin.converters,
)
"""Every converter by id."""

CHUNKERS: Registry[ChunkerPipeline] = _registry(
    "chunker",
    {
        NO_CHUNKING: Pipeline(
            label=Localized(en="None", de="Keine"),
            description=Localized(
                en="Keep the full document as a single chunk",
                de="Behält das gesamte Dokument als einen einzigen Chunk",
            ),
            build=_light(Whole),
        ),
        "token": Pipeline(
            label=Localized(en="Token", de="Token"),
            description=Localized(
                en="Fixed token-count chunks for uniform processing",
                de="Chunks mit fester Tokenanzahl für eine gleichmäßige Verarbeitung",
            ),
            build=_light(TokenChunker),
        ),
        "sentence": Pipeline(
            label=Localized(en="Sentence", de="Satz"),
            description=Localized(
                en="Respects sentence boundaries, good for prose and plain text",
                de="Berücksichtigt Satzgrenzen, gut für Fließtext und reinen Text",
            ),
            build=_light(SentenceChunker),
        ),
        "table": Pipeline(
            label=Localized(en="Table", de="Tabelle"),
            description=Localized(
                en="Splits a table into chunks of rows that repeat its header, good for spreadsheets",
                de="Teilt eine Tabelle in Chunks aus Zeilen, die ihre Kopfzeile wiederholen, gut für Tabellenkalkulationen",
            ),
            build=_light(TableChunker),
        ),
        "recursive": Pipeline(
            label=Localized(en="Recursive", de="Rekursiv"),
            description=Localized(
                en="Splits by paragraphs, then sentences, then words, until chunks fit",
                de="Teilt nach Absätzen, dann Sätzen, dann Wörtern, bis die Chunks passen",
            ),
            build=_light(RecursiveChunker),
        ),
        "markdown": Pipeline(
            label=Localized(en="Markdown", de="Markdown"),
            description=Localized(
                en="Splits Markdown by its sections and blocks, such as paragraphs, lists, and tables",
                de="Teilt Markdown nach Abschnitten und Blöcken wie Absätzen, Listen und Tabellen",
            ),
            build=_light(MarkdownChunker),
        ),
        "markdown-context": Pipeline(
            label=Localized(en="Markdown with Context", de="Markdown mit Kontext"),
            description=Localized(
                en="Like Markdown, every chunk starting with the headings of its sections so it reads on its own",
                de="Wie Markdown, wobei jeder Chunk mit den Überschriften seiner Abschnitte beginnt und so für sich verständlich ist",
            ),
            build=_light(MarkdownChunker, context=True),
        ),
        # Only once the operator opts in with `llm.decision`, which judges every boundary.
        "markdown-coref": Pipeline(
            label=Localized(
                en="Markdown with Coreference", de="Markdown mit Koreferenz"
            ),
            description=Localized(
                en="Like Markdown, joining chunks that refer back to the one before them, as the decision model judges",
                de="Wie Markdown, wobei Chunks, die sich auf den vorherigen beziehen, nach Urteil des Entscheidungsmodells verbunden werden",
            ),
            build=_coref,
            requires=_decides,
            remote=True,
        ),
        "semantic": Pipeline(
            label=Localized(en="Semantic", de="Semantisch"),
            description=Localized(
                en="Splits by semantic similarity using embeddings",
                de="Teilt nach semantischer Ähnlichkeit mithilfe von Embeddings",
            ),
            build=offloaded(SemanticChunker),
            dependencies=("model2vec",),
        ),
        "slumber": Pipeline(
            label=Localized(en="Slumber", de="Slumber"),
            description=Localized(
                en="LLM-guided intelligent chunk boundary decisions",
                de="Intelligente Chunkgrenzen, vom LLM bestimmt",
            ),
            build=_slumber,
            remote=True,
        ),
    },
    lambda loaded: loaded.plugin.chunkers,
)
"""Every chunker by id."""


class PipelineInfo(ApiModel, frozen=True):
    """An installed pipeline as the admin pages list it, in the request's language."""

    id: str
    label: str
    description: str


_AUTO = Localized(en="Auto", de="Automatisch")


def _listing[T](
    registry: Registry[Pipeline[T]], auto: Localized[str]
) -> list[PipelineInfo]:
    """The installed pipelines of *registry*, AUTO first, without importing them."""
    return [
        PipelineInfo(id=AUTO, label=_AUTO.current, description=auto.current),
        *(
            PipelineInfo(
                id=name,
                label=registration.label.current,
                description=registration.description.current,
            )
            for name, registration in registry.available().items()
        ),
    ]


def conversion_pipelines() -> list[PipelineInfo]:
    """The installed conversion pipelines, `auto` first."""
    return _listing(
        CONVERTERS,
        Localized(
            en="Automatically selects the best pipeline for each file",
            de="Wählt automatisch die beste Pipeline für jede Datei",
        ),
    )


def chunking_pipelines() -> list[PipelineInfo]:
    """The installed chunking pipelines, `auto` first."""
    return _listing(
        CHUNKERS,
        Localized(
            en="Recommended default: structure-aware recursive splitting",
            de="Empfohlener Standard: strukturbewusste rekursive Aufteilung",
        ),
    )


def _not_available(stage: Localized[str], name: str) -> Localized[str]:
    return Localized(
        en=f"{stage.en} pipeline '{name}' is not available",
        de=f"Die {stage.de}pipeline „{name}“ ist nicht verfügbar",
    )


_CONVERSION = Localized(en="Conversion", de="Konvertierungs")
_CHUNKING = Localized(en="Chunking", de="Chunking-")


def _unsupported_extension(name: str, extension: str, supported: str) -> Localized[str]:
    return Localized(
        en=(
            f"Conversion pipeline '{name}' does not support "
            f"{extension}. Supported: {supported}"
        ),
        de=(
            f"Die Konvertierungspipeline „{name}“ unterstützt {extension} nicht. "
            f"Unterstützt: {supported}"
        ),
    )


def resolve_auto_pipeline(filename: str) -> str:
    """Resolve AUTO to the first installed converter claiming the file's extension.

    Falls back to `PLAIN_TEXT` for an extension no installed converter declares,
    such as a source file, unusual config format, or name with no suffix.  AUTO
    preparation then decides from the content whether to index it as plain
    text or create a binary stub.
    """
    return CONVERTERS.route(filename, PLAIN_TEXT)


def _raised(outcome: Parsed | Exception) -> bool:
    return isinstance(outcome, Exception)


def _failed_or_garbled(outcome: Parsed | Exception) -> bool:
    return failed(outcome) or garbled(outcome)


_RECOVERY: Mapping[
    str,
    Sequence[
        tuple[
            Callable[[SyncParser], SyncParser | None],
            Callable[[Parsed | Exception], bool],
        ]
    ],
] = {
    # Office files docling refuses, crashes on, or times out on, which anydoc reads leniently and in whole.
    **dict.fromkeys(
        ANYDOC_EXTENSIONS & DOCLING_EXTENSIONS, ((lambda _: Anydoc(), _raised),)
    ),
    ".pdf": (
        # Malformed PDFs, and legacy ones without a ToUnicode map, whose text poppler rebuilds from the glyph names.
        (lambda _: Pdftotext(), _failed_or_garbled),
    ),
}
"""The fallbacks of AUTO by extension, each built from the first choice, with what outcome before it triggers it.

A fallback is only triggered where it cannot drop content, so pdftotext,
which reads only the native text of a PDF, never replaces a conversion
`exar.ingest.cut_short`, which fails for a retry instead.
"""


def _offloaded(parser: SyncParser, executor: Executor | None) -> Parser:
    """*parser* run in *executor*, appending the macros of the files it reads while `conversion.extract_macros` is on."""
    if model_settings.conversion.extract_macros:
        parser = WithMacros(parser=parser)

    return Offloaded(parser, executor)


def _recovering(
    primary: SyncParser, executor: Executor | None, filename: str
) -> Parser:
    """*primary* in *executor* with the fallbacks of AUTO for *filename*, each wrapping the ones before."""
    recovering = _offloaded(primary, executor)

    for build, triggers in _RECOVERY.get(PurePosixPath(filename).suffix.lower(), ()):
        fallback = build(primary)

        if fallback is not None and fallback != primary:
            recovering = AsyncWithFallback(
                primary=recovering,
                fallback=_offloaded(fallback, executor),
                trigger=triggers,
            )

    return recovering


def get_converter(
    pipeline: str, filename: str = "", classify_assets: bool = False
) -> Parser:
    """Build the converter *pipeline* names, resolving AUTO by *filename*.

    Args:
        pipeline: The conversion pipeline id, or AUTO.
        filename: The document filename, which AUTO routes by.
        classify_assets: Whether to classify the extracted assets for their role,
            which converters may skip otherwise.

    Raises:
        ValidationError: If the operator's options are invalid for the pipeline.
        ValueError: If the pipeline is unavailable or does not read the file.
    """
    host = replace(HOST, classify_assets=classify_assets)
    name = resolve_auto_pipeline(filename) if pipeline == AUTO else pipeline
    registration = CONVERTERS[name]

    if not registration.available():
        raise ValueError(_not_available(_CONVERSION, name).current)

    # Answered from the static metadata, so the backend is never imported for a file it would reject.
    if pipeline != AUTO and (supported := registration.extensions) is not None:
        extension = match_extension(filename, supported)

        if extension and extension not in supported:
            raise ValueError(
                _unsupported_extension(
                    name, extension, ", ".join(sorted(supported))
                ).current
            )

    converter = registration.build(
        model_settings.conversion.pipelines.get(name, {}), host
    )

    if not isinstance(converter, Offloaded):
        return converter

    if pipeline != AUTO:
        return _offloaded(converter.func, converter.executor)

    return _recovering(converter.func, converter.executor, filename)


def converter_fingerprint(converter: Parser | SyncParser) -> str | None:
    """The fingerprint of *converter*, of the one AUTO routed to for one with its fallback, see `exar.ingest.fingerprint`.

    None for a converter pydantic cannot dump, such as a plugin's of an arbitrary class.
    """
    try:
        while isinstance(converter, AsyncWithFallback):
            converter = converter.primary

        return fingerprint(converter)
    except TypeError:
        logger.warning("%r has no fingerprint", converter, exc_info=True)

        return None


def plain_text() -> PlainText:
    """The `PLAIN_TEXT` converter with the operator's options, for projecting text in process."""
    return configure(
        PlainText, model_settings.conversion.pipelines.get(PLAIN_TEXT, {}), HOST
    )


@cache
def chunker_fingerprint(pipeline: str) -> str:
    """The fingerprint of the chunker *pipeline* names with the operator's options, see `exar.ingest.fingerprint`."""
    return fingerprint(get_chunker(pipeline))


def get_chunker(pipeline: str) -> Chunker:
    """Build the chunker *pipeline* names, AUTO resolving to `DEFAULT_CHUNKING`.

    Raises:
        ValueError: If the pipeline's requirements or condition are not met.
        ValidationError: If the operator's options are invalid for the pipeline.
    """
    name = DEFAULT_CHUNKING if pipeline == AUTO else pipeline
    registration = CHUNKERS[name]

    if not registration.available():
        raise ValueError(_not_available(_CHUNKING, name).current)

    return registration.build(model_settings.chunking.pipelines.get(name, {}), HOST)


async def _prepare[T: Parser | Chunker](
    stage: str, registry: Registry[Pipeline[T]], build: Callable[[str], T]
) -> None:
    for name, pipeline in registry.items():
        # A remote pipeline is skipped first, since it imports the LLM clients,
        # which read the full settings.
        if not pipeline.remote and pipeline.available():
            logger.info("Preparing the %s pipeline %s", stage, name)
            await prepare(build(name))


async def prepare_pipelines() -> None:
    """Prepare every installed pipeline but the remote ones with the operator's options, loading the models it would download.

    A converter classifies its assets, so it loads the models of either choice.
    """
    await _prepare(
        "conversion", CONVERTERS, partial(get_converter, classify_assets=True)
    )
    await _prepare("chunking", CHUNKERS, get_chunker)


def _check_options[T](
    stage: str,
    registry: Registry[Pipeline[T]],
    options: Mapping[str, _Options],
) -> None:
    for name, values in options.items():
        registration = registry.get(name)

        if registration is None or not registration.available():
            raise ValueError(
                f"{stage}.pipelines.{name} configures a pipeline that is not available"
            )

        # Building imports no backend, so every configured pipeline is checked.
        _ = registration.build(values, HOST)


def check_pipelines() -> None:
    """Validate the operator's pipeline options at boot, so a typo fails loudly.

    Raises:
        ValueError: For options to a pipeline that is unknown, unavailable, or takes none.
        ValidationError: For options a pipeline refuses.
    """
    _check_options("conversion", CONVERTERS, model_settings.conversion.pipelines)
    _check_options("chunking", CHUNKERS, model_settings.chunking.pipelines)
