"""The embedding and rerank models run on this host, built from the model settings alone.

Apart from `hivegent.retrieval`, which reads the full settings, so `hivegent
fetch` loads them without the rest of the configuration.
"""

import asyncio
from collections.abc import Awaitable
from typing import Any

from cbrkit.typing import EmbeddingFunc, NumpyArray, RerankFunc
from exar.ingest import limit_threads

from .config import model_settings
from .config.retrieval import LocalEmbeddingSettings, LocalRerankSettings

__all__ = ["local_embedder", "local_reranker", "prepare_local_models", "warm_up"]


def local_embedder(cfg: LocalEmbeddingSettings) -> EmbeddingFunc[str, NumpyArray]:
    """The sentence-transformers model *cfg* names for documents, which loads its weights on the first batch."""
    # Imported on use, since sentence-transformers imports torch.
    from cbrkit.sim.embed import SentenceTransformers

    compute = model_settings.compute
    limit_threads(compute.threads_per_worker)

    return SentenceTransformers(
        model=cfg.model,
        batch_size=cfg.batch_size,
        device=compute.device,
        query_prefix=cfg.query_prefix,
        document_prefix=cfg.document_prefix,
    )


def local_reranker(cfg: LocalRerankSettings) -> RerankFunc:
    """The cross-encoder *cfg* names, which loads its weights on the first call."""
    # Imported on use, since sentence-transformers imports torch.
    from cbrkit.retrieve.rerank import CrossEncoder

    compute = model_settings.compute
    limit_threads(compute.threads_per_worker)

    return CrossEncoder(
        model=cfg.model, device=compute.device, instruction=cfg.instruction
    )


async def warm_up(
    embed: EmbeddingFunc[str, NumpyArray] | None, rerank: RerankFunc | None
) -> None:
    """Call *embed* and *rerank* once, which loads their weights."""
    warm_ups: list[Awaitable[Any]] = []

    if embed is not None:
        warm_ups.append(embed(["warm-up"]))

    if rerank is not None:
        warm_ups.append(rerank("warm-up", ["warm-up"]))

    _ = await asyncio.gather(*warm_ups)


async def prepare_local_models() -> None:
    """Load the local embedding and rerank models the model settings name, which `hivegent fetch` downloads them by."""
    embedding, rerank = model_settings.embedding, model_settings.rerank

    await warm_up(
        local_embedder(embedding)
        if isinstance(embedding, LocalEmbeddingSettings)
        else None,
        local_reranker(rerank) if isinstance(rerank, LocalRerankSettings) else None,
    )
