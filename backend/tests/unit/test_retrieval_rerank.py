"""Unit tests for reranker config gating and the search over the document memory."""

from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

import httpx2
import pytest
from cbrkit.indexable import Hybrid, Pgvector, Sparse, Unscoped
from cbrkit.retrieve.rerank import HTTP, CrossEncoder, Rerank
from cbrkit.sim.embed import for_queries
from cbrkit.typing import Batch, Selection
from exar.memory import InMemory
from exar.pydantic_ai import toolset
from exar.text import LineClip
from exar.typing import Hit
from pydantic import SecretStr, ValidationError
from pydantic_ai import models
from pydantic_core import from_json
from sqlalchemy.ext.asyncio import create_async_engine

from hivegent import retrieval
from hivegent.config.llm import InferenceProvider, LlmProviderSettings
from hivegent.config.retrieval import (
    LocalRerankSettings,
    RemoteEmbeddingSettings,
    RemoteRerankSettings,
)
from hivegent.db.models import Chunk
from hivegent.local_models import warm_up
from hivegent.security import OperatorUrl
from hivegent.tools.retrieval import (
    RetrievedChunk,
    SearchType,
    _format_results,
    search,
)

type _Batches = Sequence[Batch[UUID, str]]


def _chunk(key: UUID, text: str) -> RetrievedChunk:
    return RetrievedChunk(
        filename=str(key),
        chunk_index=0,
        text=text,
        token_count=1,
        start_line=1,
        end_line=1,
        start_index=0,
        end_index=len(text),
    )


async def _chunks(hits: Sequence[Hit[UUID, Chunk]]) -> list[RetrievedChunk]:
    return [_chunk(hit.key, hit.value.text) for hit in hits]


def _row(text: str) -> Chunk:
    return Chunk(
        text=text,
        document_id=UUID(int=0),
        idx=0,
        token_count=1,
        start_index=0,
        end_index=len(text),
        start_line=1,
        end_line=1,
    )


def _storage(
    storage: type[Pgvector[UUID, Chunk]] = Pgvector[UUID, Chunk],
) -> Pgvector[UUID, Chunk]:
    """A chunk storage that never connects, for a stubbed retriever."""
    return storage(
        engine=create_async_engine("postgresql+psycopg://"),
        key_type=UUID,
        model=Chunk,
        index=Sparse(),
        value_column=Chunk.text.key,
        tsvector_column=Chunk.tsv.key,
        scope=Unscoped.TABLE,
    )


async def _empty(_search_type: SearchType) -> InMemory[UUID, Chunk]:
    return InMemory(key_type=UUID)


type _Rankings = list[Selection[UUID, str]]


def test_search_publishes_its_query_minimum_and_chunk_schema() -> None:
    schema = (
        toolset([search(memory=_empty, result_mapper=_chunks)])
        .tools["search"]
        .function_schema
    )
    queries = schema.json_schema["properties"]["queries"]

    assert queries["items"]["minLength"] == 20
    assert schema.return_schema["items"]["$ref"].endswith("/RetrievedChunk")
    schema.validator.validate_python({"queries": ["x" * 20]})

    with pytest.raises(ValidationError, match="at least 20 characters"):
        schema.validator.validate_python({"queries": ["x" * 20, "x" * 19]})


def test_format_results_clips_long_lines() -> None:
    """A long line in a chunk, such as a base64 image, must not flood the model context."""
    formatted = _format_results([_chunk(UUID(int=0), "A" * 5_000)], LineClip(80))

    assert "…" in formatted
    assert len(max(formatted.splitlines(), key=len)) < 200


@pytest.mark.parametrize(
    ("rerank", "expected"),
    [
        (None, None),
        (
            LocalRerankSettings(provider="sentence-transformers", model="cross-x"),
            Rerank(model=CrossEncoder(model="cross-x", device="cpu")),
        ),
    ],
)
def test_the_local_reranker_follows_its_setting(
    rerank: LocalRerankSettings | None, expected: Rerank | None
) -> None:
    assert retrieval._reranker(rerank, {}) == expected


def test_the_http_reranker_borrows_its_provider() -> None:
    client = httpx2.AsyncClient()
    reranker = retrieval._reranker(
        RemoteRerankSettings(
            provider="http",
            endpoint="local",
            model="rerank-x",
            top_n=3,
            instruction="Find answers",
            request={"truncate_prompt_tokens": -1},
        ),
        {
            "local": LlmProviderSettings(
                base_url=OperatorUrl("https://reranker.test/v1"),
                inference_provider=InferenceProvider.VLLM,
                api_key=SecretStr("secret"),
            )
        },
        lambda _url: client,
    )

    assert reranker == Rerank(
        model=HTTP(
            model="rerank-x",
            url="https://reranker.test/v1/rerank",
            client=client,
            api_key="secret",
            instruction="Find answers",
            extra_body={"truncate_prompt_tokens": -1},
        ),
        limit=3,
    )


async def test_search_batches_the_queries_and_fuses_the_reranked_pools() -> None:
    a, b, c, d, e = tuple(UUID(int=i) for i in range(5))
    rankings = {
        q: {k: 1 / (i + 1) for i, k in enumerate(ranked)}
        for q, ranked in {"q1": [a, b, c], "q2": [d, e, c]}.items()
    }
    retrieved: list[list[str]] = []
    reranked: list[str] = []
    reads: list[None] = []
    retriever_args: dict[str, object] = {}

    async def retrieve(batches: _Batches, /) -> _Rankings:
        retrieved.append([q for _, q in batches])

        return [
            Selection({k: str(k) for k in rankings[q]}, rankings[q]) for _, q in batches
        ]

    async def rerank(batches: _Batches, /) -> _Rankings:
        reranked.extend(q for _, q in batches)

        return [Selection(cases, rankings[q]) for cases, q in batches]

    def retriever(*, storage: object, search: object, limit: int):
        retriever_args.update(search=search, limit=limit)

        return retrieve

    class Rows(Pgvector[UUID, Chunk]):
        async def get_cases(self, keys: Collection[UUID], /) -> dict[UUID, Chunk]:
            reads.append(None)

            return {key: _row(str(key)) for key in keys}

    async def memory(_search_type: SearchType):
        return retrieval.chunk_memory(
            _storage(Rows),
            search=Hybrid(),
            reranker=rerank,
            candidate_multiplier=4,
            retriever=retriever,
        )

    output = await search(memory=memory, result_mapper=_chunks)(
        ["q1", "q2", "q1"], max_results=1
    )

    # One batch over-fetches 1 * 4 candidates of each query, reranked once.
    assert retriever_args == {"search": Hybrid(), "limit": 4}
    assert (retrieved, reranked, len(reads)) == ([["q1", "q2"]], ["q1", "q2"], 1)
    # c ranks third for both queries, which fusing the whole pools finds.
    assert [r.text for r in output.data] == [str(c)]


async def test_warm_up_loads_the_local_embedder_and_reranker() -> None:
    calls: list[str] = []

    async def embed(values: Sequence[str], /) -> list[Any]:
        calls.append("embed")

        return [None for _ in values]

    async def score(
        query: str, documents: Sequence[str], /, limit: int | None = None
    ) -> dict[int, float]:
        calls.append("rerank")

        return dict.fromkeys(range(len(documents)), 0.0)

    await warm_up(embed, score)

    assert calls == ["embed", "rerank"]


async def test_openai_embedders_send_the_prefixes_and_request_settings() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = from_json(request.content)
        bodies.append(body)
        data = [
            {"object": "embedding", "index": i, "embedding": [0.0]}
            for i in range(len(body["input"]))
        ]

        return httpx2.Response(
            200, json={"object": "list", "data": data, "model": body["model"]}
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    documents = retrieval._embedder(
        RemoteEmbeddingSettings(
            provider="openai",
            endpoint="local",
            model="e5",
            dimension=1,
            query_prefix="query: ",
            document_prefix="passage: ",
            request={"extra_body": {"truncate_prompt_tokens": -1}},
        ),
        {
            "local": LlmProviderSettings(
                base_url=OperatorUrl("https://embed.test/v1"),
                inference_provider=InferenceProvider.VLLM,
            )
        },
        lambda _: client,
    )

    with models.override_allow_model_requests(True):
        _ = await documents(["a"])
        _ = await for_queries(documents)(["b"])

    assert [(b["input"], b["truncate_prompt_tokens"]) for b in bodies] == [
        (["passage: a"], -1),
        (["query: b"], -1),
    ]
