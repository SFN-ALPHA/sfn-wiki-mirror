"""Qualifies the semantic progress file: its writer and its reader.

What is written reads back, a damaged file reads as no record, and neither writing nor removing it
can raise into a run.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

import pytest

from wiki_mirror.progress import (
    ACTIVITIES,
    PROGRESS_FILE_NAME,
    ProgressPublisher,
    SemanticProgress,
    progress_file,
    read_progress,
)

pytestmark = pytest.mark.unit

_COLLECTION = "wikipedia_semantic_20261001"
_NOW = 1_800_000_000.5


def _publisher(data_dir: Path, activity: str = "embed") -> ProgressPublisher:
    """A publisher whose wall clock always says `_NOW`."""
    return ProgressPublisher(data_dir, _COLLECTION, activity, "articles", wall_clock=lambda: _NOW)


def _record() -> dict[str, object]:
    """A good record as the file holds it."""
    return {
        "collection": _COLLECTION,
        "activity": "repair",
        "done": 3,
        "total": 8,
        "unit": "pages",
        "eta_seconds": 12.5,
        "updated_at": _NOW,
    }


def _write(data_dir: Path, content: str) -> None:
    """Put `content` where the record lives."""
    path = progress_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The records the module logged at WARNING or above."""
    return [
        record
        for record in caplog.records
        if record.name == "wiki_mirror.progress" and record.levelno >= logging.WARNING
    ]


def test_progress_file_is_in_the_state_directory(tmp_path: Path) -> None:
    assert progress_file(tmp_path) == tmp_path / "state" / PROGRESS_FILE_NAME


@pytest.mark.parametrize("activity", ACTIVITIES)
def test_publish_record_reads_back_equal_with_the_time_of_the_injected_clock(
    tmp_path: Path, activity: str
) -> None:
    _publisher(tmp_path, activity).publish(3, 8, 12.5)
    assert read_progress(tmp_path) == SemanticProgress(
        collection=_COLLECTION,
        activity=activity,
        done=3,
        total=8,
        unit="articles",
        eta_seconds=12.5,
        updated_at=_NOW,
    )


def test_publish_over_a_record_replaces_it_and_leaves_only_that_file(tmp_path: Path) -> None:
    publisher = _publisher(tmp_path)
    publisher.publish(3, 8, 12.5)
    publisher.publish(5, 8, 4.0)
    record = read_progress(tmp_path)
    assert record is not None
    assert (record.done, record.eta_seconds) == (5, 4.0)
    assert [entry.name for entry in (tmp_path / "state").iterdir()] == [PROGRESS_FILE_NAME]


@pytest.mark.parametrize("eta", [None, -1.0, float("nan"), float("inf"), float("-inf")])
def test_publish_unusable_eta_is_stored_as_null_and_read_as_none(
    tmp_path: Path, eta: float | None
) -> None:
    _publisher(tmp_path).publish(3, 8, eta)
    assert json.loads(progress_file(tmp_path).read_text(encoding="utf-8"))["eta_seconds"] is None
    record = read_progress(tmp_path)
    assert record is not None
    assert record.eta_seconds is None


def test_read_progress_hand_written_good_record_reads(tmp_path: Path) -> None:
    _write(tmp_path, json.dumps(_record()))
    assert read_progress(tmp_path) == SemanticProgress(
        _COLLECTION, "repair", 3, 8, "pages", 12.5, _NOW
    )


@pytest.mark.parametrize("eta", [None, -0.5, float("nan"), float("inf")])
def test_read_progress_unusable_eta_in_the_file_reads_as_none(
    tmp_path: Path, eta: float | None
) -> None:
    _write(tmp_path, json.dumps({**_record(), "eta_seconds": eta}))
    record = read_progress(tmp_path)
    assert record is not None
    assert record.eta_seconds is None


def test_read_progress_without_a_file_is_none(tmp_path: Path) -> None:
    assert read_progress(tmp_path) is None


def test_read_progress_unreadable_file_is_none(tmp_path: Path) -> None:
    progress_file(tmp_path).mkdir(parents=True)  # reading a directory is an OSError
    assert read_progress(tmp_path) is None


@pytest.mark.parametrize(
    "content",
    ["", "{", "not json", "[]", "null", "3", '"text"', "[" * 100_000],
    ids=["empty", "torn", "words", "list", "null", "number", "string", "nested"],
)
def test_read_progress_invalid_json_is_none(tmp_path: Path, content: str) -> None:
    _write(tmp_path, content)
    assert read_progress(tmp_path) is None


@pytest.mark.parametrize("name", list(_record()))
def test_read_progress_missing_field_is_none(tmp_path: Path, name: str) -> None:
    record = _record()
    del record[name]
    _write(tmp_path, json.dumps(record))
    assert read_progress(tmp_path) is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("collection", 1),
        ("collection", None),
        ("activity", 1),
        ("activity", ["embed"]),
        ("activity", "rebuild"),
        ("unit", None),
        ("done", "3"),
        ("done", 3.0),
        ("done", True),
        ("done", -1),
        ("total", None),
        ("total", -8),
        ("eta_seconds", "soon"),
        ("eta_seconds", False),
        ("updated_at", "now"),
        ("updated_at", None),
        ("updated_at", float("nan")),
        ("updated_at", float("inf")),
        ("done", float("nan")),
        ("total", float("inf")),
        ("updated_at", 10**400),
    ],
)
def test_read_progress_wrong_or_out_of_range_field_is_none(
    tmp_path: Path, name: str, value: object
) -> None:
    _write(tmp_path, json.dumps({**_record(), name: value}))
    assert read_progress(tmp_path) is None


def test_read_progress_damaged_file_logs_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write(tmp_path, "{")
    with caplog.at_level(logging.DEBUG):
        read_progress(tmp_path)
    assert caplog.records == []


def test_publisher_unwritable_directory_raises_nothing_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "state").write_text("a file where the directory should be", encoding="utf-8")
    publisher = _publisher(tmp_path)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.progress"):
        publisher.publish(1, 8, None)
        publisher.publish(2, 8, 3.0)
        publisher.clear()
        publisher.clear()
    (warning,) = _warnings(caplog)
    assert warning.exc_info is not None


def test_clear_that_cannot_remove_the_file_raises_nothing_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    progress_file(tmp_path).mkdir(parents=True)  # unlinking a directory is an OSError
    publisher = _publisher(tmp_path)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.progress"):
        publisher.clear()
        publisher.clear()
    assert len(_warnings(caplog)) == 1


def test_publish_clock_that_raises_raises_nothing_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> float:
        raise RuntimeError("no clock")

    publisher = ProgressPublisher(tmp_path, _COLLECTION, "embed", "articles", wall_clock=broken)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.progress"):
        publisher.publish(1, 8, None)
        publisher.publish(2, 8, None)
    assert len(_warnings(caplog)) == 1


def test_publish_eta_too_big_for_a_float_raises_nothing(tmp_path: Path) -> None:
    _publisher(tmp_path).publish(1, 2, 10**400)


def test_publish_under_the_units_umask_is_readable_by_the_group_and_nobody_else(
    tmp_path: Path,
) -> None:
    previous = os.umask(0o027)  # UMask= of the build and embed units
    try:
        _publisher(tmp_path).publish(1, 8, None)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(progress_file(tmp_path).stat().st_mode) == 0o640


def test_publish_whose_rename_fails_leaves_the_old_record_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path)
    publisher.publish(3, 8, 12.5)
    before = read_progress(tmp_path)
    assert before is not None

    def refuse(self: Path, target: Path) -> Path:
        raise OSError("no rename")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", refuse)
        publisher.publish(5, 8, 4.0)
    assert read_progress(tmp_path) == before


def test_publish_interrupt_is_not_swallowed(tmp_path: Path) -> None:
    def interrupted() -> float:
        raise KeyboardInterrupt

    publisher = ProgressPublisher(
        tmp_path, _COLLECTION, "embed", "articles", wall_clock=interrupted
    )
    with pytest.raises(KeyboardInterrupt):
        publisher.publish(1, 8, None)


def test_clear_without_a_file_does_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.progress"):
        _publisher(tmp_path).clear()
    assert not (tmp_path / "state").exists()
    assert _warnings(caplog) == []


def test_clear_removes_a_published_file(tmp_path: Path) -> None:
    publisher = _publisher(tmp_path)
    publisher.publish(8, 8, 0.0)
    publisher.clear()
    assert not progress_file(tmp_path).exists()
    assert read_progress(tmp_path) is None


@pytest.mark.parametrize("published", [True, False], ids=["with-a-record", "alone"])
def test_clear_removes_the_temp_file_a_killed_write_left(tmp_path: Path, published: bool) -> None:
    publisher = _publisher(tmp_path)
    if published:
        publisher.publish(8, 8, 0.0)
    scratch = progress_file(tmp_path).with_name(f"{PROGRESS_FILE_NAME}.tmp")
    scratch.parent.mkdir(exist_ok=True)
    scratch.write_text("{", encoding="utf-8")
    publisher.clear()
    assert list((tmp_path / "state").iterdir()) == []


def test_clear_that_cannot_remove_the_temp_file_raises_nothing_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    progress_file(tmp_path).with_name(f"{PROGRESS_FILE_NAME}.tmp").mkdir(parents=True)
    publisher = _publisher(tmp_path)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.progress"):
        publisher.clear()
        publisher.clear()
    assert len(_warnings(caplog)) == 1
