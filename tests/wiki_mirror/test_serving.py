"""Qualifies the snapshot holder: it follows the Qdrant alias to a new store without a restart.

Runs real finalized article stores under `tmp_path` against Qdrant's in-memory mode, with an
injected clock, so "the alias moved, and after the interval the new snapshot serves and the old
store is closed" is checked end to end without a server or a sleep. Failure paths named here:
nothing built yet, an alias whose store is missing or incomplete, an aliased collection whose
index state is missing, unreadable or unfinished, Qdrant not answering, an alias that
disappears, a store file whose name lies, a request still reading a snapshot while it is
swapped out (its store must stay open until the request ends), and a swap racing worker threads.

The semantic index is paired with the served store in the same looks: real `run_embed` output
(collection, alias, state file) over the same snapshot, and a fake embedding server. Named here:
no semantic alias, an unreadable or incomplete state, an index of another snapshot (the month
after a build, until the catch-up), a catch-up still pending (unpaired even when the applied
snapshot equals the served one, as after a keyword rollback), a collection Qdrant does not
report `red`, or one with more than `_UNINDEXED_POINTS_LIMIT` points in unindexed (`plain`)
segments by Qdrant's telemetry (a real reply from the box, `tests/fixtures/qdrant/
telemetry_semantic_green.json`, with variants derived from it by changing named segments;
judged by its segments, not by `yellow` or `grey`: `yellow` with
every large segment indexed is paired, as when the optimizer is vacuuming; `green` is paired
without asking for segments; the count in the reason; paired again on a later look once the
indexing is done; a telemetry that fails, or that does not describe the collection, keeps the
earlier verdict), one cut by another chunker, no
`embedding_url`, a key that is not ASCII, Qdrant not answering (logged once per kind of fault, by
the exception's type name alone), and that pairing never calls the embedding server. That the key
and the question reach no log line is qualified on the API route, in `test_api.py`, where the
logging failure paths run.

The served pair is (collection, applied snapshot) (docs/DESIGN.md section 12.3): a recheck that
finds the same alias target but a different `applied_snapshot` in the index state must swap the
new store in, which is how W3's in-place monthly update will reach the API.

See docs/DESIGN.md sections 5, 6 and 12 (docs/DECISIONS.md D2).
"""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from qdrant_client import QdrantClient, models

from tests.fixtures.clock import FrozenClock
from tests.fixtures.qdrant_fakes import SEMANTIC, recorded_bytes, semantic_info
from tests.fixtures.wiki_mirror_fakes import (
    EMBEDDING_URL,
    TOPIC_DIMS,
    FakeEmbeddingServer,
    add_semantic_index,
    build_snapshot,
    index_without_store,
    make_article,
    make_config,
    make_snapshot,
    memory_client,
    write_store,
)
from wiki_mirror import index, serving
from wiki_mirror.config import MirrorConfig
from wiki_mirror.embed import semantic_state_file
from wiki_mirror.index import ALIAS, aliased_collection
from wiki_mirror.records import Article, SnapshotMeta
from wiki_mirror.search import SemanticUnavailableError
from wiki_mirror.serving import (
    ALIAS_RECHECK_SECONDS,
    ServedSnapshot,
    open_store_for_snapshot,
)
from wiki_mirror.store import StoreError

pytestmark = pytest.mark.contract

_OCTOBER = make_snapshot("2026-10-01")
_NOVEMBER = make_snapshot("2026-11-01")


def _articles(label: str) -> list[Article]:
    """Two articles whose text names the snapshot they belong to."""
    return [
        make_article(1, "Mercury", {"": f"Mercury is a planet, in the {label} snapshot."}),
        make_article(2, "Venus", {"": f"Venus is a planet, in the {label} snapshot."}),
    ]


#: Every holder the running test made; `_close_holders` closes them so no store connection
#: outlives its test (an unclosed SQLite connection is a ResourceWarning, which the suite
#: turns into an error).
_OPEN_HOLDERS: list[ServedSnapshot] = []


@pytest.fixture(autouse=True)
def _close_holders() -> Iterator[None]:
    """Close the holders a test made, whether it passed or not."""
    yield
    while _OPEN_HOLDERS:
        _OPEN_HOLDERS.pop().close()


def _holder(
    tmp_path: Path, clock: FrozenClock
) -> tuple[ServedSnapshot, QdrantClient, MirrorConfig]:
    """A holder over an empty Qdrant and an empty data directory."""
    config = make_config(tmp_path)
    client = memory_client()
    served = ServedSnapshot(config, client, clock=clock.monotonic)
    _OPEN_HOLDERS.append(served)
    return served, client, config


def _date_served(served: ServedSnapshot) -> str | None:
    """The snapshot date being served right now, or None; takes (and ends) a lease."""
    with served.lease() as current:
        return None if current is None else current.store.snapshot.date


def _point_alias_at(client: QdrantClient, collection: str) -> None:
    """Move the alias in one atomic call, as the end of a build does."""
    client.update_collection_aliases(
        change_aliases_operations=[
            models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=ALIAS)),
            models.CreateAliasOperation(
                create_alias=models.CreateAlias(collection_name=collection, alias_name=ALIAS)
            ),
        ]
    )


def _is_closed(store: object) -> bool:
    """Whether the store's connection has been closed (using it raises)."""
    try:
        store.count()  # type: ignore[attr-defined]
    except sqlite3.ProgrammingError:
        return True
    return False


# -- starting up ------------------------------------------------------------------------------


def test_lease_with_no_alias_yields_nothing_and_is_not_a_problem(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, _, _ = _holder(tmp_path, frozen_clock)
    assert _date_served(served) is None
    assert (served.alias, served.problem) == (None, None)


def test_lease_opens_the_store_the_alias_points_at(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as current:
        assert current is not None
        reply = current.search.search("mercury planet", 5)
    assert reply.snapshot == "2026-10-01"
    assert (served.alias, served.problem) == ("wikipedia_lexical_20261001", None)


def test_first_build_is_served_after_the_interval_by_the_same_holder(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    assert _date_served(served) is None
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS - 1)
    assert _date_served(served) is None
    frozen_clock.advance(2)
    assert _date_served(served) == "2026-10-01"


def test_refresh_opens_the_store_now_whatever_the_interval(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    assert _date_served(served) is None
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    served.refresh()
    assert _date_served(served) == "2026-10-01"


# -- following the alias ----------------------------------------------------------------------


def test_alias_moving_to_a_new_snapshot_is_served_after_the_interval_and_the_old_store_closed(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as current:
        assert current is not None
        october_store = current.store
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    with served.lease() as current:
        assert current is not None
        reply = current.search.search("mercury planet", 5)
    assert reply.snapshot == "2026-11-01"
    assert "november" in reply.results[0].snippet
    assert _is_closed(october_store)


def test_requests_inside_the_interval_do_not_ask_qdrant_again(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    asked: list[int] = []

    def spy(qdrant: QdrantClient) -> str | None:
        asked.append(1)
        return aliased_collection(qdrant)

    monkeypatch.setattr(serving, "aliased_collection", spy)
    for _ in range(5):
        _date_served(served)
        frozen_clock.advance(ALIAS_RECHECK_SECONDS / 10)
    assert len(asked) == 1


def test_fresh_lease_looks_at_the_alias_whatever_the_interval(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    with served.lease(fresh=True) as current:
        assert current is not None
        assert current.store.snapshot.date == "2026-11-01"


def test_lease_taken_before_a_swap_keeps_its_store_open_until_it_ends(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as in_flight:
        assert in_flight is not None
        build_snapshot(config, client, _articles("november"), _NOVEMBER)
        frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
        assert _date_served(served) == "2026-11-01"
        assert in_flight.store.count() == 2  # the request that began on October finishes on it
        assert not _is_closed(in_flight.store)
    assert _is_closed(in_flight.store)


def test_alias_flipping_back_is_followed_too(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    assert _date_served(served) == "2026-11-01"
    _point_alias_at(client, "wikipedia_lexical_20261001")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"


def test_store_is_matched_by_the_snapshot_it_records_not_by_its_file_name(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    path = write_store(config, _articles("november"), _NOVEMBER)
    path.rename(path.with_name("enwiki_namespace_0_renamed.db"))
    index_without_store(config, client, _articles("november"), _NOVEMBER)
    assert _date_served(served) == "2026-11-01"


# -- when the new snapshot cannot be served ---------------------------------------------------


def _index_without_a_complete_store(
    config: MirrorConfig, client: QdrantClient, snapshot: SnapshotMeta, *, store: bool
) -> None:
    """Index a snapshot into Qdrant while its article store is missing or unfinished."""
    if store:
        write_store(config, _articles("unfinished"), snapshot, finalize=False)
    index_without_store(config, client, _articles("unfinished"), snapshot)


def test_new_store_incomplete_keeps_the_old_snapshot_and_reports_the_problem(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    _index_without_a_complete_store(config, client, _NOVEMBER, store=True)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        for _ in range(3):
            frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
            assert _date_served(served) == "2026-10-01"
    assert served.problem is not None
    assert "wikipedia_lexical_20261101" in served.problem
    warnings = [r for r in caplog.records if r.name == "wiki_mirror.serving"]
    assert len(warnings) == 1


def test_new_store_missing_keeps_the_old_snapshot_and_reports_the_problem(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    _index_without_a_complete_store(config, client, _NOVEMBER, store=False)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is not None


def test_problem_clears_when_the_new_store_appears(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _date_served(served)
    _index_without_a_complete_store(config, client, _NOVEMBER, store=False)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    _date_served(served)
    assert served.problem is not None
    write_store(config, _articles("november"), _NOVEMBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-11-01"
    assert served.problem is None


def test_alias_whose_store_is_missing_at_start_serves_nothing_and_says_why(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    _index_without_a_complete_store(config, client, _OCTOBER, store=False)
    assert _date_served(served) is None
    assert served.problem is not None
    assert served.alias == "wikipedia_lexical_20261001"


def test_qdrant_not_answering_keeps_the_snapshot_and_recovers_when_it_answers(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"

    def down(_: QdrantClient) -> str:
        raise ConnectionError

    with monkeypatch.context() as broken:
        broken.setattr(serving, "aliased_collection", down)
        frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
        assert _date_served(served) == "2026-10-01"
        assert served.problem is not None
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is None


def test_alias_disappearing_keeps_the_snapshot_and_reports_the_problem(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    client.update_collection_aliases(
        change_aliases_operations=[
            models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=ALIAS))
        ]
    )
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is not None


# -- closing ----------------------------------------------------------------------------------


def test_close_closes_the_open_store_and_later_leases_yield_nothing(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as current:
        assert current is not None
        store = current.store
    served.close()
    assert _is_closed(store)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) is None


def test_close_with_a_request_in_flight_closes_the_store_when_it_ends(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as current:
        assert current is not None
        served.close()
        assert not _is_closed(current.store)
    assert _is_closed(current.store)


# -- the store lookup -------------------------------------------------------------------------


def test_open_store_for_snapshot_no_store_names_how_many_files_were_passed_over(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    write_store(config, _articles("october"), _OCTOBER, finalize=False)
    with pytest.raises(StoreError, match=r"snapshot 20261101.*1 files, 1 unusable"):
        open_store_for_snapshot(config, "20261101")


def test_open_store_for_snapshot_skips_an_unfinished_store_to_find_the_right_one(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    write_store(config, _articles("october"), _OCTOBER)
    write_store(config, _articles("november"), _NOVEMBER, finalize=False)
    store = open_store_for_snapshot(config, "20261001")
    try:
        assert store.snapshot.date == "2026-10-01"
    finally:
        store.close()


# -- the window between the alias moving and the next look ------------------------------------


def test_snapshot_still_served_after_the_alias_moves_answers_wholly_from_its_own_index(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    # November's index holds nothing the October store has: a search that followed the alias
    # instead of the store would find only pages the open store lacks, and answer with nothing.
    mars = [make_article(3, "Mars", {"": "Mars is a planet, in the november snapshot."})]
    build_snapshot(config, client, mars, _NOVEMBER)
    assert aliased_collection(client) == "wikipedia_lexical_20261101"
    with served.lease() as current:  # inside the interval: still the October snapshot
        assert current is not None
        reply = current.search.search("mercury planet", 5)
    assert reply.snapshot == "2026-10-01"
    assert [result.title for result in reply.results] == ["Mercury", "Venus"]
    assert "october" in reply.results[0].snippet


# -- an index cut by another chunker ---------------------------------------------------------


def _record_chunker(config: MirrorConfig, tag: str, value: str | None) -> None:
    """Rewrite the chunker fingerprint in an index state, named by born tag (None removes it)."""
    path = _state_file(config, tag)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if value is None:
        del raw["chunker"]
    else:
        raw["chunker"] = value
    path.write_text(json.dumps(raw), encoding="utf-8")


def test_index_cut_by_the_running_chunker_is_not_a_problem(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is None


def test_index_cut_by_another_chunker_is_served_but_reported_and_logged(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _record_chunker(config, "20261001", "v0:1/1")
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        assert _date_served(served) == "2026-10-01"  # degraded, not down
    assert served.problem is not None
    assert "chunker" in served.problem
    assert "v0:1/1" in caplog.text
    assert "rebuild the index" in caplog.text


def test_chunker_problem_outlasts_looks_at_the_alias_that_change_nothing(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _record_chunker(config, "20261001", "v0:1/1")
    assert _date_served(served) == "2026-10-01"
    for _ in range(3):
        frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
        assert _date_served(served) == "2026-10-01"
        assert served.problem is not None


def test_chunker_problem_is_logged_once_not_on_every_look(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _record_chunker(config, "20261001", "v0:1/1")
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        for _ in range(3):
            assert _date_served(served) == "2026-10-01"
            frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert caplog.text.count("snippets and passage numbers may not line up") == 1


def test_chunker_problem_clears_when_a_correctly_cut_snapshot_is_swapped_in(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _record_chunker(config, "20261001", "v0:1/1")
    assert _date_served(served) == "2026-10-01"
    assert served.problem is not None
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-11-01"
    assert served.problem is None


def test_running_code_that_changed_its_chunker_since_the_build_is_reported(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    monkeypatch.setattr(index, "CHUNKER_VERSION", index.CHUNKER_VERSION + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is not None


def test_index_with_no_chunker_record_has_no_verdict_and_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _record_chunker(config, "20261001", None)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.serving"):
        assert _date_served(served) == "2026-10-01"
    assert served.problem is None
    assert "no chunker fingerprint is recorded" in caplog.text


# -- the pair is (collection, applied snapshot) ---------------------------------------------------


def _state_file(config: MirrorConfig, born: str) -> Path:
    """The index state of the collection born on tag `born` (the on-disk name)."""
    return config.data_dir / "state" / f"index_lexical_{born}.json"


def _apply_snapshot(config: MirrorConfig, born: str, applied: str) -> None:
    """Move `applied_snapshot` in a collection's index state, as W3's in-place update will."""
    path = _state_file(config, born)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["applied_snapshot"] = applied
    path.write_text(json.dumps(raw), encoding="utf-8")


def test_applied_snapshot_moving_under_an_unchanged_alias_swaps_in_the_new_store(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as current:
        assert current is not None
        october_store = current.store
    write_store(config, _articles("november"), _NOVEMBER)
    _apply_snapshot(config, "20261001", "20261101")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    with served.lease() as current:
        assert current is not None
        pair = (current.collection, current.applied_snapshot, current.store.snapshot.date)
    assert pair == ("wikipedia_lexical_20261001", "20261101", "2026-11-01")
    assert aliased_collection(client) == "wikipedia_lexical_20261001"  # the alias never moved
    assert _is_closed(october_store)


def test_unchanged_alias_and_applied_snapshot_keep_the_open_store(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    with served.lease() as current:
        assert current is not None
        first = current.store
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    with served.lease() as current:
        assert current is not None
        assert current.store is first


def test_applied_snapshot_moving_to_a_store_that_is_not_there_keeps_the_old_one_and_says_so(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    _apply_snapshot(config, "20261001", "20261101")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is not None
    assert "snapshot 20261101" in served.problem


def test_applied_snapshot_moving_back_is_followed_too(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    write_store(config, _articles("november"), _NOVEMBER)
    _apply_snapshot(config, "20261001", "20261101")
    assert _date_served(served) == "2026-11-01"
    _apply_snapshot(config, "20261001", "20261001")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"


# -- an aliased collection without a usable index state -------------------------------------------


def _remove_state(config: MirrorConfig, born: str) -> None:
    """Delete a collection's index state file."""
    _state_file(config, born).unlink()


def test_alias_whose_index_state_is_missing_at_start_serves_nothing_and_says_what_to_do(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _remove_state(config, "20261001")
    assert _date_served(served) is None
    assert served.alias == "wikipedia_lexical_20261001"
    assert served.problem is not None
    assert "wikipedia_lexical_20261001 has no usable index state" in served.problem
    assert "wiki-mirror build-now" in served.problem


def test_index_state_that_goes_missing_keeps_the_old_snapshot_and_reports_the_problem(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    assert _date_served(served) == "2026-10-01"
    _remove_state(config, "20261001")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is not None
    assert "index state" in served.problem


@pytest.mark.parametrize(
    "contents",
    ["{not json", "[]", '{"applied_snapshot": ""}', '{"applied_snapshot": "2026-10-01"}'],
    ids=["garbage", "not-an-object", "unfinished", "not-a-tag"],
)
def test_index_state_that_is_unreadable_or_unfinished_is_a_problem_not_a_guess(
    tmp_path: Path, frozen_clock: FrozenClock, contents: str
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _state_file(config, "20261001").write_text(contents, encoding="utf-8")
    # The October store is right there, and the newest: still not served on a guess.
    assert _date_served(served) is None
    assert served.problem is not None


def test_index_state_problem_is_logged_once_not_on_every_look(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    _remove_state(config, "20261001")
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        for _ in range(3):
            _date_served(served)
            frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert caplog.text.count("has no usable index state") == 1


def test_index_state_problem_clears_when_the_state_is_restored(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    saved = _state_file(config, "20261001").read_bytes()
    _remove_state(config, "20261001")
    assert _date_served(served) is None
    _state_file(config, "20261001").write_bytes(saved)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _date_served(served) == "2026-10-01"
    assert served.problem is None


def test_alias_pointing_at_a_collection_this_service_did_not_build_is_a_problem(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    client.create_collection(
        "scratch",
        vectors_config={},
        sparse_vectors_config={"lexical": models.SparseVectorParams()},
    )
    _point_alias_at(client, "scratch")
    assert _date_served(served) is None
    assert served.problem is not None
    assert "scratch has no usable index state" in served.problem


# -- the semantic index -----------------------------------------------------------------------

_KEY = "sk-sentinel-0123456789abcdef"


def _semantic_holder(
    tmp_path: Path,
    clock: FrozenClock,
    environ: Mapping[str, str] | None = None,
    **settings: object,
) -> tuple[ServedSnapshot, QdrantClient, MirrorConfig, FakeEmbeddingServer]:
    """A holder that embeds questions through a fake server; `settings` override the config.

    `environ` is the holder's process environment; the default holds the sentinel key `_KEY`.

    The semantic index is built by `_semantic_built` with the default settings; a holder with
    other settings (no `embedding_url`, another `embedding_model`) reads the same data directory.
    """
    config = make_config(
        tmp_path, **{"embedding_url": EMBEDDING_URL, "embedding_dimensions": TOPIC_DIMS, **settings}
    )
    client = memory_client()
    server = FakeEmbeddingServer()
    served = ServedSnapshot(
        config,
        client,
        clock=clock.monotonic,
        environ={"EMBEDDING_API_KEY": _KEY} if environ is None else environ,
        embed_transport=server.transport,
    )
    _OPEN_HOLDERS.append(served)
    return served, client, config, server


def _semantic_built(
    config: MirrorConfig, client: QdrantClient, label: str, snapshot: SnapshotMeta = _OCTOBER
) -> None:
    """A lexical and a semantic index of one snapshot's articles, as a build and an embed leave."""
    build_snapshot(config, client, _articles(label), snapshot)
    add_semantic_index(config, client, _articles(label), snapshot)


def _modes_and_reason(served: ServedSnapshot) -> tuple[tuple[str, ...], str | None]:
    """What a search served right now can use, and why not semantic; takes (and ends) a lease."""
    with served.lease() as current:
        assert current is not None
        return current.search.modes, current.search.semantic_reason


def _rewrite_semantic_state(config: MirrorConfig, **changes: object) -> None:
    """Change fields of the semantic index's state file, as a run that differed would leave it."""
    path = semantic_state_file(config.data_dir, "20261001")
    state = json.loads(path.read_text(encoding="utf-8"))
    state.update(changes)
    path.write_text(json.dumps(state), encoding="utf-8")


_ALL_MODES = ("lexical", "semantic", "hybrid")


def test_semantic_index_of_the_served_snapshot_is_paired_and_all_modes_are_usable(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served) == (_ALL_MODES, None)


def test_semantic_search_through_the_holder_embeds_with_the_index_model_and_the_api_key(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    # The settings name another model than the index was built with: a question must be embedded
    # by the index's own, or the similarity is meaningless.
    served, client, config, server = _semantic_holder(
        tmp_path, frozen_clock, embedding_model="a-newer-model"
    )
    _semantic_built(make_config(tmp_path, embedding_dimensions=TOPIC_DIMS), client, "october")
    with served.lease() as current:
        assert current is not None
        reply = current.search.search("mercury planet", 5, "semantic")
    (request,) = server.requests
    assert reply.mode == "semantic"
    assert json.loads(request.content)["model"] == "bge-m3"
    assert request.headers["authorization"] == f"Bearer {_KEY}"
    assert config.embedding_model == "a-newer-model"


def test_no_semantic_alias_leaves_lexical_only_with_a_plain_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "no semantic index yet" in reason


def test_unreadable_semantic_state_leaves_lexical_only(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    semantic_state_file(config.data_dir, "20261001").write_text("{not json", encoding="utf-8")
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "no readable state" in reason


def test_incomplete_semantic_index_leaves_lexical_only(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    _rewrite_semantic_state(config, complete=False)
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "still being built" in reason


def test_semantic_index_of_another_snapshot_leaves_lexical_only_and_names_both(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES
    build_snapshot(config, client, _articles("november"), _NOVEMBER)  # the monthly build
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason == (
        "the semantic index is of snapshot 20261001, the articles served are of 20261101; "
        "the semantic catch-up brings it up to date (docs/ROADMAP.md)"
    )


def test_pending_catchup_on_the_served_snapshot_leaves_lexical_only_and_says_so(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    # The keyword index rolled back to A mid-catch-up: applied_snapshot still equals the served
    # snapshot, but points of A already hold T's text, so the collection must not be served.
    served, client, config, server = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES
    _rewrite_semantic_state(config, catchup_target="20261101")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason == (
        "the semantic catch-up to snapshot 20261101 is in progress; "
        "semantic and hybrid search come back when it finishes"
    )
    with served.lease() as current:
        assert current is not None
        with pytest.raises(SemanticUnavailableError, match="catch-up to snapshot 20261101"):
            current.search.search("mercury planet", 5, "semantic")
    assert server.requests == []


def test_pending_catchup_after_the_monthly_build_names_the_catchup_not_the_mismatch(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    _rewrite_semantic_state(config, catchup_target="20261101")
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "catch-up to snapshot 20261101 is in progress" in reason


def test_semantic_search_after_the_monthly_build_is_refused_and_lexical_still_serves(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, server = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    with served.lease() as current:
        assert current is not None
        with pytest.raises(SemanticUnavailableError, match="semantic catch-up"):
            current.search.search("mercury planet", 5, "hybrid")
        assert current.search.search("mercury planet", 5).results[0].title == "Mercury"
    assert server.requests == []


def test_semantic_index_caught_up_to_the_new_snapshot_is_paired_again(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served)[0] == ("lexical",)
    add_semantic_index(config, client, _articles("november"), _NOVEMBER)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served) == (_ALL_MODES, None)


def test_semantic_index_cut_by_another_chunker_leaves_lexical_only(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    _rewrite_semantic_state(config, chunker="v0:1/1")
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "different chunker" in reason


def test_no_embedding_url_leaves_lexical_only_with_a_plain_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock, embedding_url=None)
    _semantic_built(config, client, "october")
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "embedding_url" in reason


def test_pairing_never_calls_the_embedding_server(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config, server = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    for _ in range(3):
        _modes_and_reason(served)
        frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    served.refresh()
    assert server.requests == []


def test_qdrant_failing_to_answer_keeps_the_semantic_verdict_of_the_snapshot_served(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES

    def down() -> None:
        raise ConnectionError("Qdrant is restarting")

    monkeypatch.setattr(client, "get_aliases", down)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served)[0] == _ALL_MODES
    assert served.problem is not None


def test_snapshot_opened_while_qdrant_cannot_be_asked_has_semantic_off_with_the_reason(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES
    build_snapshot(config, client, _articles("november"), _NOVEMBER)

    def down() -> None:
        raise ConnectionError("Qdrant is restarting")

    # The lexical side is told the new alias target by a stand-in, so the swap happens while the
    # semantic alias cannot be read.
    monkeypatch.setattr(serving, "aliased_collection", lambda _: "wikipedia_lexical_20261101")
    monkeypatch.setattr(client, "get_aliases", down)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason == "Qdrant could not be asked where the semantic alias points"


def test_an_unchanged_semantic_verdict_is_logged_once_not_on_every_look(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    with caplog.at_level(logging.INFO, logger="wiki_mirror.serving"):
        for _ in range(4):
            _modes_and_reason(served)
            frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    paired = [r for r in caplog.records if "semantic and hybrid search are" in r.getMessage()]
    assert len(paired) == 1


def test_a_key_that_is_not_ascii_leaves_lexical_only_and_the_reason_names_the_variable(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    bad_key = "kéy-0123456789"
    served, client, config, server = _semantic_holder(
        tmp_path, frozen_clock, {"EMBEDDING_API_KEY": bad_key}
    )
    _semantic_built(config, client, "october")
    with caplog.at_level(logging.INFO, logger="wiki_mirror.serving"):
        modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason is not None
    assert "EMBEDDING_API_KEY" in reason
    assert "not printable ASCII" in reason
    assert bad_key not in reason
    assert bad_key not in caplog.text
    assert server.requests == []


def test_semantic_look_failing_is_logged_once_by_exception_type_and_never_its_text(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES
    real = client.get_aliases

    def failing(error: Exception) -> Callable[[], object]:
        def down() -> object:
            raise error

        return down

    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        monkeypatch.setattr(client, "get_aliases", failing(ConnectionError("down at SECRET-HOST")))
        for _ in range(3):
            frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
            _modes_and_reason(served)
        monkeypatch.setattr(client, "get_aliases", real)
        frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
        _modes_and_reason(served)
        monkeypatch.setattr(client, "get_aliases", failing(TimeoutError("slow at SECRET-HOST")))
        frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
        _modes_and_reason(served)
    judged = [r.getMessage() for r in caplog.records if "could not be judged" in r.getMessage()]
    assert judged == [
        "the semantic index could not be judged (ConnectionError); the earlier verdict stands",
        "the semantic index could not be judged (TimeoutError); the earlier verdict stands",
    ]  # the exception texts (which name a host) are in neither message


def test_semantic_look_failing_with_no_verdict_yet_says_semantic_is_unavailable(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")

    def down() -> object:
        raise ConnectionError("down")

    # The lexical alias is answered by a stand-in, so a snapshot is served while the semantic
    # alias cannot be read.
    monkeypatch.setattr(serving, "aliased_collection", lambda _: "wikipedia_lexical_20261001")
    monkeypatch.setattr(client, "get_aliases", down)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        _modes_and_reason(served)
    assert "could not be judged (ConnectionError); semantic and hybrid search are unavailable" in (
        caplog.text
    )


# -- the semantic collection must have nothing significant left to index -----------------------


class _QdrantView:
    """What the fake Qdrant says about the semantic collection now: a test changes it in place.

    `status` is the collection's status word; `changes` maps a segment's position in the
    recorded telemetry to the `(segment_type, num_points)` it has now, and `extra` lists
    segments added after the recorded ones (`_telemetry_reply`); `telemetry_calls` counts the
    telemetry requests, so a test can show that a `green` collection is not asked about its
    segments.
    """

    def __init__(
        self,
        status: str,
        changes: Mapping[int, tuple[str, int]],
        extra: Sequence[tuple[str, int]],
    ) -> None:
        self.status = status
        self.changes = dict(changes)
        self.extra = list(extra)
        self.telemetry_calls = 0


def _recorded_telemetry() -> dict[str, Any]:
    """The recorded reply, parsed afresh (`tests/fixtures/qdrant/telemetry_semantic_green.json`)."""
    return json.loads(recorded_bytes("telemetry_semantic_green.json"))  # type: ignore[no-any-return]


def _telemetry_reply(
    changes: Mapping[int, tuple[str, int]] | None = None,
    extra: Sequence[tuple[str, int]] = (),
    *,
    with_lexical_plain: int = 0,
) -> dict[str, Any]:
    """The recorded `GET /telemetry?details_level=3` reply, with named segments changed.

    The base is a real reply from the box's Qdrant 1.12.4 (2026-12-04 06:26, trimmed: the
    README of `tests/fixtures/qdrant/` says how), whose semantic collection is `green` with one
    empty `plain` segment and twelve `indexed` ones. A variant is derived from it, not
    recorded: each `changes` entry sets the `segment_type` and `num_points` of the segment at
    that position; each `extra` entry appends a copy of the recorded `plain` segment with that
    type and count; `with_lexical_plain` adds a second collection (a lexical one, which must
    never be counted) holding one `plain` segment of that many points. Nothing else changes.
    """
    reply = _recorded_telemetry()
    collections = reply["result"]["collections"]["collections"]
    segments = collections[0]["shards"][0]["local"]["segments"]
    template = copy.deepcopy(segments[0])
    for position, (kind, points) in (changes or {}).items():
        segments[position]["info"]["segment_type"] = kind
        segments[position]["info"]["num_points"] = points
    for kind, points in extra:
        added = copy.deepcopy(template)
        added["info"]["segment_type"] = kind
        added["info"]["num_points"] = points
        segments.append(added)
    if with_lexical_plain:
        lexical = copy.deepcopy(collections[0])
        lexical["id"] = "wikipedia_lexical_20261001"
        lexical["shards"][0]["local"]["segments"] = [copy.deepcopy(template)]
        lexical["shards"][0]["local"]["segments"][0]["info"]["num_points"] = with_lexical_plain
        collections.append(lexical)
    return reply


def _report_qdrant(
    client: QdrantClient,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    changes: Mapping[int, tuple[str, int]] | None = None,
    extra: Sequence[tuple[str, int]] = (),
) -> _QdrantView:
    """Make Qdrant report the semantic collection's status and segments; return the live view.

    The status reply is the recorded semantic collection (`qdrant_fakes.semantic_info`) with that
    status word, read on every call; the telemetry is `_telemetry_reply` over the view's changes,
    next to a lexical collection with a large unindexed segment of its own, which must never be
    counted. A test changes the view to let the indexing finish. The in-memory client always says
    `green` and has no telemetry, which is why both are faked at all.
    """
    view = _QdrantView(status, changes or {}, extra)
    real = client.get_collection

    def get_collection(name: str, **kwargs: object) -> models.CollectionInfo:
        if name.startswith("wikipedia_semantic_"):
            return semantic_info(status=view.status)
        return real(name, **kwargs)  # type: ignore[arg-type]

    def telemetry(_: QdrantClient) -> dict[str, Any]:
        view.telemetry_calls += 1
        return _telemetry_reply(view.changes, view.extra, with_lexical_plain=9_000_000)

    monkeypatch.setattr(client, "get_collection", get_collection)
    monkeypatch.setattr(serving, "_telemetry", telemetry)
    return view


def _unindexed_reason(points: int) -> str:
    """What `_semantic_for` says about a collection with `points` points not yet indexed."""
    return (
        f"the semantic index is still being indexed ({points:,} passages not yet indexed); "
        "semantic and hybrid search come back when they are"
    )


#: The recorded reply (green, right after a vacuum) has segment 0 `plain` with no points and
#: segments 1 to 12 `indexed`. These derive the states the tests need by changing named segments
#: (`_telemetry_reply`): a small plain tail, and a large plain segment a rewrite would leave.
_SMALL_TAIL = {0: ("plain", 8_000)}
_LARGE_PLAIN = {5: ("plain", 1_203_442)}


def test_the_recorded_green_reply_has_nothing_unindexed() -> None:
    # The base every variant derives from, as the box answered it: one empty plain segment.
    segments = _telemetry_reply()["result"]["collections"]["collections"][0]["shards"][0]["local"][
        "segments"
    ]
    kinds = [segment["info"]["segment_type"] for segment in segments]
    assert kinds == ["plain"] + ["indexed"] * 12
    assert segments[0]["info"]["num_points"] == 0


def test_semantic_index_yellow_with_every_large_segment_indexed_is_paired(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 2026-12-04: yellow for hours while the optimizer vacuumed, every point indexed, search fine.
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    view = _report_qdrant(client, monkeypatch, "yellow", _SMALL_TAIL)
    assert _modes_and_reason(served) == (_ALL_MODES, None)
    assert view.telemetry_calls == 1


def test_semantic_index_with_a_large_plain_segment_is_unpaired_and_the_reason_counts_it(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, server = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    _report_qdrant(client, monkeypatch, "yellow", _LARGE_PLAIN)
    assert _modes_and_reason(served) == (("lexical",), _unindexed_reason(1_203_442))
    assert server.requests == []


def test_semantic_index_counts_only_plain_segments_and_pairs_at_exactly_the_limit(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    limit = serving._UNINDEXED_POINTS_LIMIT
    # The recorded indexed segments hold millions of points and a special one is any size; the
    # plain ones (segment 0 and the added ones) add up to the limit.
    view = _report_qdrant(
        client,
        monkeypatch,
        "yellow",
        {0: ("plain", limit - 10_000), 3: ("special", 700_000)},
        [("plain", 10_000)],
    )
    assert _modes_and_reason(served) == (_ALL_MODES, None)
    view.extra = [*view.extra, ("plain", 1)]
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served) == (("lexical",), _unindexed_reason(limit + 1))


def test_semantic_index_green_in_qdrant_is_paired_without_asking_for_its_segments(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    view = _report_qdrant(client, monkeypatch, "green", _LARGE_PLAIN)
    assert _modes_and_reason(served) == (_ALL_MODES, None)
    assert view.telemetry_calls == 0


def test_semantic_index_grey_with_nothing_left_to_index_is_paired(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `grey` is "optimizations pending, not started" after a restart; it is judged by what is
    # unindexed like `yellow`, and what a search would scan is what counts.
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    _report_qdrant(client, monkeypatch, "grey", _SMALL_TAIL)
    assert _modes_and_reason(served) == (_ALL_MODES, None)


def test_semantic_index_red_in_qdrant_is_unpaired_whatever_its_segments_say(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    view = _report_qdrant(client, monkeypatch, "red", _SMALL_TAIL)
    assert _modes_and_reason(served) == (
        ("lexical",),
        "Qdrant reports the semantic index wikipedia_semantic_20261001 failed (status red); "
        "semantic and hybrid search come back when it recovers",
    )
    assert view.telemetry_calls == 0


def test_semantic_index_unindexed_then_indexed_on_the_same_snapshot_is_paired_on_a_later_look(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    view = _report_qdrant(client, monkeypatch, "yellow", _LARGE_PLAIN)
    assert _modes_and_reason(served)[0] == ("lexical",)
    view.changes = {}  # the segment is indexed; still yellow, as the optimizer vacuums
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served) == (_ALL_MODES, None)


def test_semantic_index_paired_then_a_large_plain_segment_appears_is_unpaired_on_a_later_look(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    view = _report_qdrant(client, monkeypatch, "yellow", _SMALL_TAIL)
    assert _modes_and_reason(served)[0] == _ALL_MODES
    view.changes = {0: ("plain", 8_000), 7: ("plain", 400_000)}
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served) == (("lexical",), _unindexed_reason(408_000))


def test_semantic_index_green_then_yellow_with_a_large_plain_segment_is_unpaired_later(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    view = _report_qdrant(client, monkeypatch, "green")
    assert _modes_and_reason(served)[0] == _ALL_MODES
    view.status = "yellow"
    view.changes = {5: ("plain", 120_000)}
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served) == (("lexical",), _unindexed_reason(120_000))


def test_unchanged_unindexed_count_is_logged_once_not_on_every_look(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    _report_qdrant(client, monkeypatch, "yellow", {0: ("plain", 300_000)})
    with caplog.at_level(logging.INFO, logger="wiki_mirror.serving"):
        for _ in range(4):
            _modes_and_reason(served)
            frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    unpaired = [r for r in caplog.records if "semantic and hybrid search are" in r.getMessage()]
    assert len(unpaired) == 1
    assert "300,000 passages" in unpaired[0].getMessage()


def _telemetry_failing(
    client: QdrantClient, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Make the telemetry request raise `error`, with the collection status still answered."""

    def down(_: QdrantClient) -> dict[str, object]:
        raise error

    monkeypatch.setattr(client, "get_collection", lambda name, **_: semantic_info(status="yellow"))
    monkeypatch.setattr(serving, "_telemetry", down)


def test_qdrant_failing_to_answer_the_telemetry_keeps_the_earlier_verdict(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES
    _telemetry_failing(client, monkeypatch, ConnectionError("Qdrant is restarting"))
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served)[0] == _ALL_MODES


def test_qdrant_failing_to_answer_the_telemetry_with_no_verdict_yet_leaves_semantic_off(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    _telemetry_failing(client, monkeypatch, TimeoutError("slow at SECRET-HOST"))
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason == "Qdrant could not be asked where the semantic alias points"
    assert "could not be judged (TimeoutError)" in caplog.text
    assert "SECRET-HOST" not in caplog.text


def _not_listed(reply: dict[str, Any]) -> None:
    """Derive from the recorded reply one that does not name the semantic collection."""
    reply["result"]["collections"]["collections"][0]["id"] = "wikipedia_lexical_20261001"


def _no_segments(reply: dict[str, Any]) -> None:
    """Derive from the recorded reply one that lists the collection with no segments."""
    reply["result"]["collections"]["collections"][0]["shards"][0]["local"]["segments"] = []


@pytest.mark.parametrize("derive", [_not_listed, _no_segments])
def test_telemetry_that_does_not_describe_the_collection_never_pairs_by_guessing(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    derive: Callable[[dict[str, Any]], None],
) -> None:
    # Not listed, or listed with no segments (less detail than asked for): "nothing unindexed"
    # must not be read out of either.
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    reply = _telemetry_reply()
    derive(reply)
    monkeypatch.setattr(client, "get_collection", lambda name, **_: semantic_info(status="yellow"))
    monkeypatch.setattr(serving, "_telemetry", lambda _: reply)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.serving"):
        modes, reason = _modes_and_reason(served)
    assert modes == ("lexical",)
    assert reason == "Qdrant could not be asked where the semantic alias points"
    assert "could not be judged (_TelemetryError)" in caplog.text


def test_unindexed_points_reads_the_telemetry_over_the_real_client_with_details_level_3() -> None:
    # The path and the query are what the box's Qdrant answers on; a client left to its default
    # would get a reply that lists no collections.
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        reply = _telemetry_reply({0: ("plain", 25)}, with_lexical_plain=9_000_000)
        return httpx.Response(200, json=reply)

    client = QdrantClient(url="http://127.0.0.1:6333", transport=httpx.MockTransport(handler))
    try:  # the real client class, over a transport that answers like the server
        assert serving._unindexed_points(client, SEMANTIC) == 25
    finally:
        client.close()
    (request,) = requests
    assert (request.method, request.url.path) == ("GET", "/telemetry")
    assert dict(request.url.params) == {"details_level": "3"}


def test_segment_info_of_the_recorded_telemetry_is_valid_against_the_clients_own_model() -> None:
    # The recorded reply is the box's, and the client's published model must accept every
    # segment's `info` of it, with the type names the server uses (`plain`, `indexed`).
    segments = _telemetry_reply()["result"]["collections"]["collections"][0]["shards"][0]["local"][
        "segments"
    ]
    parsed = [models.SegmentInfo.model_validate(segment["info"]) for segment in segments]
    assert {info.segment_type.value for info in parsed} == {"plain", "indexed"}


def test_qdrant_failing_to_report_the_collection_status_keeps_the_earlier_verdict(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config, _ = _semantic_holder(tmp_path, frozen_clock)
    _semantic_built(config, client, "october")
    assert _modes_and_reason(served)[0] == _ALL_MODES

    def down(name: str, **kwargs: object) -> None:
        raise ConnectionError("Qdrant is restarting")

    monkeypatch.setattr(client, "get_collection", down)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    assert _modes_and_reason(served)[0] == _ALL_MODES


# -- threads ----------------------------------------------------------------------------------


def test_swaps_racing_reader_threads_never_close_a_store_under_a_reader(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = _holder(tmp_path, frozen_clock)
    build_snapshot(config, client, _articles("october"), _OCTOBER)
    build_snapshot(config, client, _articles("november"), _NOVEMBER)
    assert _date_served(served) == "2026-11-01"

    def read_many(_: int) -> int:
        seen = 0
        for _ in range(300):
            with served.lease() as current:
                assert current is not None
                assert current.store.count() == 2
                seen += 1
        return seen

    with ThreadPoolExecutor(max_workers=4) as pool:
        readers = [pool.submit(read_many, n) for n in range(4)]
        for target in ("wikipedia_lexical_20261001", "wikipedia_lexical_20261101") * 3:
            _point_alias_at(client, target)
            with served.lease(fresh=True):
                pass
        assert [reader.result() for reader in readers] == [300] * 4
