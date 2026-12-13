"""Gold benchmark entries for RAGold, built from a conversation turn and loaded as a dataset.

RAGold imports a zip holding ``annotations.json`` (format version 4, vendored
as ``schemas/ragold.json``) and the shipped files, each content once as
``files/<sha256>``, the format the models below define.
They read every valid archive and write hivegent's subset, omitting what is absent,
cited web pages shipping as documents without file.
An archive built here carries one finished entry, with its key facts, and
`load` reads any archive as a pydantic-evals dataset scored by exar's evaluators,
whose judges ask a pydantic-ai model.
"""

import hashlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from importlib.metadata import version
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import IO, Annotated, Literal, Self, override
from uuid import UUID, uuid5
from zipfile import ZipFile

import exar.eval
from exar.pydantic_ai.decision import decide
from markdown_it import MarkdownIt
from markdown_it.token import Token
from pydantic import (
    AnyHttpUrl,
    AnyUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    PlainSerializer,
    PositiveInt,
    StringConstraints,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic_ai.models import Model
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import Evaluator

from .pipelines import plain_text
from .shared.zips import build_zip, write_file

__all__ = [
    "GRADES",
    "SCHEMA_VERSION",
    "Annotation",
    "Archive",
    "Document",
    "Entry",
    "File",
    "HeadingLocation",
    "KeyFact",
    "KeyFactImportance",
    "LineLocation",
    "Location",
    "Origin",
    "PageLocation",
    "Passage",
    "PassageGrade",
    "PlainLine",
    "QuestionType",
    "RagoldCitedPassage",
    "RagoldDocument",
    "RagoldExcerpt",
    "RagoldFile",
    "RagoldFilePassage",
    "RagoldPassage",
    "RagoldRequest",
    "RagoldSource",
    "RagoldWebPage",
    "ShippedFile",
    "build_archive",
    "cited_passages",
    "evaluators",
    "load",
    "plain_lines",
]

type QuestionType = Literal[
    "simple",
    "simple_w_condition",
    "comparison",
    "aggregation",
    "set",
    "multi-hop",
    "post-processing",
    "false_premise",
]
"""CRAG question types (Yang et al. 2024, https://doi.org/10.52202/079017-0335)."""

type PassageGrade = Literal["needed", "helpful", "misleading"]
"""How a passage bears on the answer, ``misleading`` marking a distractor."""

type KeyFactImportance = Literal["must", "nice"]
"""Whether a good answer has to state a key fact or merely should."""

SCHEMA_VERSION = 4

GRADES: Mapping[PassageGrade, int] = {
    "needed": 2,
    "helpful": 1,
    "misleading": 0,
}
"""The grades as the common 0 to 2 graded qrels, a distractor counting as not relevant."""

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
"""Trimmed text with at least one non-whitespace character."""


def _timestamp(moment: datetime) -> str:
    """UTC with milliseconds and ``Z``, the one form RAGold writes.

    >>> _timestamp(datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC))
    '2026-01-02T03:04:05.678Z'
    """
    utc = moment.astimezone(UTC).replace(tzinfo=None)

    return f"{utc.isoformat(timespec='milliseconds')}Z"


type Timestamp = Annotated[AwareDatetime, PlainSerializer(_timestamp, return_type=str)]

type Metadata = dict[str, JsonValue]
"""Data of other tools, preserved by RAGold and ignored by it."""


def _now() -> datetime:
    return datetime.now(UTC)


class _Camel(BaseModel):
    """RAGold's camelCase wire format, strict, written with ``exclude_none`` to omit what is absent."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        serialize_by_alias=True,
        extra="forbid",
    )


class _Record(_Camel):
    """An object of the format, which may carry the metadata of other tools."""

    metadata: Metadata | None = None


class _Stamped(_Record):
    """A record created now and unchanged since."""

    created_at: Timestamp = Field(default_factory=_now)
    updated_at: Timestamp = Field(default_factory=lambda data: data["created_at"])


class _Span(_Record):
    """A one-based, inclusive range of pages or lines."""

    from_: PositiveInt = Field(alias="from")
    to: PositiveInt

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.from_ > self.to:
            raise ValueError("A location must not end before it starts")

        return self


class PageLocation(_Span):
    """A page range of a paginated document."""

    type: Literal["page"] = "page"


class LineLocation(_Span):
    """A line range of a text document."""

    type: Literal["line"] = "line"


class HeadingLocation(_Record):
    """The nearest heading before a passage."""

    type: Literal["heading"] = "heading"
    text: Text


type Location = Annotated[
    PageLocation | LineLocation | HeadingLocation,
    Field(discriminator="type"),
]
"""Where a passage is found in its document."""


class KeyFact(_Record):
    """A verbatim excerpt of the gold response that a good answer has to state."""

    text: Text
    importance: KeyFactImportance


class Passage(_Record):
    """A passage of a document graded for the query."""

    document_id: Text
    text: Text
    grade: PassageGrade
    location: Location | None = None


class Origin(_Record):
    """The tool that created a record, absent on one created by hand in RAGold."""

    name: Text
    version: Text | None = None
    url: AnyUrl | None = Field(
        default=None,
        description="URI of the record in the tool, such as a conversation",
    )


class File(_Record):
    """The content of a document, shipped as ``files/<sha256>``."""

    name: Text
    size: NonNegativeInt
    sha256: Annotated[str, StringConstraints(min_length=64, max_length=64)]


class Document(_Stamped):
    """A source of passages, a lightweight reference unless it has a file."""

    name: Text
    url: AnyUrl | None = None
    file: File | None = None
    notes: Text | None = None
    origin: Origin | None = None


class Entry(_Camel):
    """The fields that an annotation shares with the requests that become one."""

    query: Text
    response: Text
    question_type: QuestionType
    answerability: exar.eval.Answerability
    key_facts: list[KeyFact] = []
    notes: Text | None = None

    @model_validator(mode="after")
    def _key_facts_are_excerpts(self) -> Self:
        texts = [fact.text for fact in self.key_facts]

        if missing := [text for text in texts if text not in self.response]:
            raise ValueError(f"Key facts missing from the response: {missing}")

        if len(set(texts)) < len(texts):
            raise ValueError("Key facts must differ in their text")

        return self


class Annotation(Entry, _Stamped):
    """A gold entry with the passages of the archive's documents graded for its query."""

    passages: list[Passage] = []
    origin: Origin | None = None

    def qrels(self) -> dict[str, int]:
        """Relevance of the documents by id, the best grade of their passages, see `GRADES`."""
        qrels: dict[str, int] = {}

        for passage in self.passages:
            qrels[passage.document_id] = max(
                qrels.get(passage.document_id, 0), GRADES[passage.grade]
            )

        return qrels


class Archive(_Stamped):
    """The content of `annotations.json`, the annotations and documents by id."""

    version: Literal[4] = SCHEMA_VERSION
    author: Text
    project: Text
    language: Text | None = Field(
        default=None, description="BCP 47 tag of the content language"
    )
    notes: Text | None = None
    annotations: dict[Text, Annotation]
    documents: dict[Text, Document]

    @model_validator(mode="after")
    def _references_hold(self) -> Self:
        if missing := sorted(
            {
                passage.document_id
                for annotation in self.annotations.values()
                for passage in annotation.passages
            }.difference(self.documents)
        ):
            raise ValueError(f"Passages name missing documents: {missing}")

        return self


_MARKDOWN = MarkdownIt("commonmark").enable("table")


@dataclass(slots=True, frozen=True)
class PlainLine:
    """A line of the plain text of a markdown document and the markdown lines it renders."""

    text: str
    start: int
    """The first markdown line, one-based."""
    end: int
    """The last markdown line, inclusive."""


class _HtmlText(HTMLParser):
    """Collects the text of HTML, dropping its tags, with *breaks* turning each ``<br>`` into a line break."""

    def __init__(self, *, breaks: bool) -> None:
        super().__init__()
        self.breaks = breaks
        self.parts: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.breaks and tag == "br":
            self.parts.append("\n")

    @override
    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_text(html: str, *, breaks: bool = False) -> str:
    r"""The text of *html*, its tags and comments dropped and its character references resolved.

    >>> _html_text("<p>Bees &amp; <!-- hidden -->wasps</p><br/>", breaks=True)
    'Bees & wasps\n'
    """
    parser = _HtmlText(breaks=breaks)
    parser.feed(html)
    parser.close()

    return "".join(parser.parts)


def _inline_text(children: Sequence[Token]) -> str:
    """Join the text of inline tokens, dropping their markup and HTML."""
    parts: list[str] = []

    for child in children:
        match child.type:
            case "text" | "code_inline":
                parts.append(child.content)
            case "image":
                parts.append(_inline_text(child.children or ()))
            case "softbreak" | "hardbreak":
                parts.append("\n")
            case "html_inline":
                parts.append(_html_text(child.content, breaks=True))

    return "".join(parts)


def _delimiter_row(line: str) -> bool:
    """Whether *line* is the delimiter row of a table, which then heads a table as its own header.

    Every delimiter row has a ``|``, as a header has one, so other lines skip parsing.

    >>> _delimiter_row("| :- | -: |"), _delimiter_row("| 3 | 4 |"), _delimiter_row("---")
    (True, False, False)
    """
    return "|" in line and any(
        token.type == "table_open" for token in _MARKDOWN.parse(f"{line}\n{line}")
    )


def _spans(
    lines: Sequence[str], begin: int, end: int, *, code: bool = False, skip: int = 0
) -> Iterator[PlainLine]:
    """Map the *lines* rendered from the zero-based markdown lines ``[begin, end)``.

    Each line maps to its own markdown line when they correspond one to one,
    else to the whole block.
    Code, whose content starts *skip* lines into the block, maps line by line
    and keeps its blank lines, which other blocks drop.
    """
    one_each = code or len(lines) == end - begin
    first = begin + 1 + skip

    for i, line in enumerate(lines):
        if code or line.strip():
            yield (
                PlainLine(line, first + i, first + i)
                if one_each
                else PlainLine(line, begin + 1, end)
            )


def _plain_lines(
    source: Sequence[str], offset: int, *, header: bool = True
) -> Iterator[PlainLine]:
    """The plain lines of the markdown lines *source*, which start *offset* lines into the document.

    A paragraph holding a delimiter row is a table cut off from its header,
    so the rows below it render as that table without header,
    the delimiter row standing in for the header that *header* drops.
    """
    tokens = iter(_MARKDOWN.parse("\n".join(source)))
    row: list[str] | None = None
    head = False
    begin = end = 0

    for token in tokens:
        if token.map:
            begin, end = token.map

        match token.type:
            case "paragraph_open" if (
                cut := next(
                    (i for i in range(begin, end) if _delimiter_row(source[i])), None
                )
            ) is not None:
                # The paragraph's inline content renders below instead.
                next(tokens)
                yield from _plain_lines(source[begin:cut], offset + begin)
                yield from _plain_lines(
                    [source[cut], *source[cut:end]], offset + cut - 1, header=False
                )
            case "thead_open":
                head = True
            case "thead_close":
                head = False
            case "tr_open":
                row = []
            case "tr_close":
                if header or not head:
                    lines = ["\t".join(row or ())]
                    yield from _spans(lines, offset + begin, offset + end)

                row = None
            case "inline" if row is not None:
                row.append(_inline_text(token.children or ()).replace("\n", " "))
            case "inline":
                text = _inline_text(token.children or ())
                yield from _spans(text.split("\n"), offset + begin, offset + end)
            case "fence" | "code_block" if token.content:
                code = token.content.removesuffix("\n").split("\n")
                skip = 1 if token.type == "fence" else 0
                yield from _spans(
                    code, offset + begin, offset + end, code=True, skip=skip
                )
            case "html_block":
                text = _html_text(token.content).removesuffix("\n")
                yield from _spans(text.split("\n"), offset + begin, offset + end)


def plain_lines(markdown: str) -> list[PlainLine]:
    r"""Render a markdown document as plain text, one block per line, with the markdown lines of each.

    Table cells are joined by tabs, code blocks are kept verbatim,
    and HTML tags are dropped.
    Rows below a delimiter row cut off from their table header still split into cells,
    while other constructs cut off mid-way keep their literal text.

    >>> [line.text for line in plain_lines("# Bees\n\nThey **pollinate** [flowers](https://bees.test).")]
    ['Bees', 'They pollinate flowers.']
    >>> plain_lines("| Kind | Count |\n|---|--:|\n| `worker` | 3 |")[1]
    PlainLine(text='worker\t3', start=3, end=3)
    >>> plain_lines("Hive\n|---|--:|\n| `worker` | 3 |")[1]
    PlainLine(text='worker\t3', start=3, end=3)
    """
    return list(_plain_lines(markdown.split("\n"), 0))


_EDGES = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004"
    "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
"""Whitespace and byte order marks, which RAGold trims from the edges of a text."""


def _trimmed(text: str) -> str:
    r"""*text* without `_EDGES` at its edges.

    >>> set(_EDGES) == {c for c in map(chr, range(0x110000)) if c.isspace()} | {"\ufeff"}
    True
    """
    return text.strip(_EDGES)


def _shipped_name(file: Path) -> str:
    r"""The name *file* ships as, trimmed, or ``document`` if nothing remains.

    >>> _shipped_name(Path("a b.txt\ufeff ")), _shipped_name(Path("\u3000"))
    ('a b.txt', 'document')
    """
    return _trimmed(file.name) or "document"


def _line_offset(shipped: Path, description: Path, markdown: bytes) -> int | None:
    """How many lines *shipped* starts below its *markdown* description, None when their lines differ.  Blocking.

    The shipped file is the markdown itself or a copy of it, or a text or code
    original that the plain text converter turned into exactly this markdown,
    the decoded text verbatim, below an opening fence if it fences.
    """
    if shipped == description:
        return 0

    # Only a copy or a fenced description is read against the original, so a large binary is not.
    if not markdown.startswith(b"```") and shipped.stat().st_size != len(markdown):
        return None

    original = shipped.read_bytes()

    if original == markdown:
        return 0

    converter = plain_text()

    try:
        converted = converter.parse_bytes(original, shipped.suffix).markdown
    except ValueError:
        return None

    if converted.encode() != markdown:
        return None

    return 1 if converter.fence else 0


class RagoldExcerpt(_Camel):
    """Lines of a document's markdown a reply cites, as the tool output the model saw captured them."""

    from_: PositiveInt = Field(alias="from", description="The first markdown line")
    text: str = Field(description="The captured markdown lines, joined by newlines")


class RagoldCitedPassage(_Camel):
    """A passage of captured lines as the picker shows them, located when the document still has them there."""

    text: str
    location: LineLocation | None = None


class RagoldSource(_Camel):
    """A document as the passage picker shows it, the plain text passages are cut from."""

    name: str = Field(description="Name of the file the archive ships")
    text: str = Field(
        description="Plain text of the document's markdown, lines joined by newlines"
    )
    lines: list[tuple[PositiveInt, PositiveInt]] = Field(
        description="Per line of the text, the first and last markdown line it renders, one-based and inclusive"
    )
    file_lines: list[tuple[PositiveInt, PositiveInt]] | None = Field(
        description="Per line of the text, the first and last line of the shipped file it is, only when they locate passages in it exactly"
    )

    @classmethod
    def render(cls, name: str, markdown: str, offset: int | None = None) -> Self:
        """The source *name* of *markdown*, whose shipped file starts *offset* lines below it, unlocated without."""
        rendered = plain_lines(markdown)
        lines = [(line.start, line.end) for line in rendered]

        return cls(
            name=name,
            text="\n".join(line.text for line in rendered),
            lines=lines,
            file_lines=None
            if offset is None
            else [(start - offset, end - offset) for start, end in lines],
        )

    @classmethod
    def read(cls, shipped: Path, description: Path) -> Self:
        """The source shipped as *shipped*, whose description is the markdown *description*.  Blocking."""
        markdown = description.read_bytes()

        return cls.render(
            _shipped_name(shipped),
            markdown.decode(errors="replace"),
            _line_offset(shipped, description, markdown),
        )

    def cut(self, start: int, end: int) -> RagoldCitedPassage | None:
        """The whole plain lines rendering the markdown lines *start* to *end*, located when exact, None when blank."""
        covered = [i for i, (a, b) in enumerate(self.lines) if a <= end and b >= start]

        if not covered:
            return None

        first, last = covered[0], covered[-1]
        text = "\n".join(self.text.split("\n")[first : last + 1]).strip()

        if not text:
            return None

        location = (
            None
            if self.file_lines is None
            else LineLocation.model_validate(
                {"from": self.file_lines[first][0], "to": self.file_lines[last][1]}
            )
        )

        return RagoldCitedPassage(text=text, location=location)


def cited_passages(
    shipped: Path, description: Path, excerpts: Iterable[RagoldExcerpt]
) -> list[RagoldCitedPassage]:
    """The passages of the *excerpts* of the source *shipped* with the markdown *description*.  Blocking.

    Each excerpt replaces the lines it captured in the current markdown,
    so it renders in its context, inside a fence or below a table header, as the picker would show it.
    Only an excerpt the document still holds at its lines is located,
    while one of an edited document keeps its captured text, which the document may no longer contain.
    """
    raw = description.read_bytes()
    markdown = raw.decode(errors="replace")
    source = RagoldSource.render(
        _shipped_name(shipped), markdown, _line_offset(shipped, description, raw)
    )
    lines = markdown.split("\n")
    passages: list[RagoldCitedPassage] = []

    for excerpt in excerpts:
        captured = excerpt.text.split("\n")
        start = excerpt.from_ - 1
        end = start + len(captured)
        spliced = [
            *lines[:start],
            *[""] * (start - len(lines)),
            *captured,
            *lines[end:],
        ]
        rendered = (
            source
            if spliced == lines
            else RagoldSource.render(source.name, "\n".join(spliced))
        )

        if passage := rendered.cut(excerpt.from_, end):
            passages.append(passage)

    return passages


class RagoldPassage(_Camel):
    """A passage of a requested document graded for the query."""

    text: Text = Field(
        description="Plain text as the picker shows it, shipped as given"
    )
    grade: PassageGrade


class RagoldFilePassage(RagoldPassage):
    """A passage of a workspace document, which may locate it in the shipped file."""

    location: LineLocation | None = Field(
        default=None,
        description="Lines of the shipped file, only when it is the text they refer to",
    )


class RagoldFile(_Camel):
    """A workspace document, shipped with its file."""

    kind: Literal["file"]
    path: str = Field(description="Canonical workspace path of the document")
    passages: list[RagoldFilePassage] = []


class RagoldWebPage(_Camel):
    """A cited web page, shipped as a document without file."""

    kind: Literal["web"]
    url: AnyHttpUrl = Field(
        description="HTTP URL of the page, without the length cap of `HttpUrl`, as RAGold caps none"
    )
    name: Text
    passages: list[RagoldPassage] = []


type RagoldDocument = Annotated[RagoldFile | RagoldWebPage, Field(discriminator="kind")]
"""A document a request ships, with its passages."""


class RagoldRequest(Entry):
    """One reply of a conversation as a RAGold entry, with the documents it ships."""

    message_id: str = Field(
        min_length=1,
        description="UI id of the reply, which the entry's origin points to",
    )
    documents: list[RagoldDocument] = []


_NAMESPACE = UUID("06201eab-1416-481e-bea4-e653ae885836")
"""Namespace of the ids derived from hivegent identities, fixed so an export's ids are stable."""


def _stable_id(kind: Literal["annotation", "file", "web"], *identity: str) -> str:
    """The id of the record of *identity*, the same for every export, which never shows *identity*.

    Each *kind* of record has its own namespace, so identities of different kinds never collide.
    RAGold keeps the ids of an import and replaces a record by a newer one of the same id,
    so exporting a reply again updates its annotation and the documents it cites.
    """
    return str(uuid5(uuid5(_NAMESPACE, kind), "\n".join(identity)))


@dataclass(slots=True, frozen=True)
class ShippedFile:
    """A workspace document the archive ships."""

    identity: str
    """Globally unique identity of the document, hashed into its id with its content."""
    path: Path


def _sha256(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_archive(
    request: RagoldRequest,
    files: Mapping[str, ShippedFile],
    *,
    author: str,
    project: str,
    conversation: str,
    reply_url: str,
    replied_at: datetime,
) -> SpooledTemporaryFile[bytes]:
    """Write the RAGold zip of *request*, rewound for reading.

    *files* maps the path of every `RagoldFile` of *request* to the file it ships,
    while each `RagoldWebPage` ships as a document without file,
    and *reply_url* is the URI of the reply the entry is made from.
    Every record's origin names hivegent and its version, the annotation's also *reply_url*.
    The annotation's id derives from the *conversation* and the reply's id,
    a file's from its identity and content, so a changed file is a new document that leaves earlier evidence intact,
    and a page's from its URL.
    Each content ships once as ``files/<sha256>``, however many documents have it.
    The annotation and its documents are stamped *replied_at*, the time of the reply,
    so exporting it again replaces in RAGold only what was not edited there since.
    Blocking: it reads every document.
    """
    digests = {path: _sha256(file.path) for path, file in files.items()}
    origin = Origin(name="hivegent", version=version("hivegent-backend"))

    def write(archive: ZipFile) -> None:
        documents: dict[str, Document] = {}
        passages: list[Passage] = []
        # The size of each content shipped, by its digest.
        sizes: dict[str, int] = {}

        for document in request.documents:
            match document:
                case RagoldFile(path=path):
                    file, sha256 = files[path], digests[path]
                    document_id = _stable_id("file", file.identity, sha256)

                    if sha256 not in sizes:
                        sizes[sha256] = write_file(
                            archive, file.path, f"files/{sha256}"
                        )

                    if document_id not in documents:
                        name = _shipped_name(file.path)
                        documents[document_id] = Document(
                            name=name,
                            file=File(name=name, size=sizes[sha256], sha256=sha256),
                            origin=origin,
                            created_at=replied_at,
                        )
                case RagoldWebPage(url=url, name=name):
                    document_id = _stable_id("web", str(url))
                    documents[document_id] = Document(
                        name=name, url=url, origin=origin, created_at=replied_at
                    )

            passages.extend(
                Passage(document_id=document_id, **passage.model_dump())
                for passage in document.passages
            )

        annotation = Annotation(
            **request.model_dump(exclude={"message_id", "documents"}),
            origin=origin.model_copy(update={"url": AnyUrl(reply_url)}),
            passages=passages,
            created_at=replied_at,
        )
        envelope = Archive(
            author=author,
            project=project,
            annotations={
                _stable_id("annotation", conversation, request.message_id): annotation
            },
            documents=documents,
        )
        archive.writestr(
            "annotations.json", envelope.model_dump_json(indent=2, exclude_none=True)
        )

    return build_zip(write)


def evaluators(
    annotation: Annotation, /, model: Model | None = None
) -> tuple[Evaluator[str, str, Annotation], ...]:
    """The evaluators of an annotation, its key facts and with a model also its answerability."""
    facts = exar.eval.KeyFacts(
        facts=[
            exar.eval.KeyFact(text=fact.text, importance=fact.importance)
            for fact in annotation.key_facts
        ],
        decide=None if model is None else decide(model, list[int]),
    )

    if model is None:
        return (facts,)

    return (
        facts,
        exar.eval.AnswerabilityJudge(
            expected=annotation.answerability,
            decide=decide(model, exar.eval.Answerability),
        ),
    )


def load(
    source: Path | IO[bytes], /, *, model: Model | None = None
) -> Dataset[str, str, Annotation]:
    """Loads the annotations of a RAGold archive as a dataset named after its project.

    Each case is named by the id of its annotation, with the query as inputs,
    the gold response as expected output, the annotation as metadata, and its `evaluators`.
    `Annotation.qrels` grades its documents for retrieval metrics.

    Args:
        source: The zip archive.
        model: The pydantic-ai model of the decisions, without one key facts are matched as substrings.
    """
    with ZipFile(source) as archive:
        data = Archive.model_validate_json(archive.read("annotations.json"))

    return Dataset[str, str, Annotation](
        name=data.project,
        cases=[
            Case[str, str, Annotation](
                name=id,
                inputs=annotation.query,
                expected_output=annotation.response,
                metadata=annotation,
                evaluators=evaluators(annotation, model),
            )
            for id, annotation in data.annotations.items()
        ],
    )
