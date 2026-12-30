"""Qualifies the `pages` stage: from chunk archives on the NAS to a finished pages file.

Chunks are tiny real `.tar.gz` archives built from the fixture records and put straight where a
download leaves them. The stage runs in-process (`parse_workers=1`) except for one test that
starts a real process pool. A "kill" is an exception raised from inside the cleaner or the writer.
"""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import tarfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from wiki_mirror import build, pagebuild
from wiki_mirror.build import BuildError, BuildState, write_build_state
from wiki_mirror.config import MirrorConfig
from wiki_mirror.pagebuild import PagesState, read_pages_state, run_pages
from wiki_mirror.pagehtml import CLEANER_VERSION, CleanPage, Section, clean_page
from wiki_mirror.pagestore import (
    PageRow,
    PageStoreWriter,
    building_path,
    compress_html,
    pages_info,
    pages_path,
    read_page,
)
from wiki_mirror.parse import parse_record
from wiki_mirror.records import SnapshotMeta

Records = dict[str, dict[str, object]]
Cleaner = Callable[[str], CleanPage]

CHUNK_0 = "enwiki_namespace_0_chunk_0"
CHUNK_1 = "enwiki_namespace_0_chunk_1"
NOW = datetime(2026, 12, 29, 10, 0, 5, tzinfo=UTC)


def _write_chunk(path: Path, records: list[dict[str, object]]) -> Path:
    """Write a chunk archive holding the records as one NDJSON member."""
    payload = ("\n".join(json.dumps(record) for record in records) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("chunk.ndjson")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return path


def _ids(record: Mapping[str, Any]) -> tuple[int, int]:
    """A fixture record's page id and revision id."""
    return int(record["identifier"]), int(record["version"]["identifier"])


def _html(record: Mapping[str, Any]) -> str:
    """A fixture record's HTML."""
    return str(record["article_body"]["html"])


@pytest.fixture
def config(tmp_path: Path) -> MirrorConfig:
    """Settings that keep everything under tmp_path and clean in-process."""
    return MirrorConfig(
        snapshot_dir=tmp_path / "nas",
        data_dir=tmp_path / "data",
        parse_workers=1,
        # The floor reads the real disk; its own test fakes `shutil.disk_usage`.
        min_free_disk_gb=0,
    )


@pytest.fixture
def records(wme_records: Records) -> list[dict[str, Any]]:
    """The eight fixture records."""
    return list(wme_records.values())


@pytest.fixture
def chunks(
    config: MirrorConfig, snapshot: SnapshotMeta, records: list[dict[str, Any]]
) -> dict[str, Path]:
    """Two chunks on the NAS: four records each, the second also holding a newer duplicate."""
    newer = json.loads(json.dumps(records[0]))
    newer["version"]["identifier"] += 1
    directory = build.snapshot_dir(config, snapshot)
    return {
        CHUNK_0: _write_chunk(directory / f"{CHUNK_0}.tar.gz", records[:4]),
        CHUNK_1: _write_chunk(directory / f"{CHUNK_1}.tar.gz", [*records[4:], newer]),
    }


def _run(config: MirrorConfig, snapshot: SnapshotMeta, **kwargs: Any) -> Path:
    """Run the stage with a fixed clock."""
    return run_pages(config, snapshot, utc_now=lambda: NOW, **kwargs)


def _rows(path: Path) -> list[tuple[Any, ...]]:
    """Every row of a finished pages file, in page-id order."""
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        return conn.execute(
            "SELECT page_id, revision_id, html, contents FROM pages ORDER BY page_id"
        ).fetchall()
    finally:
        conn.close()


def _kill_on(html: str, problem: BaseException) -> Cleaner:
    """A cleaner that raises `problem` when it meets `html`."""

    def clean(source: str) -> CleanPage:
        if source == html:
            raise problem
        return clean_page(source)

    return clean


def _counting(seen: list[str]) -> Cleaner:
    """The real cleaner, noting each document it is given."""

    def clean(source: str) -> CleanPage:
        seen.append(source)
        return clean_page(source)

    return clean


def _refuse(source: str) -> CleanPage:
    """A cleaner for a run that must not clean anything."""
    raise KeyboardInterrupt  # not an Exception, so the stage cannot count it and carry on


# -- a full run ---------------------------------------------------------------------------------


@pytest.mark.contract
def test_run_pages_stores_a_cleaned_page_for_each_record_the_article_store_would_hold(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    records: list[dict[str, Any]],
    chunks: dict[str, Path],
) -> None:
    path = _run(config, snapshot)
    assert path == pages_path(config.data_dir, snapshot)
    info = pages_info(path)
    assert info is not None
    assert (info.snapshot, info.cleaner_version, info.pages) == (snapshot, CLEANER_VERSION, 8)
    assert all(parse_record(record) is not None for record in records)
    newest = _ids(records[0])[1] + 1
    for index, record in enumerate(records):
        page_id, revision_id = _ids(record)
        page = read_page(path, page_id)
        expected = clean_page(_html(record))
        assert page is not None
        assert page.revision_id == (newest if index == 0 else revision_id)
        assert (page.html, page.contents) == (expected.html, expected.contents)


@pytest.mark.contract
def test_run_pages_ends_with_a_complete_state_stamped_by_the_clock(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    _run(config, snapshot)
    assert read_pages_state(config.data_dir) == PagesState(
        snapshot_date="2026-10-01",
        phase="complete",
        chunks_total=2,
        chunks_done=2,
        pages=8,
        cleaner_version=CLEANER_VERSION,
        updated_at="2026-12-29T10:00:05Z",
    )
    assert [entry.name for entry in (config.data_dir / "state").iterdir()] == ["pages.json"]
    assert list((config.data_dir / "tmp").rglob("*")) == []


@pytest.mark.contract
def test_run_pages_says_running_while_it_works(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    seen: list[PagesState] = []

    def clean(source: str) -> CleanPage:
        seen.append(read_pages_state(config.data_dir))
        return clean_page(source)

    _run(config, snapshot, clean=clean)
    assert (seen[0].phase, seen[0].chunks_done, seen[0].pages) == ("running", 0, 0)
    assert (seen[-1].phase, seen[-1].chunks_done, seen[-1].pages) == ("running", 1, 4)


@pytest.mark.contract
def test_run_pages_ingests_a_spool_longer_than_one_batch(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pagebuild, "_INGEST_BATCH", 3)
    assert len(_rows(_run(config, snapshot))) == 8


# -- killed and resumed -------------------------------------------------------------------------


@pytest.mark.contract
def test_run_pages_killed_while_cleaning_the_second_chunk_resumes_where_it_was(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    records: list[dict[str, Any]],
    chunks: dict[str, Path],
) -> None:
    with pytest.raises(KeyboardInterrupt):
        _run(config, snapshot, clean=_kill_on(_html(records[5]), KeyboardInterrupt()))
    state = read_pages_state(config.data_dir)
    assert (state.phase, state.chunks_done, state.pages) == ("failed", 1, 4)
    assert state.error == "KeyboardInterrupt"
    assert not pages_path(config.data_dir, snapshot).exists()

    seen: list[str] = []
    resumed = _rows(_run(config, snapshot, clean=_counting(seen)))
    assert len(seen) == 5  # only the second chunk's records
    other = config.model_copy(update={"data_dir": config.data_dir.with_name("other")})
    assert resumed == _rows(_run(other, snapshot))


@pytest.mark.contract
def test_run_pages_ingest_failure_keeps_the_first_chunk_and_the_next_run_finishes(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = PageStoreWriter.add_many
    calls: list[int] = []

    def add_many(self: PageStoreWriter, rows: Any) -> int:
        calls.append(1)
        if len(calls) == 2:
            msg = "disk I/O error"
            raise sqlite3.OperationalError(msg)
        return real(self, rows)

    with monkeypatch.context() as patch:
        patch.setattr(PageStoreWriter, "add_many", add_many)
        with pytest.raises(BuildError, match=rf"1 of 2 chunks failed; first: {CHUNK_1}"):
            _run(config, snapshot)
    state = read_pages_state(config.data_dir)
    assert (state.phase, state.chunks_done, state.pages) == ("failed", 1, 4)
    assert state.error.startswith("BuildError: 1 of 2 chunks failed")
    assert "disk I/O" not in state.error
    assert len(_rows(_run(config, snapshot))) == 8


@pytest.mark.contract
def test_run_pages_killed_between_ingest_and_the_checkpoint_replays_the_chunk(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def killed(self: PageStoreWriter, chunk_id: str) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(PageStoreWriter, "mark_chunk_done", killed)
        with pytest.raises(KeyboardInterrupt):
            _run(config, snapshot)
    path = _run(config, snapshot)
    info = pages_info(path)
    assert info is not None
    assert (info.pages, len(_rows(path))) == (8, 8)


@pytest.mark.contract
def test_run_pages_killed_just_before_the_rename_finalizes_without_reading_the_nas(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = Path.replace
    final = pages_path(config.data_dir, snapshot)

    def replace(self: Path, target: Path) -> Path:
        if target == final:
            raise KeyboardInterrupt
        return real(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace)
        with pytest.raises(KeyboardInterrupt):
            _run(config, snapshot)
    assert not final.exists()
    for archive in chunks.values():
        archive.unlink()  # every chunk is in: nothing more is needed from the NAS
    assert len(_rows(_run(config, snapshot, clean=_refuse))) == 8


# -- a finished file, and what replaces it -------------------------------------------------------


@pytest.mark.contract
def test_run_pages_a_finished_file_is_returned_untouched(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    path = _run(config, snapshot)
    before = path.stat()
    (config.data_dir / "state" / "pages.json").write_text(
        '{"phase": "running"}', encoding="utf-8"
    )  # a kill between the rename and the last state write
    assert _run(config, snapshot, clean=_refuse) == path
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    state = read_pages_state(config.data_dir)
    assert (state.phase, state.chunks_done, state.pages) == ("complete", 2, 8)


@pytest.mark.contract
def test_run_pages_a_finished_file_of_another_cleaner_version_is_replaced_only_when_whole(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    records: list[dict[str, Any]],
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _run(config, snapshot)
    monkeypatch.setattr(pagebuild, "CLEANER_VERSION", CLEANER_VERSION + 1)
    with pytest.raises(KeyboardInterrupt):
        _run(config, snapshot, clean=_kill_on(_html(records[5]), KeyboardInterrupt()))
    old = pages_info(path)
    assert old is not None
    assert (old.cleaner_version, old.pages) == (CLEANER_VERSION, 8)  # still served meanwhile
    _run(config, snapshot)
    new = pages_info(path)
    assert new is not None
    assert (new.cleaner_version, new.pages) == (CLEANER_VERSION + 1, 8)


@pytest.mark.contract
def test_run_pages_a_damaged_finished_file_is_built_again(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    path = pages_path(config.data_dir, snapshot)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database " * 100)
    assert len(_rows(_run(config, snapshot))) == 8


@pytest.mark.contract
@pytest.mark.parametrize("difference", ["cleaner", "chunk-list", "date"])
def test_run_pages_discards_an_unfinished_file_of_another_cleaner_or_snapshot(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path], difference: str
) -> None:
    recorded = {
        "cleaner": snapshot,
        "chunk-list": SnapshotMeta(snapshot.identifier, snapshot.date, 8, (CHUNK_0,)),
        "date": SnapshotMeta(snapshot.identifier, "2026-09-01", 8, snapshot.chunk_ids),
    }[difference]
    version = CLEANER_VERSION + 1 if difference == "cleaner" else CLEANER_VERSION
    building = building_path(pages_path(config.data_dir, snapshot))
    stale = PageStoreWriter.create(building, recorded, cleaner_version=version)
    stale.add_many([PageRow(999, 1, compress_html("stale"), "[]")])
    stale.mark_chunk_done(CHUNK_0)
    stale.close()
    path = _run(config, snapshot)
    assert read_page(path, 999) is None
    info = pages_info(path)
    assert info is not None
    assert (info.snapshot, info.cleaner_version, info.pages) == (snapshot, CLEANER_VERSION, 8)


@pytest.mark.contract
def test_run_pages_discards_an_unfinished_file_that_is_damaged(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    building = building_path(pages_path(config.data_dir, snapshot))
    building.parent.mkdir(parents=True)
    building.write_bytes(b"not a database " * 100)
    assert len(_rows(_run(config, snapshot))) == 8


@pytest.mark.contract
def test_run_pages_keeps_an_unfinished_file_it_merely_cannot_open(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    building = building_path(pages_path(config.data_dir, snapshot))
    PageStoreWriter.create(building, snapshot, cleaner_version=CLEANER_VERSION).close()
    before = building.read_bytes()

    def locked(path: Path) -> PageStoreWriter:
        msg = "database is locked"
        raise sqlite3.OperationalError(msg)

    monkeypatch.setattr(PageStoreWriter, "open", locked)
    with pytest.raises(sqlite3.OperationalError):
        _run(config, snapshot)
    assert building.read_bytes() == before
    assert read_pages_state(config.data_dir).error == "OperationalError"


# -- failures -----------------------------------------------------------------------------------


@pytest.mark.contract
def test_run_pages_missing_chunk_fails_before_any_work(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    chunks[CHUNK_1].unlink()
    with pytest.raises(BuildError, match=rf"1 chunk archives are missing.*{CHUNK_1}"):
        _run(config, snapshot, clean=_refuse)
    assert not (config.data_dir / "articles").exists()
    assert read_pages_state(config.data_dir).phase == "failed"


@pytest.mark.contract
def test_run_pages_corrupt_archive_fails_and_the_archive_is_still_there(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    sidecar = chunks[CHUNK_1].with_name(chunks[CHUNK_1].name + ".etag")
    sidecar.write_text('"abc"', encoding="utf-8")
    broken = chunks[CHUNK_1].read_bytes()[:100]
    chunks[CHUNK_1].write_bytes(broken)
    with pytest.raises(BuildError, match=CHUNK_1):
        _run(config, snapshot)
    assert chunks[CHUNK_1].read_bytes() == broken
    assert sidecar.is_file()
    assert read_pages_state(config.data_dir).phase == "failed"
    assert not pages_path(config.data_dir, snapshot).exists()


@pytest.mark.contract
@pytest.mark.parametrize("existing", [False, True], ids=["absent", "present"])
def test_run_pages_never_writes_the_build_state_or_the_article_store(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path], existing: bool
) -> None:
    state_file = config.data_dir / "state" / "build.json"
    if existing:
        write_build_state(config.data_dir, BuildState(phase="serving"))
    before = state_file.read_bytes() if existing else None
    chunks[CHUNK_1].write_bytes(chunks[CHUNK_1].read_bytes()[:100])
    with pytest.raises(BuildError):
        _run(config, snapshot)
    assert (state_file.read_bytes() if state_file.exists() else None) == before
    assert not list(config.data_dir.rglob("*.db"))


@pytest.mark.contract
def test_run_pages_below_the_disk_floor_refuses_before_creating_the_file(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    chunks: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Usage(NamedTuple):
        """What `shutil.disk_usage` returns."""

        total: int
        used: int
        free: int

    monkeypatch.setattr(build.shutil, "disk_usage", lambda _path: Usage(0, 0, 1024**3))
    guarded = config.model_copy(update={"min_free_disk_gb": 20})
    # 7.3 million records of 8 KB: the room the file itself needs is asked for too.
    large = SnapshotMeta(snapshot.identifier, snapshot.date, 7_300_000, snapshot.chunk_ids)
    with pytest.raises(BuildError, match=r"a new pages file.*56 GB of room.*76 GB in all"):
        _run(guarded, large, clean=_refuse)
    assert not (config.data_dir / "articles").exists()
    state = read_pages_state(config.data_dir)
    assert state.phase == "failed"
    assert "free disk" in state.error


@pytest.mark.contract
def test_run_pages_a_record_the_cleaner_raises_on_is_skipped_and_counted_without_its_title(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    records: list[dict[str, Any]],
    chunks: dict[str, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    title = records[2]["name"]
    with caplog.at_level(logging.DEBUG, logger="wiki_mirror"):
        path = _run(config, snapshot, clean=_kill_on(_html(records[2]), ValueError(title)))
    assert read_page(path, _ids(records[2])[0]) is None
    assert len(_rows(path)) == 7
    counted = [r for r in caplog.records if r.__dict__.get("event") == "records_failed"]
    assert [r.getMessage() for r in counted] == [
        "pages: skipped 1 records the cleaner raised on (last: ValueError)"
    ]
    assert all(record["name"] not in caplog.text for record in records)


@pytest.mark.contract
def test_run_pages_cleaner_failing_on_every_record_fails_the_chunk(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    def broken(source: str) -> CleanPage:
        msg = "regression"
        raise TypeError(msg)

    with pytest.raises(BuildError, match=r"failed on every record of the chunk \(TypeError\)"):
        _run(config, snapshot, clean=broken)
    assert not pages_path(config.data_dir, snapshot).exists()
    assert read_pages_state(config.data_dir).chunks_done == 0


@pytest.mark.unit
def test_run_pages_injected_cleaner_with_several_workers_is_refused(
    config: MirrorConfig, snapshot: SnapshotMeta
) -> None:
    pooled = config.model_copy(update={"parse_workers": 2})
    with pytest.raises(ValueError, match="parse_workers must be 1"):
        run_pages(pooled, snapshot, clean=clean_page)
    assert not config.data_dir.exists()


@pytest.mark.contract
def test_run_pages_state_that_cannot_be_written_does_not_hide_the_failure(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    (config.data_dir / "state" / "pages.json").mkdir(parents=True)  # a write there fails
    chunks[CHUNK_1].unlink()
    with pytest.raises(BuildError, match="missing from the NAS"):
        _run(config, snapshot)


@pytest.mark.contract
def test_run_pages_with_a_process_pool_and_the_real_cleaner(
    config: MirrorConfig, snapshot: SnapshotMeta, records: list[dict[str, Any]]
) -> None:
    three = SnapshotMeta(
        snapshot.identifier, snapshot.date, 8, (CHUNK_0, CHUNK_1, "enwiki_namespace_0_chunk_2")
    )
    pooled = config.model_copy(update={"parse_workers": 2})
    directory = build.snapshot_dir(pooled, three)
    for chunk_id, part in zip(
        three.chunk_ids, (records[:3], records[3:6], records[6:]), strict=True
    ):
        _write_chunk(directory / f"{chunk_id}.tar.gz", part)
    path = _run(pooled, three)
    assert [row[0] for row in _rows(path)] == sorted(_ids(record)[0] for record in records)
    page = read_page(path, _ids(records[0])[0])
    assert page is not None
    assert page.html == clean_page(_html(records[0])).html


# -- which records are kept ---------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "change",
    [
        {},
        {"namespace": {"identifier": 1}},
        {"namespace": {"identifier": "0"}},
        {"namespace": {}},
        {"namespace": None},
        {"identifier": None},
        {"identifier": True},
        {"identifier": "123"},
        {"identifier": "x"},
        {"name": None},
        {"name": "  "},
        {"version": None},
        {"version": {}},
        {"article_body": None},
        {"article_body": {"html": " "}},
        {"article_body": {"html": 5}},
    ],
)
def test_page_source_keeps_the_records_parse_record_keeps(change: dict[str, object]) -> None:
    record: dict[str, object] = {
        "identifier": 1,
        "name": "A",
        "version": {"identifier": 2},
        "article_body": {"html": "<p>Text.</p>"},
        **change,
    }
    article = parse_record(record)
    found = pagebuild._page_source(record)
    assert (found is None) == (article is None)
    if found is not None and article is not None:
        assert found[:2] == (article.page_id, article.revision_id)


@pytest.mark.unit
def test_read_spool_cut_short_raises(tmp_path: Path) -> None:
    spool = tmp_path / "chunk.pages"
    spool.write_bytes(pagebuild._FRAME.pack(1, 2, 10, 2) + b"short")
    with pytest.raises(BuildError, match="cut short"):
        list(pagebuild._read_spool(spool))


# -- the state file -----------------------------------------------------------------------------


@pytest.mark.unit
def test_read_pages_state_without_a_file_is_idle_and_empty(tmp_path: Path) -> None:
    assert read_pages_state(tmp_path) == PagesState()


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [b"{truncated", b"[1]", b'{"phase": "exploding"}', b'{"phase": []}', b"\xff", b"[" * 100_000],
    ids=["cut", "list", "phase", "phase-type", "bytes", "deep"],
)
def test_read_pages_state_unreadable_file_is_idle_with_an_error(
    tmp_path: Path, content: bytes
) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "pages.json").write_bytes(content)
    state = read_pages_state(tmp_path)
    assert (state.phase, state.error) == ("idle", "the pages state file is unreadable")


@pytest.mark.unit
def test_read_pages_state_ignores_fields_it_does_not_know(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "pages.json").write_text(
        '{"phase": "complete", "future": 1, "pages": 3}', encoding="utf-8"
    )
    assert read_pages_state(tmp_path) == PagesState(phase="complete", pages=3)


@pytest.mark.unit
@pytest.mark.parametrize("name", ["snapshot_date", "error", "updated_at"])
def test_read_pages_state_lone_surrogate_in_a_text_is_replaced(tmp_path: Path, name: str) -> None:
    # JSON can spell it, and a page that printed it would be a 500.
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "pages.json").write_text(
        f'{{"phase": "failed", "{name}": "a \\ud800 b"}}', encoding="utf-8"
    )
    assert getattr(read_pages_state(tmp_path), name) == "a ? b"


@pytest.mark.unit
def test_pages_state_unknown_phase_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown pages phase"):
        PagesState(phase="exploding")


@pytest.mark.unit
def test_section_contents_cross_the_spool_as_they_are(
    config: MirrorConfig, snapshot: SnapshotMeta, chunks: dict[str, Path]
) -> None:
    headed = (Section(2, 'Zo\u00eb "<&>"', "Zo\u00eb_2"),)
    path = _run(config, snapshot, clean=lambda _: CleanPage("<p>\u00e9</p>", headed, 0))
    page = read_page(path, _rows(path)[0][0])
    assert page is not None
    assert (page.html, page.contents) == ("<p>\u00e9</p>", headed)
