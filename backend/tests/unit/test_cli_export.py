"""Tests for exporting one user's data on the host with ``hivegent export``."""

from pathlib import Path

import pytest

from hivegent import cli


async def test_an_existing_archive_is_replaced_only_when_forced(tmp_path: Path) -> None:
    archive = tmp_path / "alice.zip"
    archive.write_bytes(b"earlier export")

    with pytest.raises(FileExistsError, match="--force"):
        await cli._export("alice", archive, force=False)

    assert archive.read_bytes() == b"earlier export"
