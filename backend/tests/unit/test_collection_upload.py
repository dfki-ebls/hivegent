"""Unit tests for the ZIP collection importer.

Stateless: the DB-touching upload is replaced by one that lands the files.
This exercises the importer's file and stem bookkeeping without a live database.
"""

import stat
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hivegent.metadata import EntryOrigin
from hivegent.shared.zips import extended_timestamp
from hivegent.store import WritableWorkspace
from hivegent.tools.changes import ChangeRefused
from hivegent.tools.entries import Part
from hivegent.types import CollectionCompleteEvent
from hivegent.workspace import collections


def _make_zip(directory: Path, files: dict[str, bytes]) -> Path:
    """Zip real files, not ``writestr``, so each entry is a regular file the importer's symlink guard admits."""
    source = directory / "src"
    source.mkdir()
    archive = directory / "collection.zip"

    with zipfile.ZipFile(archive, "w") as zf:
        for name, data in files.items():
            member = source / name
            member.parent.mkdir(parents=True, exist_ok=True)
            member.write_bytes(data)
            zf.write(member, name)

    return archive


@dataclass(slots=True)
class Progress:
    """The counts a collection import reports."""

    counts: list[tuple[int, int]] = field(default_factory=list)

    def set_stage(self, stage: str) -> None:
        _ = stage

    def set_progress(self, current: int, total: int) -> None:
        self.counts.append((current, total))


async def _run(
    store: WritableWorkspace, archive: Path, progress: Progress | None = None
) -> CollectionCompleteEvent:
    return await collections.process_collection(store, archive, progress or Progress())


def _failures(complete: CollectionCompleteEvent) -> dict[str, str]:
    return {f.path: f.reason for f in complete.failed_files}


@dataclass(slots=True)
class Landing:
    """The upload that lands each file and its companion original in the workspace."""

    directory: Path
    paths: list[str] = field(default_factory=list[str])
    dates: list[datetime] = field(default_factory=list[datetime])
    fails: bool = False

    @property
    def files(self) -> set[str]:
        return {
            path.relative_to(self.directory).as_posix()
            for path in self.directory.rglob("*")
            if path.is_file()
        }

    async def __call__(
        self,
        store: WritableWorkspace,
        filepath: str,
        content: bytes,
        *,
        modified_at: datetime,
        origin: EntryOrigin,
        companion: tuple[str, bytes] | None,
    ) -> None:
        _ = store, origin

        if self.fails:
            raise RuntimeError("conversion failed")

        self.paths.append(filepath)
        self.dates.append(modified_at)
        (self.directory / filepath).parent.mkdir(parents=True, exist_ok=True)
        (self.directory / filepath).write_bytes(content)

        if companion is not None:
            path, data = companion
            (self.directory / path).write_bytes(data)


@pytest.fixture()
def landing(user_store: WritableWorkspace, monkeypatch: pytest.MonkeyPatch) -> Landing:
    kept = Landing(user_store.path)
    kept.directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(collections, "upload", kept)

    return kept


async def test_cbrkit_companions_stay_out(
    user_store: WritableWorkspace, tmp_path: Path, landing: Landing
) -> None:
    sidecar, cache = (Part("cars", kind, ".csv").path for kind in ("sidecar", "cache"))
    archive = _make_zip(tmp_path, {"cars.csv": b"a\n1\n", sidecar: b"{}", cache: b""})

    complete = await _run(user_store, archive)

    assert (landing.paths, complete.failed_files) == (["cars.csv"], [])


async def test_os_junk_is_skipped_and_a_top_level_directory_is_kept(
    user_store: WritableWorkspace, tmp_path: Path, landing: Landing
) -> None:
    """Finder and Explorer metadata ride along with directory uploads, they neither convert nor fail."""
    archive = _make_zip(
        tmp_path,
        {
            "docs/a.md": b"# body",
            ".DS_Store": b"\x00\x00\x00\x01Bud1",
            "__MACOSX/._a.md": b"appledouble",
            "sub/Thumbs.db": b"thumbs",
        },
    )

    complete = await _run(user_store, archive)

    assert landing.paths == ["docs/a.md"]
    assert complete.failed_files == [] and complete.markdown_files == 1


async def test_progress_seeds_zero_before_the_first_conversion(
    user_store: WritableWorkspace, tmp_path: Path, landing: Landing
) -> None:
    """The tray has a live counter before the first, potentially minutes-long, conversion."""
    archive = _make_zip(tmp_path, {"A.md": b"# a", "B.md": b"# b"})

    progress = Progress()
    _ = await _run(user_store, archive, progress)

    assert progress.counts == [(0, 2), (1, 2), (2, 2)]


async def test_companion_original_is_dropped_when_its_owning_markdown_fails(
    user_store: WritableWorkspace, tmp_path: Path, landing: Landing
) -> None:
    """No orphan original is left on disk with no SQL row."""
    landing.fails = True
    archive = _make_zip(tmp_path, {"M.md": b"# body", "M.pdf": b"%PDF-1.4"})
    progress = Progress()

    complete = await _run(user_store, archive, progress)

    assert progress.counts == [(0, 2), (2, 2)]
    assert _failures(complete) == {
        "M.md": collections._REASON_CONVERSION.en,
        "M.pdf": collections._REASON_OWNER_FAILED.en,
    }
    assert landing.files == set()


@pytest.mark.parametrize(
    ("members", "failed", "markdown", "attachments", "landed"),
    [
        (["N.md", "N.pdf"], [], 1, 1, {"N.md", "N.pdf"}),
        # The markdown owns the entry even where its original sorts first.
        (["report.docx", "report.md"], [], 1, 1, {"report.md", "report.docx"}),
        # An entry has one original, so a second one cannot be folded in.
        (["B.md", "B.pdf", "B.rtf"], ["B.rtf"], 1, 1, {"B.md", "B.pdf"}),
        (["A.docx", "A.pdf"], ["A.pdf"], 0, 1, {"A.docx"}),
    ],
)
async def test_a_stem_has_one_original_which_a_markdown_adopts(
    user_store: WritableWorkspace,
    tmp_path: Path,
    landing: Landing,
    members: list[str],
    failed: list[str],
    markdown: int,
    attachments: int,
    landed: set[str],
) -> None:
    archive = _make_zip(tmp_path, {name: b"x" for name in members})
    progress = Progress()

    complete = await _run(user_store, archive, progress)

    assert progress.counts == [
        (len(failed), len(members)),
        (len(members), len(members)),
    ]
    assert _failures(complete) == dict.fromkeys(
        failed, collections._REASON_NAME_CONFLICT.en
    )
    assert (complete.markdown_files, complete.converted_attachments) == (
        markdown,
        attachments,
    )
    assert landing.files == landed


@pytest.mark.parametrize(
    ("dos_hour", "extra"),
    [
        (12, b""),
        # A DOS date in local time defers to the exact extended timestamp.
        (14, extended_timestamp(datetime(2020, 5, 17, 12, 30, tzinfo=UTC).timestamp())),
    ],
)
async def test_member_date_reaches_the_upload(
    user_store: WritableWorkspace,
    tmp_path: Path,
    landing: Landing,
    dos_hour: int,
    extra: bytes,
) -> None:
    archive = tmp_path / "collection.zip"
    info = zipfile.ZipInfo("doc.md", date_time=(2020, 5, 17, dos_hour, 30, 0))
    info.extra = extra
    info.external_attr = (stat.S_IFREG | 0o644) << 16

    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(info, b"# body")

    _ = await _run(user_store, archive)

    assert landing.dates == [datetime(2020, 5, 17, 12, 30, tzinfo=UTC)]


@pytest.mark.parametrize("mode", [0, stat.S_IFLNK | 0o777])
def test_a_unix_member_must_say_it_is_a_regular_file(tmp_path: Path, mode: int) -> None:
    archive = tmp_path / "collection.zip"
    info = zipfile.ZipInfo("doc.md")
    info.create_system = 3
    # Keep a DOS archive bit so zipfile leaves the Unix mode zero intact.
    info.external_attr = (mode << 16) | 0x20

    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(info, b"# body")

    with zipfile.ZipFile(archive) as zf:
        assert zf.getinfo("doc.md").external_attr >> 16 == mode

    with pytest.raises(ChangeRefused):
        collections.validate_collection_archive(archive)
