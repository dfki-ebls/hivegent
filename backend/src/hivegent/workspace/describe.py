"""Vision description envelope for images and videos.

Each entry that carries a visual original gets a markdown projection from
the aux vision model (`exar.ingest.assets.caption`).
Without a model, or when it fails or answers nothing, there is no description,
so the caller writes no sidecar rather than one that only repeats the file name.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence

from exar.helpers import run_in_executor
from exar.ingest.assets import caption
from exar.ingest.media import sample_video, visual
from exar.ingest.model import MAX_DIMENSION, MAX_FRAMES

from ..llm_config import aux_llm
from ..media import ISOLATED
from ..pipelines.vision import Vision

__all__: list[str] = []

logger = logging.getLogger(__name__)


def _frame_budget(vision: Vision) -> int:
    """Frames or pages one caption request of *vision* carries, within its model's image cap."""
    cap = vision.config.max_images

    return MAX_FRAMES if cap is None else min(MAX_FRAMES, cap)


async def _describe(
    filepath: str,
    media_kind: str,
    describe: Callable[[Vision], Awaitable[str]],
) -> str | None:
    """Run *describe* with the aux model, ``None`` without a model, on failure, or on empty output.

    *media_kind* only labels the warning log.
    """
    aux = aux_llm()

    if aux is None:
        return None

    try:
        description = (await describe(Vision(config=aux))).strip()
    except Exception:
        logger.warning(
            "%s description generation failed for %s",
            media_kind,
            filepath,
            exc_info=True,
        )

        return None

    return f"{description}\n" if description else None


async def build_image_description(
    filepath: str,
    content: bytes,
    media_type: str,
    contexts: Sequence[str],
) -> str | None:
    """Generate markdown describing an image, grounded in *contexts*, ``None`` without one.

    The model is shown what `exar.ingest.media.visual` makes of it: frames sampled
    across the timeline of an animation, since vision models would otherwise
    see only the first frame, the first pages of a TIFF that fit the model's
    image cap, and any other image encoded anew in a format every model reads.
    """

    async def describe(vision: Vision) -> str:
        if not media_type:
            return ""

        budget = _frame_budget(vision)
        shown = await run_in_executor(
            ISOLATED,
            visual,
            content,
            media_type,
            max_pages=budget,
            truncate=True,
            max_frames=budget,
            max_dimension=MAX_DIMENSION,
        )

        return await caption(vision, shown, contexts)

    return await _describe(filepath, "Image", describe)


async def build_video_description(
    filepath: str,
    content: bytes,
    contexts: Sequence[str],
) -> str | None:
    """Generate markdown describing a video from sampled frames, ``None`` without one.

    The decoder reads the bytes from memory, only once a model is there to see its frames.
    """

    async def describe(vision: Vision) -> str:
        sample = await run_in_executor(
            ISOLATED,
            sample_video,
            content,
            max_frames=_frame_budget(vision),
            max_dimension=MAX_DIMENSION,
        )

        return await caption(vision, sample, contexts)

    return await _describe(filepath, "Video", describe)
