"""The contract every conversion and chunking pipeline registers by, free of app dependencies.

The built-in pipelines and every plugin's register a `Pipeline` under a string id,
which `hivegent.pipelines` merges into the registries an operator configures.
A pipeline is an `exar.ingest.registry.Registration` with the label and description its users pick it by,
and the synchronous ones of `exar.ingest` run `exar.ingest.host.Offloaded` in the worker pool of the host.
"""

from dataclasses import dataclass

from exar.ingest.registry import Registration
from exar.typing import Chunker, Parser

from .l10n import Localized

__all__ = ["ChunkerPipeline", "ConverterPipeline", "Pipeline"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Pipeline[T](Registration[T]):
    """A pipeline as an operator configures it and a user picks it.

    Args:
        label: The name a user picks it by.
        description: What it is good at, in one line.

    The rest is that of `exar.ingest.registry.Registration`: how to build it from the operator's options and the host facts,
    the modules and executables it needs, the condition on the host, whether it runs on the operator's models
    (`remote`, whose settings `hivegent fetch` does not read, so the fetch skips it),
    and, for a converter, the extensions it reads, which `get_converter` refuses a file outside of,
    and those AUTO prefers it for.
    """

    label: Localized[str]
    description: Localized[str]


type ConverterPipeline = Pipeline[Parser]
"""A converter as an operator configures it."""

type ChunkerPipeline = Pipeline[Chunker]
"""A chunker as an operator configures it."""
