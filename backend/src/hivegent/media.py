"""Single-use workers for media and spreadsheet decoding.

PDFs, animated images, and container video are decoded in a throwaway worker process (`ISOLATED`),
since pdfium, FFmpeg, and Pillow crash or hang on some malformed input and the input here is untrusted.
The binary reader refuses a crash or a timeout like unreadable input (`exar.tools.media.View.executor`),
instead of taking the server down with it.
Table queries and case bases use the same pool to decode workbooks on cache misses.
`source_on_disk` hands decoders and converters that read a file a temp copy of the upload bytes.
"""

import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path, PurePosixPath

from exar.ingest.executors import ProcessPool, limit_worker, preload_workers

from .config import model_settings, settings
from .shared.formats import media_type

__all__ = ["ISOLATED", "guess_image_media_type", "source_on_disk"]

# Before any pool started a worker.
preload_workers()

ISOLATED = ProcessPool(
    settings.isolation.max_workers,
    timeout=settings.isolation.timeout_seconds,
    max_tasks=1,
    initializer=partial(
        limit_worker,
        model_settings.compute.threads_per_worker,
        model_settings.limits.max_image_pixels,
        settings.isolation.max_memory_bytes,
    ),
)
"""Runs every native decoder call of untrusted input in a fresh process."""


def guess_image_media_type(path: str) -> str | None:
    """Return the media type for an image path, or `None` when it is not one."""
    resolved = media_type(path)

    return resolved if resolved and resolved.startswith("image/") else None


@contextmanager
def source_on_disk(filepath: str, content: bytes) -> Generator[Path]:
    """Materialise upload bytes at a temp path for converters and decoders that read a file.

    Keeps the original basename so format detection by suffix still works, and
    lives outside the workspace, so a lock-free conversion never touches the live
    entry.  The commit is the only step that writes into the workspace.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / PurePosixPath(filepath).name
        path.write_bytes(content)
        yield path
