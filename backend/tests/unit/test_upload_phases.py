"""Uploads commit through the changeset gateway: converted first, landed whole.

The conversion runs before any lock and writes nothing, so a failure there or
in the file swap leaves a prior entry as it was, and a change made to what an
upload replaces while it converts refuses the commit.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from cbrkit.io import COMPANION_SUFFIXES
from PIL.PngImagePlugin import PngInfo

from hivegent import workspace
from hivegent.files import Anchor
from hivegent.store import WritableWorkspace
from hivegent.tools.changes import ChangeRefused
from hivegent.tools.entries import ContentStat, Part
from hivegent.workspace import IndexingFailed, indexing, prepare
from tests.helpers import FakeIndex, entry, png_bytes


def _png_with_metadata() -> bytes:
    """A PNG carrying an ancillary tEXt chunk that sanitisation would strip."""
    info = PngInfo()
    info.add_text("Comment", "x" * 256)

    return png_bytes(info)


@dataclass(slots=True)
class Caption:
    """What the vision model answers, which a test may change, fail, or act on."""

    text: str | None = "caption\n"
    fails: bool = False
    meanwhile: Callable[[], None] | None = None

    async def __call__(self, *_args: object) -> str | None:
        if self.fails:
            raise RuntimeError("conversion failed")

        if self.meanwhile:
            self.meanwhile()

        return self.text


@pytest.fixture()
def caption(monkeypatch: pytest.MonkeyPatch) -> Caption:
    """The vision model of every image, answering ``caption``."""
    answer = Caption()
    monkeypatch.setattr(prepare, "build_image_description", answer)

    return answer


@pytest.fixture()
def workspace_dir(
    user_store: WritableWorkspace, caption: Caption, index: FakeIndex
) -> Path:
    """The workspace of *user_store*, with its rows in the shared index and its images captioned."""
    _ = caption, index

    return user_store.path


async def test_image_upload_reports_stage_and_stores_sidecar_and_original_verbatim(
    user_store: WritableWorkspace, workspace_dir: Path
) -> None:
    """The stored original keeps its ancillary chunks, sanitising is the model's job."""
    raw, ctx = _png_with_metadata(), Mock()

    await workspace.upload(user_store, "photo.png", raw, ctx=ctx)

    ctx.set_stage.assert_any_call("Generating image description")
    assert (workspace_dir / "photo.png").read_bytes() == raw
    assert (workspace_dir / "photo.md").read_text() == "caption\n"


async def test_undescribed_image_replaces_entry_without_sidecar(
    user_store: WritableWorkspace, workspace_dir: Path, caption: Caption
) -> None:
    await workspace.upload(user_store, "photo.png", png_bytes())
    caption.text = None
    raw = _png_with_metadata()
    await workspace.upload(user_store, "photo.png", raw, overwrite=True)

    assert (workspace_dir / "photo.png").read_bytes() == raw
    assert not (workspace_dir / "photo.md").exists()


async def test_failed_index_leaves_files_for_reconcile(
    user_store: WritableWorkspace, workspace_dir: Path, index: FakeIndex
) -> None:
    index.failing = {"photo"}

    with pytest.raises(IndexingFailed):
        await workspace.upload(user_store, "photo.png", png_bytes())

    assert (workspace_dir / "photo.png").exists()
    assert (workspace_dir / "photo.md").exists()


async def test_markdown_and_companion_original_land_as_one_entry(
    user_store: WritableWorkspace, workspace_dir: Path, index: FakeIndex
) -> None:
    await workspace.upload(
        user_store, "report.md", b"# Report\n", companion=("report.pdf", b"%PDF")
    )

    assert (workspace_dir / "report.md").read_text() == "# Report\n"
    assert (workspace_dir / "report.pdf").read_bytes() == b"%PDF"
    assert [e.original_path for e in index.indexed] == ["report.pdf"]


async def test_upload_into_assets_is_refused(
    user_store: WritableWorkspace, workspace_dir: Path
) -> None:
    """An `.assets` payload would be disowned by its entry, so no upload lands there."""
    with pytest.raises(ChangeRefused) as exc:
        await workspace.upload(user_store, "notes/report.assets/fig1.md", b"x")

    assert exc.value.status_code == 400
    assert not (workspace_dir / "notes").exists()


async def test_replace_restores_entry_when_staged_install_fails(
    user_store: WritableWorkspace, workspace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await workspace.upload(user_store, "photo.png", b"old image")
    assets = workspace_dir / "photo.assets"
    assets.mkdir()
    (assets / "old.png").write_bytes(b"old asset")
    real_rename = Anchor.rename
    failed = False

    def fail_new_original(
        self: Anchor, source: Path, target: Path, *, durable: bool = False
    ) -> None:
        nonlocal failed
        if (
            not failed
            and source.name == "photo.png"
            and source.parent.parent.name == "new"
        ):
            failed = True
            raise OSError("simulated replacement failure")

        real_rename(self, source, target, durable=durable)

    monkeypatch.setattr(Anchor, "rename", fail_new_original)

    with pytest.raises(OSError, match="simulated replacement failure"):
        await workspace.replace_original(
            user_store, "photo.png", b"new image", new_filename="photo.png"
        )

    assert (workspace_dir / "photo.png").read_bytes() == b"old image"
    assert (workspace_dir / "photo.md").read_text() == "caption\n"
    assert (assets / "old.png").read_bytes() == b"old asset"


async def test_replacement_reuses_chunks_when_the_projection_is_current(
    user_store: WritableWorkspace, workspace_dir: Path, index: FakeIndex
) -> None:
    await workspace.upload(user_store, "photo.png", png_bytes())

    await workspace.replace_original(
        user_store, "photo.md", b"new image", new_filename="Photo.JPG"
    )

    assert not (workspace_dir / "photo.png").exists()
    assert (workspace_dir / "photo.jpg").read_bytes() == b"new image"
    assert (workspace_dir / "photo.md").read_text() == "caption\n"
    state = index.rows[user_store.store_key, "photo"].state
    assert state.metadata.original_path == "photo.jpg"
    assert state.content_stat == ContentStat.from_path(workspace_dir / "photo.md")
    assert len(index.indexed) == 1


async def test_a_failed_index_leaves_the_replaced_row_naming_the_new_files(
    user_store: WritableWorkspace,
    workspace_dir: Path,
    index: FakeIndex,
    caption: Caption,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await workspace.upload(user_store, "photo.png", png_bytes())
    caption.text = "new caption\n"
    monkeypatch.setattr(
        indexing, "chunk_and_index_document", AsyncMock(side_effect=RuntimeError)
    )

    with pytest.raises(IndexingFailed):
        await workspace.replace_original(
            user_store, "photo.md", b"new image", new_filename="photo.jpg"
        )

    assert (workspace_dir / "photo.jpg").exists()
    state = index.rows[user_store.store_key, "photo"].state
    assert state.metadata.original_path == "photo.jpg"
    # The stat of the replaced description, so a reconcile reads the new one.
    assert state.content_stat != ContentStat.from_path(workspace_dir / "photo.md")


async def test_reconversion_reuses_retained_asset_chunks_and_deletes_removed_rows(
    user_store: WritableWorkspace, index: FakeIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    asset = "report.assets/keep.png"
    asset_entry = prepare._derived_entry(
        asset, "Caption", entry_kind="image", generated_by="vision", origin="extracted"
    )
    prepared = prepare.PreparedUpload(
        main=prepare._derived_entry(
            "report.pdf",
            "Report",
            entry_kind="convertible",
            generated_by="converter",
            origin="upload",
            assets_dir="report.assets",
        ),
        assets=(prepare._PreparedAsset(asset, b"image"),),
        asset_entries=(asset_entry,),
    )
    monkeypatch.setattr(
        prepare, "_prepare_convertible", AsyncMock(return_value=prepared)
    )
    await workspace.upload(user_store, "report.pdf", b"%PDF")
    index.add(user_store, entry("report.assets/stale"))
    index.indexed.clear()

    await workspace.reconvert(user_store, "report.md")

    assert index.stems(user_store) == ["report", "report.assets/keep"]
    assert index.indexed == []


async def test_a_conversion_cut_short_drops_the_stale_projection_until_a_retry_converts(
    user_store: WritableWorkspace,
    workspace_dir: Path,
    index: FakeIndex,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither searchable nor indexed again from disk, while the entry stays for its retry."""
    prepared = prepare.PreparedUpload(
        main=prepare._derived_entry(
            "report.pdf",
            "Report",
            entry_kind="convertible",
            generated_by="converter",
            origin="upload",
        )
    )
    converted = AsyncMock(return_value=prepared)
    monkeypatch.setattr(prepare, "_prepare_convertible", converted)
    await workspace.upload(user_store, "report.pdf", b"%PDF")
    cut_short = prepare.ConversionCutShort(status_code=500, detail="cut short")
    monkeypatch.setattr(
        prepare, "_prepare_convertible", AsyncMock(side_effect=cut_short)
    )

    with pytest.raises(prepare.ConversionCutShort):
        await workspace.reconvert(user_store, "report.md")

    assert not (workspace_dir / "report.md").exists()
    assert index.rows[user_store.store_key, "report"].state.content_digest is None
    index.indexed.clear()

    assert await workspace.sync_entries_from_disk(user_store, ["report.md"]) == 0
    assert index.stems(user_store) == ["report"]
    assert index.indexed == []

    monkeypatch.setattr(prepare, "_prepare_convertible", converted)
    await workspace.reconvert(user_store, "report.pdf")

    assert (workspace_dir / "report.md").read_text() == "Report"
    assert [entry.stem_path for entry in index.indexed] == ["report"]


@pytest.mark.parametrize(("name", "kept"), [("notes.txt", True), ("notes.ini", False)])
async def test_an_upload_over_an_entry_keeps_or_takes_every_companion(
    user_store: WritableWorkspace,
    workspace_dir: Path,
    index: FakeIndex,
    name: str,
    kept: bool,
) -> None:
    """Over its own original the cbrkit companions stay and the payload is converted afresh, over another suffix all go."""
    await workspace.upload(user_store, "notes.txt", b"old")
    companions = [
        Part("notes", kind, ".txt").path for kind in ("assets", *COMPANION_SUFFIXES)
    ]

    for path in companions:
        if Part.of(path).kind == "assets":
            (workspace_dir / path).mkdir()
        else:
            (workspace_dir / path).write_text("{}")

    await workspace.upload(user_store, name, b"new", overwrite=True)

    assert [(workspace_dir / path).exists() for path in companions] == [
        kept and Part.of(path).kind != "assets" for path in companions
    ]
    assert (workspace_dir / name).read_bytes() == b"new"
    assert len(index.indexed) == 2


async def test_reconvert_refuses_an_original_changed_meanwhile(
    user_store: WritableWorkspace, workspace_dir: Path, caption: Caption
) -> None:
    """A change to the original during the conversion wins."""
    await workspace.upload(user_store, "photo.png", png_bytes())
    caption.text = "new caption\n"

    def edit() -> None:
        _ = (workspace_dir / "photo.png").write_bytes(b"edited meanwhile")

    caption.meanwhile = edit

    with pytest.raises(ChangeRefused) as exc:
        await workspace.reconvert(user_store, "photo.md")

    assert exc.value.status_code == 409
    assert (workspace_dir / "photo.png").read_bytes() == b"edited meanwhile"
    assert (workspace_dir / "photo.md").read_text() == "caption\n"


async def test_upload_dates_the_entry_and_reconvert_keeps_it(
    user_store: WritableWorkspace, workspace_dir: Path
) -> None:
    modified_at = datetime(2020, 5, 17, 12, 30, tzinfo=UTC)
    await workspace.upload(
        user_store, "photo.png", png_bytes(), modified_at=modified_at
    )
    await workspace.reconvert(user_store, "photo.md")

    for name in ("photo.png", "photo.md"):
        assert (workspace_dir / name).stat().st_mtime == modified_at.timestamp()


async def test_reprocess_failure_preserves_existing_entry(
    user_store: WritableWorkspace, workspace_dir: Path, caption: Caption
) -> None:
    """A failed reconversion leaves the prior entry intact, never destroyed.

    Every workspace write happens at commit, so a failure (or cancel) during
    the lock-free conversion cannot strip the original or its description,
    the guarantee that makes a cancellable reconvert or replace safe.
    """
    await workspace.upload(user_store, "photo.png", png_bytes())
    original = (workspace_dir / "photo.png").read_bytes()

    caption.fails = True

    with pytest.raises(RuntimeError):
        await workspace.replace_original(
            user_store, "photo.png", b"new bytes", new_filename="photo.png"
        )

    assert (workspace_dir / "photo.png").read_bytes() == original
    assert (workspace_dir / "photo.md").exists()
