"""Tests for the binary tool's animated-media support."""

from io import BytesIO
from pathlib import Path

import PIL.Image
import pytest
from exar.errors import Retry
from exar.tools.media import BinaryRead

from hivegent.agents.tools.explore import read_binary_document
from hivegent.tools.base import SearchPath, mounts_of
from tests.helpers import single


def _animated_gif(frame_count: int, duration_ms: int = 100) -> bytes:
    frames = [
        PIL.Image.new("RGB", (32, 32), (i * 20 % 256, 0, 0)) for i in range(frame_count)
    ]
    buf = BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=duration_ms,
    )
    return buf.getvalue()


async def test_binary_tool_samples_animated_gif(tmp_path: Path) -> None:
    (tmp_path / "anim.gif").write_bytes(_animated_gif(10))
    tool = read_binary_document(
        mounts_of((SearchPath.of(path=tmp_path),)), max_frames=4
    )
    output = await tool([BinaryRead(file_path="anim.gif")])
    files = output.files
    assert single(output.data).frames == 4
    assert single(output.data).duration == pytest.approx(1.0)
    assert len(files) == 4
    assert all(a.media_type == "image/png" for a in files)
    assert "#t=" in files[-1].name


async def test_binary_tool_clamps_frames_to_the_image_cap(tmp_path: Path) -> None:
    # A run picks PDF pages but never frames, so the serving gateway's
    # per-request image cap shrinks the sample instead of refusing the call.
    (tmp_path / "anim.gif").write_bytes(_animated_gif(10))
    tool = read_binary_document(
        mounts_of((SearchPath.of(path=tmp_path),)), max_frames=4, max_images=2
    )
    output = await tool([BinaryRead(file_path="anim.gif")])
    assert single(output.data).frames == 2
    assert len(output.files) == 2


async def test_binary_tool_rejects_pages_for_video(tmp_path: Path) -> None:
    (tmp_path / "clip.mp4").write_bytes(b"\x00" * 16)
    tool = read_binary_document(mounts_of((SearchPath.of(path=tmp_path),)))
    with pytest.raises(Retry, match="pages="):
        await tool([BinaryRead(file_path="clip.mp4", pages="1")])
