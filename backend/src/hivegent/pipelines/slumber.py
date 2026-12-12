"""LLM-guided chunking with chonkie, the app's since it calls the aux model."""

from dataclasses import dataclass
from typing import Annotated, Any

from chonkie import SlumberChunker
from chonkie.genie import BaseGenie
from exar.helpers import run_sync, to_thread
from exar.ingest import annotate
from exar.ingest.chunkers import overlap
from exar.typing import Chunk
from pydantic import BaseModel, Field

from ..config import model_settings
from ..llm import complete
from ..llm_config import LlmConfig, aux_llm

__all__ = ["Slumber"]


class _Genie(BaseGenie):
    """Genie that asks *config* through :func:`~hivegent.llm.complete`, as every other aux call does.

    The chunker calls the sync methods from a worker thread of `exar.helpers.to_thread`,
    so `exar.helpers.run_sync` hands each request back to the event loop of its caller.
    """

    def __init__(self, config: LlmConfig) -> None:
        super().__init__()
        self._config = config

    async def agenerate(self, prompt: str) -> str:
        """Generate a plain text completion."""
        return await complete(
            [prompt],
            self._config,
            output_type=str,
            timeout=model_settings.llm.request_timeout_seconds,
        )

    async def agenerate_json(
        self, prompt: str, schema: type[BaseModel]
    ) -> dict[str, Any]:
        """Generate a completion parsed into *schema*."""
        parsed = await complete(
            [prompt],
            self._config,
            output_type=schema,
            timeout=model_settings.llm.request_timeout_seconds,
        )

        return parsed.model_dump()

    def generate(self, prompt: str) -> str:
        """Generate a plain text completion."""
        return run_sync(self.agenerate(prompt))

    def generate_json(self, prompt: str, schema: type[BaseModel]) -> dict[str, Any]:
        """Generate a completion parsed into *schema*."""
        return run_sync(self.agenerate_json(prompt, schema))


@dataclass(frozen=True, slots=True, kw_only=True)
class Slumber:
    """Chunks a document where the aux model decides a topic ends.

    The chunker is built per call, since it holds a live credential that a cache would pin.

    Args:
        size: Most tokens of a chunk.
        overlap: Characters of the next chunk appended to every chunk, which keeps its own span.
        candidate_size: Tokens of the window the model judges at once.
        min_characters: Fewest characters of a chunk.
    """

    size: Annotated[int, Field(ge=64, le=32768)] = 2048
    overlap: Annotated[int, Field(ge=0)] = 0
    candidate_size: Annotated[int, Field(ge=64, le=32768)] = 512
    min_characters: int = 24

    async def prepare(self) -> None:
        """Loads nothing, since the aux model runs elsewhere and the tokenizer is chonkie's own."""

    async def __call__(self, text: str, /) -> list[Chunk]:
        llm = aux_llm()

        if llm is None:
            raise ValueError("Slumber chunking needs the llm.aux model")

        return await to_thread(self._chunk, llm, text)

    def _chunk(self, llm: LlmConfig, text: str) -> list[Chunk]:
        chunks = SlumberChunker(
            genie=_Genie(llm),
            chunk_size=self.size,
            candidate_size=self.candidate_size,
            min_characters_per_chunk=self.min_characters,
        ).chunk(text)

        own = [
            Chunk(
                text=chunk.text,
                start=chunk.start_index,
                end=chunk.end_index,
                tokens=chunk.token_count,
            )
            for chunk in chunks
        ]

        return annotate(text, overlap(text, own, size=self.overlap))
