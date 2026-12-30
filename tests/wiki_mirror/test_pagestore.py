"""Qualifies the pages file: writing, finalizing, reading, and refusing what it cannot serve.

Everything is a small real SQLite file under `tmp_path`. The kills between `finalize`'s steps are
made by failing the one call each step makes; nothing sleeps and nothing leaves the directory.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
import zstandard

from wiki_mirror import pagestore
from wiki_mirror.pagehtml import Section
from wiki_mirror.pagestore import (
    PageRow,
    PagesInfo,
    PageStoreError,
    PageStoreWriter,
    StoredPage,
    building_path,
    compress_html,
    discard_building,
    pages_info,
    pages_path,
    read_page,
)
from wiki_mirror.records import SnapshotMeta

CONTENTS = '[[2, "History", "History"], [3, "Zo\\u00eb & <co>", "Zoe"]]'


def _row(page_id: int = 7, revision_id: int = 100, html: str = "<p>x</p>") -> PageRow:
    """One row as the stage would write it."""
    return PageRow(page_id, revision_id, compress_html(html), CONTENTS)


def _writer(tmp_path: Path, snapshot: SnapshotMeta, *rows: PageRow) -> PageStoreWriter:
    """A new unfinished file holding `rows`, every chunk marked done."""
    building = building_path(pages_path(tmp_path, snapshot))
    writer = PageStoreWriter.create(building, snapshot, cleaner_version=3)
    writer.add_many(rows)
    for chunk_id in snapshot.chunk_ids:
        writer.mark_chunk_done(chunk_id)
    return writer


def _built(tmp_path: Path, snapshot: SnapshotMeta, *rows: PageRow) -> Path:
    """A finished pages file holding `rows`."""
    final = pages_path(tmp_path, snapshot)
    _writer(tmp_path, snapshot, *rows).finalize(final)
    return final


def _sql(path: Path, statement: str, *values: object) -> None:
    """Change a file behind the module's back."""
    conn = sqlite3.connect(path)
    with conn:
        conn.execute(statement, values)
    conn.close()


def _names(directory: Path) -> list[str]:
    """The file names in a directory."""
    return sorted(entry.name for entry in directory.iterdir())


@pytest.mark.unit
def test_pages_path_sits_beside_the_article_store(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    path = pages_path(tmp_path, snapshot)
    assert path == tmp_path / "articles" / "enwiki_namespace_0_20261001.pages"
    assert building_path(path).name == "enwiki_namespace_0_20261001.pages.building"


@pytest.mark.unit
def test_read_page_after_finalize_returns_the_page_and_its_contents(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    final = _built(tmp_path, snapshot, _row(html="<p>Zo\u00eb</p>"))
    assert read_page(final, 7) == StoredPage(
        page_id=7,
        revision_id=100,
        html="<p>Zo\u00eb</p>",
        contents=(Section(2, "History", "History"), Section(3, "Zo\u00eb & <co>", "Zoe")),
        cleaner_version=3,
    )


@pytest.mark.unit
def test_pages_info_reports_the_snapshot_the_cleaner_version_and_the_count(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    final = _built(tmp_path, snapshot, _row(1), _row(2))
    assert pages_info(final) == PagesInfo(snapshot, cleaner_version=3, pages=2)


@pytest.mark.unit
def test_read_page_and_pages_info_missing_file_are_none(tmp_path: Path) -> None:
    path = tmp_path / "articles" / "nothing.pages"
    assert read_page(path, 7) is None
    assert pages_info(path) is None


@pytest.mark.unit
def test_read_page_missing_page_is_none(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    assert read_page(_built(tmp_path, snapshot, _row()), 8) is None


@pytest.mark.unit
def test_read_page_of_an_unfinished_file_raises(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    writer = _writer(tmp_path, snapshot, _row())
    building = building_path(pages_path(tmp_path, snapshot))
    with pytest.raises(PageStoreError):
        read_page(building, 7)  # while the writer holds it, rows still in the WAL
    writer.close()
    with pytest.raises(PageStoreError):
        read_page(building, 7)


@pytest.mark.unit
@pytest.mark.parametrize("content", [b"not a database at all " * 100, b""], ids=["junk", "empty"])
def test_read_page_and_pages_info_of_a_file_that_is_not_sqlite_raise(
    tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / "junk.pages"
    path.write_bytes(content)
    with pytest.raises(PageStoreError):
        read_page(path, 7)
    with pytest.raises(PageStoreError):
        pages_info(path)


@pytest.mark.unit
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE meta SET value = '2' WHERE key = 'schema'",
        "UPDATE meta SET value = '{}' WHERE key = 'snapshot'",
        "UPDATE meta SET value = 'x' WHERE key = 'cleaner_version'",
        "DELETE FROM meta WHERE key = 'pages'",
        "DROP TABLE pages",
    ],
    ids=["schema", "snapshot", "cleaner", "count", "table"],
)
def test_read_page_of_a_file_from_another_layout_raises(
    tmp_path: Path, snapshot: SnapshotMeta, statement: str
) -> None:
    final = _built(tmp_path, snapshot, _row())
    _sql(final, statement)
    with pytest.raises(PageStoreError):
        read_page(final, 7)


@pytest.mark.unit
def test_read_page_corrupt_blob_raises(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    final = _built(tmp_path, snapshot, _row(html="<p>" + "some words " * 50 + "</p>"))
    blob = bytearray(compress_html("<p>" + "some words " * 50 + "</p>"))
    blob[-1] ^= 0x01  # the checksum
    _sql(final, "UPDATE pages SET html = ?", bytes(blob))
    with pytest.raises(PageStoreError):
        read_page(final, 7)


@pytest.mark.unit
@pytest.mark.parametrize("value", [b"not zstd", "text, not a blob"], ids=["junk", "text"])
def test_read_page_blob_that_is_not_a_frame_raises(
    tmp_path: Path, snapshot: SnapshotMeta, value: object
) -> None:
    final = _built(tmp_path, snapshot, _row())
    _sql(final, "UPDATE pages SET html = ?", value)
    with pytest.raises(PageStoreError):
        read_page(final, 7)


@pytest.mark.unit
def test_read_page_frame_declaring_more_than_the_bound_is_refused(
    tmp_path: Path, snapshot: SnapshotMeta, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = _built(tmp_path, snapshot, _row(html="x" * 1000))
    monkeypatch.setattr(pagestore, "_MAX_PAGE_BYTES", 999)
    with pytest.raises(PageStoreError):
        read_page(final, 7)


@pytest.mark.unit
def test_read_page_frame_without_a_declared_size_is_bounded_too(
    tmp_path: Path, snapshot: SnapshotMeta, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = _built(tmp_path, snapshot, _row())
    silent = zstandard.ZstdCompressor(write_content_size=False).compress(b"x" * 1000)
    _sql(final, "UPDATE pages SET html = ?", silent)
    monkeypatch.setattr(pagestore, "_MAX_PAGE_BYTES", 999)
    with pytest.raises(PageStoreError):
        read_page(final, 7)


@pytest.mark.unit
def test_compress_html_over_the_bound_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pagestore, "_MAX_PAGE_BYTES", 5)
    with pytest.raises(ValueError, match="larger than a pages file holds"):
        compress_html("123456")


@pytest.mark.unit
@pytest.mark.parametrize(
    "contents",
    ["nope", "{}", '[[2, "a"]]', '[["2", "a", "b"]]', '[[2, "a", null]]', "[" * 100_000],
    ids=["not-json", "object", "short", "level", "anchor", "deep"],
)
def test_read_page_contents_of_another_shape_raise(
    tmp_path: Path, snapshot: SnapshotMeta, contents: str
) -> None:
    final = _built(tmp_path, snapshot, _row())
    _sql(final, "UPDATE pages SET contents = ?", contents)
    with pytest.raises(PageStoreError):
        read_page(final, 7)


@pytest.mark.unit
def test_add_many_highest_revision_wins_in_either_order(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    newer_first = (_row(1, 5, "new"), _row(1, 4, "old"))
    older_first = (_row(2, 4, "old"), _row(2, 5, "new"))
    final = _built(tmp_path, snapshot, *newer_first, *older_first)
    pages = [read_page(final, 1), read_page(final, 2)]
    assert [(page.revision_id, page.html) for page in pages if page] == [(5, "new"), (5, "new")]
    assert pages_info(final) == PagesInfo(snapshot, 3, 2)


@pytest.mark.unit
def test_add_many_a_replayed_batch_writes_and_counts_nothing(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    writer = _writer(tmp_path, snapshot)
    assert writer.add_many([_row(1, html="first"), _row(2)]) == 2
    assert writer.add_many([_row(1, html="changed, same revision"), _row(2)]) == 0
    assert writer.count() == 2
    final = pages_path(tmp_path, snapshot)
    writer.finalize(final)
    page = read_page(final, 1)
    assert page is not None
    assert page.html == "first"


@pytest.mark.unit
def test_add_many_rows_that_fail_part_way_leave_nothing_of_the_batch(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    writer = _writer(tmp_path, snapshot, _row(1))

    def rows() -> Iterator[PageRow]:
        yield _row(2)
        msg = "cut short"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="cut short"):
        writer.add_many(rows())
    assert writer.count() == 1
    writer.close()


@pytest.mark.unit
def test_open_resumes_with_the_chunks_done_and_the_count(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    building = building_path(pages_path(tmp_path, snapshot))
    writer = PageStoreWriter.create(building, snapshot, cleaner_version=3)
    writer.add_many([_row()])
    writer.mark_chunk_done(snapshot.chunk_ids[0])
    writer.close()
    resumed = PageStoreWriter.open(building)
    assert (resumed.snapshot, resumed.cleaner_version) == (snapshot, 3)
    assert resumed.chunks_done() == frozenset({snapshot.chunk_ids[0]})
    assert resumed.count() == 1
    resumed.close()


@pytest.mark.unit
def test_open_after_a_kill_between_the_flag_and_the_rename_withdraws_it_and_finalizes(
    tmp_path: Path, snapshot: SnapshotMeta, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = pages_path(tmp_path, snapshot)
    writer = _writer(tmp_path, snapshot, _row())

    def killed(self: Path, target: Path) -> Path:
        msg = "killed"
        raise RuntimeError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", killed)
        with pytest.raises(RuntimeError, match="killed"):
            writer.finalize(final)
    assert not final.exists()
    resumed = PageStoreWriter.open(building_path(final))
    with pytest.raises(PageStoreError):
        read_page(building_path(final), 7)  # no longer flagged complete
    resumed.finalize(final)
    assert read_page(final, 7) is not None
    assert _names(final.parent) == [final.name]


@pytest.mark.unit
@pytest.mark.parametrize(
    "content", [b"not a database at all " * 100, b""], ids=["junk", "empty"]
)
def test_open_a_file_that_is_not_a_pages_file_raises(
    tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / "x.pages.building"
    path.write_bytes(content)
    with pytest.raises(PageStoreError):
        PageStoreWriter.open(path)


@pytest.mark.unit
def test_open_another_schema_or_a_missing_file_raises(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    writer = _writer(tmp_path, snapshot)
    writer.close()
    building = building_path(pages_path(tmp_path, snapshot))
    _sql(building, "UPDATE meta SET value = '2' WHERE key = 'schema'")
    with pytest.raises(PageStoreError):
        PageStoreWriter.open(building)
    with pytest.raises(PageStoreError):
        PageStoreWriter.open(tmp_path / "absent.pages.building")


@pytest.mark.unit
def test_writer_and_discard_refuse_a_serving_name(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    final = _built(tmp_path, snapshot, _row())
    before = final.read_bytes()
    with pytest.raises(PageStoreError):
        PageStoreWriter.open(final)
    with pytest.raises(PageStoreError):
        PageStoreWriter.create(final, snapshot, cleaner_version=3)
    with pytest.raises(PageStoreError):
        discard_building(final)
    assert final.read_bytes() == before


@pytest.mark.unit
def test_create_where_a_file_already_is_raises(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    _writer(tmp_path, snapshot).close()
    with pytest.raises(FileExistsError):
        PageStoreWriter.create(
            building_path(pages_path(tmp_path, snapshot)), snapshot, cleaner_version=3
        )


@pytest.mark.unit
def test_create_does_not_apply_the_wal_a_deleted_file_left(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    building = building_path(pages_path(tmp_path, snapshot))
    wal = building.with_name(building.name + "-wal")
    writer = _writer(tmp_path, snapshot, _row())
    left_behind = wal.read_bytes()  # committed rows not yet checkpointed
    writer.close()
    building.unlink()
    wal.write_bytes(left_behind)
    fresh = PageStoreWriter.create(building, snapshot, cleaner_version=3)
    assert (fresh.count(), fresh.chunks_done()) == (0, frozenset())
    fresh.close()


@pytest.mark.unit
def test_discard_building_removes_the_file_and_its_sidecars(tmp_path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        (tmp_path / f"x.pages.building{suffix}").write_bytes(b"x")
    discard_building(tmp_path / "x.pages.building")
    assert _names(tmp_path) == []


@pytest.mark.unit
def test_finalize_leaves_no_wal_or_shm_beside_either_name(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    final = _built(tmp_path, snapshot, _row())
    assert _names(final.parent) == [final.name]


@pytest.mark.unit
def test_finalize_with_a_chunk_missing_is_refused(tmp_path: Path, snapshot: SnapshotMeta) -> None:
    final = pages_path(tmp_path, snapshot)
    writer = PageStoreWriter.create(building_path(final), snapshot, cleaner_version=3)
    writer.mark_chunk_done(snapshot.chunk_ids[0])
    with pytest.raises(PageStoreError, match="1 chunks are not in the pages file"):
        writer.finalize(final)
    assert not final.exists()
    writer.close()


@pytest.mark.unit
def test_finalize_while_something_else_holds_the_file_does_not_rename(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    final = pages_path(tmp_path, snapshot)
    writer = _writer(tmp_path, snapshot, _row())
    other = sqlite3.connect(building_path(final))
    other.execute("SELECT COUNT(*) FROM meta").fetchone()
    with pytest.raises((PageStoreError, sqlite3.OperationalError)):
        writer.finalize(final)
    other.close()
    writer.close()
    assert not final.exists()
    resumed = PageStoreWriter.open(building_path(final))
    assert resumed.count() == 1
    resumed.close()


@pytest.mark.unit
@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a read-only directory")
def test_read_page_opens_from_a_read_only_directory(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    final = _built(tmp_path, snapshot, _row())
    final.parent.chmod(0o555)
    try:
        assert read_page(final, 7) is not None
        assert _names(final.parent) == [final.name]
    finally:
        final.parent.chmod(0o755)


@pytest.mark.unit
def test_read_page_after_a_new_finalize_reads_the_new_file(
    tmp_path: Path, snapshot: SnapshotMeta
) -> None:
    final = _built(tmp_path, snapshot, _row(html="old"))
    old = read_page(final, 7)
    _built(tmp_path, snapshot, _row(revision_id=1, html="new"))  # a rebuild, not an upsert
    new = read_page(final, 7)
    assert old is not None
    assert new is not None
    assert (old.html, new.html) == ("old", "new")
