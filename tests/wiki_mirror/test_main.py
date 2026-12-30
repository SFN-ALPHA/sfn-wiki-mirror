"""Qualifies the command line: exit codes, the serve guard, status output, stage wiring, keys.

Runs `main` in-process with a temporary settings file and an explicit environment. The download
and parse stages are replaced by recording fakes patched into the command module, Qdrant by its
in-memory mode and uvicorn by a recorder, so nothing touches the network, a port or the real
data directory. Failure paths named here: invalid settings and an unknown command (2), `serve`
without the key (2), with a malformed clients file (2) or without Qdrant (1), a store that cannot
be opened (served `not_ready`, `degraded`), a failing stage (1), a parse with nothing downloaded
(1), the Enterprise client being closed when a download fails, and the `key` command's refusals:
`primary`, a bad name, a name already taken, a non-root caller, an unknown name, a malformed file.
`maintain` runs against a fake Qdrant and a fake unit reader: it exits 0 whenever its record was
written (Qdrant down included), never waits for the build lock (it runs beside a build that
holds it, and leaves that build's state alone) and exits 1 when the record cannot be written or
the run raises. A stage records its failure while it still holds the build lock, so the
maintenance job, which marks an in-progress state with no lock holder as interrupted, cannot
replace the stage's own reason with its generic one.
`embed` decides between a catch-up, a full run and nothing (`catchup.choose_mode`; its flags
`--full`, `--dry-run` and `--catch-up-only`, which exclude one another; the last is what the
automatic start after a build runs: a catch-up or nothing, exit 0 with no embedding_url or where a
full run would start, a refusal still 2, and a finished catch-up ending the run at once, with no
wait for Qdrant's optimizer); `--repair` is a fourth thing, which excludes `--full` and
`--catch-up-only` and takes `--dry-run` (it never asks `choose_mode`, prints counts only, needs no
key on a dry run, and refuses with 2 or finds the lock taken with 1): the stages are recorders in
the wiring tests,
and the real engine runs over two real stores and an in-memory Qdrant in the last group. Failure
paths named there: every `EmbedRefused` is exit 2 and leaves the build state alone (through
`choose_mode` and through the engine; and for real: over the safety valve, the store of the
applied snapshot gone, settings that differ), a dry run where a full run would start (2), another
embed failure (1), and a dry run that needs no key and writes no state and no change list.
`pages` runs under the build lock over the newest snapshot with a finished index and a complete
article store (once with the real stage, over a hand-made chunk archive), passing over a newer
month that was parsed but never indexed, and `status` shows its state; failure paths named
there: no indexed snapshot, a failing pass and a held lock all exit 1 and leave `build.json`
byte for byte. `media` takes no lock and returns the fetcher's own status (the
fetcher is a stand-in: no loop is started).

See docs/DESIGN.md section 6.
"""

from __future__ import annotations

import contextlib
import functools
import io
import json
import logging
import sqlite3
import stat
import tarfile
from collections.abc import Callable, Collection
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException

from tests.fixtures.qdrant_fakes import LEXICAL, SEMANTIC, FakeQdrant, lexical_info, semantic_info
from tests.fixtures.wiki_mirror_fakes import (
    API_KEY,
    TOPIC_DIMS,
    FakeState,
    FakeStateStore,
    add_semantic_index,
    build_snapshot,
    index_articles,
    make_article,
    make_config,
    make_snapshot,
    memory_client,
    write_store,
)
from wiki_mirror import __main__ as cli
from wiki_mirror import index
from wiki_mirror.build import (
    BuildError,
    BuildLockedError,
    BuildState,
    build_lock,
    chunk_path,
    read_build_state,
    snapshot_dir,
    write_build_state,
)
from wiki_mirror.catchup import CatchUpReport, RepairReport
from wiki_mirror.embed import EmbedError, EmbedRefused, semantic_state_file
from wiki_mirror.keys import hash_key
from wiki_mirror.maintain import QDRANT_TIMEOUT_SECONDS, UnitReading, run_maintenance
from wiki_mirror.maintenance_record import QdrantUnitReport, read_maintenance_record
from wiki_mirror.pagestore import pages_path, read_page
from wiki_mirror.records import Article, SnapshotMeta
from wiki_mirror.serving import ServedSnapshot
from wiki_mirror.store import store_path

pytestmark = pytest.mark.unit

_AUTH = {"Authorization": f"Bearer {API_KEY}"}


def _settings(tmp_path: Path, extra: str = "") -> Path:
    """Write a settings file whose paths are under `tmp_path`."""
    path = tmp_path / "mirror.yaml"
    path.write_text(
        f"data_dir: {tmp_path / 'data'}\nclients_file: {tmp_path / 'clients.json'}\n{extra}",
        encoding="utf-8",
    )
    return path


def _run(
    argv: list[str], env: dict[str, str] | None = None, *, euid: int = 0
) -> tuple[int, str, str]:
    """Run `main` (as root unless told otherwise) and return its exit code, stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, environ=env or {}, out=out, err=err, euid=lambda: euid)
    return code, out.getvalue(), err.getvalue()


class _UvicornRecorder:
    """Stands in for `uvicorn.run`, remembering how it was called.

    `while_serving` runs inside the call, while the app's snapshot holder and Qdrant client are
    still open, as they are for the life of the real server.
    """

    def __init__(self, while_serving: Callable[[TestClient], None] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._while_serving = while_serving

    def __call__(self, app: Any, **kwargs: Any) -> None:
        self.calls.append({"app": app, **kwargs})
        if self._while_serving is not None:
            self._while_serving(TestClient(app))


# -- configuration and usage --------------------------------------------------------------------


def test_main_invalid_settings_exit_2_with_the_problem_on_stderr(tmp_path: Path) -> None:
    config = _settings(tmp_path, "listen_port: 0\n")
    code, _, err = _run(["--config", str(config), "status"])
    assert code == 2
    assert "listen_port" in err


def test_main_unknown_settings_key_exits_2(tmp_path: Path) -> None:
    config = _settings(tmp_path, "colour: blue\n")
    assert _run(["--config", str(config), "status"])[0] == 2


def test_main_api_key_in_the_settings_file_exits_2_and_is_not_echoed(tmp_path: Path) -> None:
    config = _settings(tmp_path, f"api_key: {API_KEY}\n")
    code, _, err = _run(["--config", str(config), "status"])
    assert code == 2
    assert API_KEY not in err


def test_main_unknown_command_exits_2() -> None:
    with pytest.raises(SystemExit) as raised:
        _run(["frobnicate"])
    assert raised.value.code == 2


def test_main_no_command_exits_2() -> None:
    with pytest.raises(SystemExit) as raised:
        _run([])
    assert raised.value.code == 2


# -- serve ------------------------------------------------------------------------------------


def test_serve_without_the_api_key_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _UvicornRecorder()
    monkeypatch.setattr(cli.uvicorn, "run", recorder)
    code, _, err = _run(["--config", str(_settings(tmp_path)), "serve"])
    assert code == 2
    assert "WIKI_MIRROR_API_KEY" in err
    assert recorder.calls == []


def test_serve_with_a_too_short_key_exits_2(tmp_path: Path) -> None:
    code, _, err = _run(
        ["--config", str(_settings(tmp_path)), "serve"], {"WIKI_MIRROR_API_KEY": "short"}
    )
    assert code == 2
    assert "WIKI_MIRROR_API_KEY" in err


def test_serve_with_a_malformed_clients_file_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _UvicornRecorder()
    monkeypatch.setattr(cli.uvicorn, "run", recorder)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    (tmp_path / "clients.json").write_text("{not json", encoding="utf-8")
    code, _, err = _run(
        ["--config", str(_settings(tmp_path)), "serve"], {"WIKI_MIRROR_API_KEY": API_KEY}
    )
    assert code == 2
    assert "clients.json" in err
    assert recorder.calls == []


def test_serve_runs_uvicorn_on_the_configured_address_without_an_access_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _UvicornRecorder()
    monkeypatch.setattr(cli.uvicorn, "run", recorder)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    config = _settings(tmp_path, "listen_host: 127.0.0.1\nlisten_port: 8311\n")
    code, _, _ = _run(["--config", str(config), "serve"], {"WIKI_MIRROR_API_KEY": API_KEY})
    assert code == 0
    assert (recorder.calls[0]["host"], recorder.calls[0]["port"]) == ("127.0.0.1", 8311)
    assert recorder.calls[0]["access_log"] is False


def test_serve_with_qdrant_unreachable_exits_1_so_systemd_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(client: QdrantClient) -> str:
        raise ConnectionError

    recorder = _UvicornRecorder()
    monkeypatch.setattr(cli.uvicorn, "run", recorder)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    monkeypatch.setattr(cli, "aliased_collection", down)
    code, _, err = _run(
        ["--config", str(_settings(tmp_path)), "serve"], {"WIKI_MIRROR_API_KEY": API_KEY}
    )
    assert code == 1
    assert "Qdrant" in err
    assert recorder.calls == []


def _serve_and_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, built: QdrantClient
) -> dict[str, Any]:
    """Run `serve` over `built` and return the search status and the health body it answered."""
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: built)
    seen: dict[str, Any] = {}

    def probe(app: TestClient) -> None:
        search = app.post("/v1/wiki/search", json={"query": "one"}, headers=_AUTH)
        seen["search"] = search.status_code
        seen["health"] = app.get("/v1/wiki/health", headers=_AUTH).json()

    monkeypatch.setattr(cli.uvicorn, "run", _UvicornRecorder(probe))
    code, _, _ = _run(
        ["--config", str(_settings(tmp_path)), "serve"], {"WIKI_MIRROR_API_KEY": API_KEY}
    )
    assert code == 0
    return seen


def test_serve_alias_whose_store_is_missing_starts_not_ready_and_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Indexed under the data directory `serve` will use, so the index state is there and only
    # the article store is not.
    _, built, _ = index_articles(tmp_path, [make_article(1, "One")])
    seen = _serve_and_probe(tmp_path, monkeypatch, built)
    assert seen["search"] == 503
    assert (seen["health"]["status"], seen["health"]["collection"]) == (
        "degraded",
        "wikipedia_lexical_20261001",
    )


def test_serve_alias_whose_index_state_is_missing_starts_not_ready_and_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Indexed under another data directory: the collection exists, `serve` finds no state for it.
    _, built, _ = index_articles(tmp_path / "x", [make_article(1, "One")])
    seen = _serve_and_probe(tmp_path, monkeypatch, built)
    assert seen["search"] == 503
    assert (seen["health"]["status"], seen["health"]["applied_snapshot"]) == ("degraded", None)


def _health_clock_near_the_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `serve`'s health route read a date a few days after the test snapshot (2026-10-01).

    `serve` builds its own health report on the system clock, and a test that expects `ok` must
    not start failing forty days after the snapshot date it was written with.
    """
    real = cli.build_service

    def with_fixed_clock(*args: Any, **kwargs: Any) -> Any:
        return real(*args, clock=lambda: datetime(2026, 10, 5, tzinfo=UTC), **kwargs)

    monkeypatch.setattr(cli, "build_service", with_fixed_clock)


def test_serve_opens_the_store_the_alias_points_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = memory_client()
    build_snapshot(make_config(tmp_path), client, [make_article(1, "One")])
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    _health_clock_near_the_snapshot(monkeypatch)
    seen: dict[str, Any] = {}

    def probe(app: TestClient) -> None:
        seen["health"] = app.get("/v1/wiki/health", headers=_AUTH).json()
        seen["search"] = app.post("/v1/wiki/search", json={"query": "one"}, headers=_AUTH).json()

    monkeypatch.setattr(cli.uvicorn, "run", _UvicornRecorder(probe))
    _run(["--config", str(_settings(tmp_path)), "serve"], {"WIKI_MIRROR_API_KEY": API_KEY})
    assert (seen["health"]["status"], seen["health"]["snapshot"]) == ("ok", "2026-10-01")
    assert seen["search"]["results"][0]["title"] == "One"


def test_serve_closes_the_open_store_and_qdrant_when_the_server_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = memory_client()
    build_snapshot(make_config(tmp_path), client, [make_article(1, "One")])
    closed: list[str] = []
    real_close = client.close
    monkeypatch.setattr(client, "close", lambda: (closed.append("qdrant"), real_close())[1])
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    holders: list[ServedSnapshot] = []

    class Recording(ServedSnapshot):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            holders.append(self)

    stores: list[Any] = []

    def probe(_: TestClient) -> None:
        with holders[0].lease() as serving:
            assert serving is not None
            stores.append(serving.store)

    monkeypatch.setattr(cli, "ServedSnapshot", Recording)
    monkeypatch.setattr(cli.uvicorn, "run", _UvicornRecorder(probe))
    code, _, _ = _run(
        ["--config", str(_settings(tmp_path)), "serve"], {"WIKI_MIRROR_API_KEY": API_KEY}
    )
    with pytest.raises(sqlite3.ProgrammingError):
        stores[0].count()
    assert (code, closed) == (0, ["qdrant"])


# -- status -----------------------------------------------------------------------------------


def test_status_prints_the_build_state_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = FakeStateStore(FakeState(phase="parsing", chunks_total=435, chunks_parsed=12))
    monkeypatch.setattr(cli, "read_build_state", state.read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    report = json.loads(out)
    assert code == 0
    assert (report["build"]["phase"], report["build"]["chunks_parsed"]) == ("parsing", 12)
    assert "serving" not in report


def test_status_with_an_index_reports_the_collection_and_passage_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client, _ = index_articles(tmp_path, [make_article(1, "One"), make_article(2, "Two")])
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore(FakeState(phase="serving")).read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert code == 0
    assert json.loads(out)["serving"]["collection"] == "wikipedia_lexical_20261001"
    assert json.loads(out)["serving"]["passages"] >= 2


def test_status_counts_the_articles_of_the_store_the_alias_points_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = memory_client()
    articles = [make_article(1, "One"), make_article(2, "Two")]
    build_snapshot(make_config(tmp_path), client, articles)
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    _, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert json.loads(out)["serving"]["articles"] == 2


def test_status_reports_the_snapshot_the_collection_reflects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = memory_client()
    build_snapshot(make_config(tmp_path), client, [make_article(1, "One")])
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    _, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert json.loads(out)["serving"]["applied_snapshot"] == "20261001"


def test_status_alias_without_a_store_names_the_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client, _ = index_articles(tmp_path, [make_article(1, "One")])
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    _, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    serving = json.loads(out)["serving"]
    assert "no complete article store" in serving["problem"]
    assert serving["applied_snapshot"] == "20261001"


def test_status_alias_without_an_index_state_names_the_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client, _ = index_articles(tmp_path / "x", [make_article(1, "One")])
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    _, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    serving = json.loads(out)["serving"]
    assert "no usable index state" in serving["problem"]
    assert serving["applied_snapshot"] is None


def test_status_with_qdrant_down_still_prints_the_build_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(client: QdrantClient) -> str:
        raise ConnectionError

    state = FakeStateStore(FakeState(phase="failed", error="index: OSError"))
    monkeypatch.setattr(cli, "read_build_state", state.read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    monkeypatch.setattr(cli, "aliased_collection", down)
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    report = json.loads(out)
    assert code == 0
    assert report["build"]["error"] == "index: OSError"
    assert "not answering" in report["serving"]["error"]


def test_status_shows_the_last_update_from_the_updaters_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = {
        "at": "2026-10-18T02:21:07-05:00",
        "from": "d127090abcde",
        "to": None,
        "outcome": "deferred",
        "detail": "update to e238101fghij waits: a build is running",
        "unattended": True,
        "deferred_since": "2026-10-17T02:20:05-05:00",
    }
    path = tmp_path / "data" / "state" / "update.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert code == 0
    assert json.loads(out)["update"] == record


def test_status_without_an_update_record_says_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    _, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert json.loads(out)["update"] is None


def test_status_output_holds_no_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    _, out, err = _run(
        ["--config", str(_settings(tmp_path)), "status"], {"WIKI_MIRROR_API_KEY": API_KEY}
    )
    assert API_KEY not in out + err


# -- stages -----------------------------------------------------------------------------------


def test_index_without_any_article_store_exits_1_and_says_to_parse_first(tmp_path: Path) -> None:
    code, _, err = _run(["--config", str(_settings(tmp_path)), "index"])
    assert code == 1
    assert "run parse first" in err


def test_index_stage_gives_the_qdrant_client_a_bulk_load_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    class _Closeable:
        def close(self) -> None:
            pass

    def client(**kwargs: Any) -> _Closeable:
        seen.update(kwargs)
        return _Closeable()

    monkeypatch.setattr(cli, "QdrantClient", client)
    monkeypatch.setattr(cli.ArticleStore, "open", lambda *_a, **_k: _Closeable())
    monkeypatch.setattr(cli, "run_index", lambda *_a, **_k: 3)
    assert cli._index(make_config(tmp_path), tmp_path / "store.db") == 3
    # Above the client's 5 s default, which a 7 s upsert under memory pressure outlasted.
    assert seen["timeout"] >= 60


def test_build_runs_download_then_parse_then_index_with_the_same_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, object]] = []
    snapshot = make_snapshot()
    store_file = tmp_path / "store.db"

    def download(config: object) -> SnapshotMeta:
        calls.append(("download", None))
        return snapshot

    def parse(config: object, snap: SnapshotMeta | None = None) -> Path:
        calls.append(("parse", snap))
        return store_file

    def index(config: object, path: Path | None = None) -> int:
        calls.append(("index", path))
        return 0

    monkeypatch.setattr(cli, "_download", download)
    monkeypatch.setattr(cli, "_parse", parse)
    monkeypatch.setattr(cli, "_index", index)
    code, _, _ = _run(["--config", str(_settings(tmp_path)), "build"])
    assert code == 0
    assert calls == [("download", None), ("parse", snapshot), ("index", store_file)]


def test_build_stops_at_the_first_failing_stage_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def failing(config: object) -> SnapshotMeta:
        raise OSError("disk full")

    monkeypatch.setattr(cli, "_download", failing)
    monkeypatch.setattr(cli, "_parse", lambda config, snap=None: calls.append("parse"))
    code, _, err = _run(["--config", str(_settings(tmp_path)), "build"])
    assert code == 1
    assert "OSError" in err
    assert calls == []


class _FakeEnterprise:
    """Stands in for `EnterpriseClient`; records whether it was built and closed."""

    built = False
    closed = False

    def __init__(self, env_file: Path) -> None:
        del env_file
        _FakeEnterprise.built = True

    def close(self) -> None:
        _FakeEnterprise.closed = True


def _failing_download(config: object, client: object) -> SnapshotMeta:
    raise OSError("network down")


def test_download_failure_still_closes_the_enterprise_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeEnterprise.built = _FakeEnterprise.closed = False
    monkeypatch.setattr(cli, "EnterpriseClient", _FakeEnterprise)
    monkeypatch.setattr(cli, "run_download", _failing_download)
    code, _, _ = _run(["--config", str(_settings(tmp_path)), "download"])
    assert code == 1
    assert _FakeEnterprise.closed is True


def test_parse_uses_the_snapshot_already_downloaded_and_never_asks_enterprise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeEnterprise.built = False
    parsed: list[SnapshotMeta] = []
    snapshot = make_snapshot("2026-09-01")
    store_file = tmp_path / "store.db"

    def run_parse(config: object, snap: SnapshotMeta) -> Path:
        parsed.append(snap)
        return store_file

    monkeypatch.setattr(cli, "EnterpriseClient", _FakeEnterprise)
    monkeypatch.setattr(cli, "latest_downloaded_snapshot", lambda config: snapshot)
    monkeypatch.setattr(cli, "run_parse", run_parse)
    code, _, _ = _run(["--config", str(_settings(tmp_path)), "parse"])
    assert code == 0
    assert parsed == [snapshot]
    assert _FakeEnterprise.built is False


def test_parse_with_nothing_downloaded_exits_1_and_says_to_download_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeEnterprise.built = False
    monkeypatch.setattr(cli, "EnterpriseClient", _FakeEnterprise)
    code, _, err = _run(["--config", str(_settings(tmp_path)), "parse"])
    assert code == 1
    assert "run download first" in err
    assert _FakeEnterprise.built is False


# -- a failure always shows, and only one build runs at a time ---------------------------------


def _state(tmp_path: Path) -> BuildState:
    """The build state the test's settings point at."""
    return read_build_state(tmp_path / "data")


def test_a_failure_before_any_stage_bookkeeping_is_recorded_in_the_build_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(config: object) -> SnapshotMeta:
        raise OSError("cannot open https://example.test/chunk?token=SECRET")

    monkeypatch.setattr(cli, "_download", failing)
    code, _, _ = _run(["--config", str(_settings(tmp_path)), "build"])
    state = _state(tmp_path)
    assert code == 1
    assert state.phase == "failed"
    assert state.error == "build: OSError (see the build log)"
    assert "SECRET" not in state.error


def test_a_build_error_keeps_its_message_in_the_recorded_failure(tmp_path: Path) -> None:
    code, _, _ = _run(["--config", str(_settings(tmp_path)), "parse"])
    state = _state(tmp_path)
    assert code == 1
    assert state.phase == "failed"
    assert "no complete snapshot download" in state.error
    assert state.error.startswith("parse: BuildError")


def test_a_stage_that_found_its_own_reason_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(config: Any) -> SnapshotMeta:
        write_build_state(
            config.data_dir,
            BuildState(phase="failed", error="2 of 435 chunk downloads failed; first: chunk_7"),
        )
        raise BuildError("2 of 435 chunk downloads failed")

    monkeypatch.setattr(cli, "_download", failing)
    _run(["--config", str(_settings(tmp_path)), "build"])
    assert _state(tmp_path).error == "2 of 435 chunk downloads failed; first: chunk_7"


def test_an_old_failure_does_not_hide_a_new_one_that_no_stage_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_build_state(tmp_path / "data", BuildState(phase="failed", error="last month's reason"))

    def failing(config: object) -> SnapshotMeta:
        raise PermissionError("denied")

    monkeypatch.setattr(cli, "_download", failing)
    _run(["--config", str(_settings(tmp_path)), "build"])
    assert _state(tmp_path).error == "build: PermissionError (see the build log)"


def test_a_failure_that_cannot_be_recorded_still_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def failing(config: object) -> SnapshotMeta:
        raise OSError("boom")

    def unwritable(*_args: object, **_kwargs: object) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(cli, "_download", failing)
    monkeypatch.setattr(cli, "write_build_state", unwritable)
    code, _, err = _run(["--config", str(_settings(tmp_path)), "build"])
    assert code == 1
    assert "boom" in err  # the original failure is what the operator reads
    assert "could not record the failure" in caplog.text


def test_a_second_build_while_one_is_running_exits_1_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []
    monkeypatch.setattr(cli, "_download", lambda config: called.append("download"))
    running = BuildState(phase="parsing", chunks_total=435, chunks_parsed=120)
    write_build_state(tmp_path / "data", running)
    before = _state(tmp_path)
    with build_lock(tmp_path / "data"):
        code, _, err = _run(["--config", str(_settings(tmp_path)), "build"])
    assert code == 1
    assert "a build is already running" in err
    assert called == []
    # Not recorded as a failure: that would overwrite the running build's progress.
    assert _state(tmp_path) == before


# -- maintain: heals Qdrant beside a running build, leaving the state of a live build alone -----


def _maintain_against(monkeypatch: pytest.MonkeyPatch, qdrant: FakeQdrant) -> None:
    """Point `maintain` at a fake Qdrant and a running unit, so no socket and no systemd is used."""
    running = UnitReading(QdrantUnitReport(found=True, active=True, restarts=0))
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: qdrant)
    monkeypatch.setattr(
        cli, "run_maintenance", functools.partial(run_maintenance, unit_reader=lambda: running)
    )


def _maintain(tmp_path: Path) -> tuple[int, str, str]:
    """Run `maintain` with the test's settings.

    The free-disk floor is 0: these tests are about what `maintain` does, and with the default
    20 GB floor the outcome would follow the free space of the machine running them (a 32 GB
    tmpfs holding 18 GB free held the collection and failed them). The floor has its own tests in
    `tests/wiki_mirror/test_maintain.py`.
    """
    return _run(["--config", str(_settings(tmp_path, "min_free_disk_gb: 0\n")), "maintain"])


def test_maintain_resumes_a_paused_collection_writes_the_record_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdrant = FakeQdrant({SEMANTIC: semantic_info(status="grey"), LEXICAL: lexical_info()})
    _maintain_against(monkeypatch, qdrant)
    code, out, err = _maintain(tmp_path)
    record = read_maintenance_record(tmp_path / "data")
    assert (code, out, err) == (0, "", "")
    assert [update["collection_name"] for update in qdrant.updates] == [SEMANTIC]
    assert record is not None
    assert [action.action for action in record.actions] == ["resumed"]


def test_maintain_with_qdrant_down_exits_0_because_the_record_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = ResponseHandlingException(OSError("connection refused"))
    _maintain_against(monkeypatch, FakeQdrant({}, errors={"get_aliases": down}))
    code, _, _ = _maintain(tmp_path)
    record = read_maintenance_record(tmp_path / "data")
    assert code == 0
    assert record is not None
    assert record.problems == ("Qdrant did not answer: ResponseHandlingException",)


def test_maintain_while_a_build_holds_the_lock_still_runs_and_leaves_the_build_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdrant = FakeQdrant({SEMANTIC: semantic_info(status="grey"), LEXICAL: lexical_info()})
    _maintain_against(monkeypatch, qdrant)
    write_build_state(tmp_path / "data", BuildState(phase="parsing", chunks_parsed=120))
    before = _state(tmp_path)
    with build_lock(tmp_path / "data"):
        code, _, err = _maintain(tmp_path)
    assert code == 0
    assert "already running" not in err
    assert len(qdrant.updates) == 1
    assert _state(tmp_path) == before


def test_maintain_does_not_create_a_build_state_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _maintain_against(monkeypatch, FakeQdrant({}))
    assert _maintain(tmp_path)[0] == 0
    assert not (tmp_path / "data" / "state" / "build.json").exists()


def test_maintain_with_a_record_that_cannot_be_written_exits_1_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _maintain_against(monkeypatch, FakeQdrant({}))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "state").write_text("a file where the state directory should be")
    code, _, err = _maintain(tmp_path)
    assert code == 1
    assert "cannot write the record" in err
    assert "the record could not be written" in caplog.text


def test_maintain_an_unexpected_exception_exits_1_with_its_type_and_a_logged_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "QdrantClient", lambda **_: FakeQdrant({}))
    monkeypatch.setattr(cli, "run_maintenance", broken)
    code, _, err = _maintain(tmp_path)
    assert code == 1
    assert "RuntimeError: boom" in err
    assert "maintain failed" in caplog.text


def test_maintain_gives_the_qdrant_client_a_short_timeout_and_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    qdrant = FakeQdrant({})

    def client(**kwargs: Any) -> FakeQdrant:
        seen.update(kwargs)
        return qdrant

    _maintain_against(monkeypatch, qdrant)
    monkeypatch.setattr(cli, "QdrantClient", client)
    assert _maintain(tmp_path)[0] == 0
    # A 15-minute job: Qdrant not answering within a minute is the finding, not a wait.
    assert seen == {"url": "http://127.0.0.1:6333", "timeout": QDRANT_TIMEOUT_SECONDS}
    assert qdrant.closed is True


@pytest.mark.parametrize("command", ["download", "parse", "index", "build", "pages"])
def test_every_stage_command_runs_under_the_build_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    held: list[bool] = []

    def probe(*_args: object, **_kwargs: object) -> Any:
        try:
            with build_lock(tmp_path / "data"):
                held.append(False)
        except BuildLockedError:
            held.append(True)
        return make_snapshot()

    for stage in ("_download", "_parse", "_index", "_pages"):
        monkeypatch.setattr(cli, stage, probe)
    code, _, _ = _run(["--config", str(_settings(tmp_path)), command])
    assert code == 0
    assert held, "the stage never ran"
    assert all(held)


def test_the_build_lock_is_released_after_a_failed_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(config: object) -> SnapshotMeta:
        raise OSError("boom")

    monkeypatch.setattr(cli, "_download", failing)
    _run(["--config", str(_settings(tmp_path)), "build"])
    with build_lock(tmp_path / "data"):
        pass


def test_a_failed_stage_records_its_failure_while_it_still_holds_the_build_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The ordering the maintenance job relies on: it marks an in-progress state with a free lock
    # as interrupted, so the stage's own `failed` must be written before the lock is let go.
    held_when_written: list[bool] = []
    real_write = cli.write_build_state

    def failing(config: object) -> SnapshotMeta:
        raise OSError("boom")

    def write_and_probe(data_dir: Path, state: BuildState) -> None:
        try:
            with build_lock(data_dir):
                held_when_written.append(False)
        except BuildLockedError:
            held_when_written.append(True)
        real_write(data_dir, state)

    monkeypatch.setattr(cli, "_download", failing)
    monkeypatch.setattr(cli, "write_build_state", write_and_probe)
    write_build_state(tmp_path / "data", BuildState(phase="downloading", chunks_total=40))
    code, _, _ = _run(["--config", str(_settings(tmp_path)), "build"])
    assert code == 1
    assert held_when_written == [True]
    state = _state(tmp_path)
    assert state.phase == "failed"
    assert state.error.startswith("build: OSError")


def test_a_failed_stage_is_not_overwritten_by_the_maintenance_job_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the failure recorded under the lock, a maintenance run that follows finds `failed`, not
    # an in-progress phase, and leaves the stage's reason as it is.
    def failing(config: object) -> SnapshotMeta:
        raise OSError("boom")

    monkeypatch.setattr(cli, "_download", failing)
    write_build_state(tmp_path / "data", BuildState(phase="downloading"))
    _run(["--config", str(_settings(tmp_path)), "build"])
    failed = _state(tmp_path)
    _maintain_against(monkeypatch, FakeQdrant({}))
    assert _maintain(tmp_path)[0] == 0
    assert _state(tmp_path) == failed


def test_a_failing_embed_records_nothing_even_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_args: object, **_kwargs: object) -> int:
        raise EmbedError("the embedding server went away")

    monkeypatch.setattr(cli, "_embed", failing)
    write_build_state(tmp_path / "data", BuildState(phase="downloading"))
    before = _state(tmp_path)
    code, _, _ = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 1
    assert _state(tmp_path) == before


_EMBED_URL = "embedding_url: http://100.64.0.9:8080\n"


def test_embed_without_an_embedding_url_exits_2_and_says_which_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []
    monkeypatch.setattr(cli, "_embed", lambda *_args, **_kwargs: called.append("embed"))
    code, _, err = _run(["--config", str(_settings(tmp_path)), "embed"])
    assert code == 2
    assert "embedding_url" in err
    assert called == []


def test_embed_runs_under_the_build_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[bool] = []

    def probe(*_args: object, **_kwargs: object) -> int:
        try:
            with build_lock(tmp_path / "data"):
                held.append(False)
        except BuildLockedError:
            held.append(True)
        return 0

    monkeypatch.setattr(cli, "_embed", probe)
    code, _, _ = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 0
    assert held == [True]


def test_a_second_embed_while_a_build_runs_exits_1_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []
    monkeypatch.setattr(cli, "_embed", lambda *_args, **_kwargs: called.append("embed"))
    with build_lock(tmp_path / "data"):
        code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 1
    assert "a build is already running" in err
    assert called == []


def test_a_failing_embed_exits_1_and_leaves_the_build_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_args: object, **_kwargs: object) -> int:
        raise EmbedError("the embedding server went away")

    monkeypatch.setattr(cli, "_embed", failing)
    write_build_state(tmp_path / "data", BuildState(phase="serving"))
    before = _state(tmp_path)
    code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 1
    assert "went away" in err
    # A failing embedding run says nothing about the index being served: health must not turn
    # `degraded` because of it.
    assert _state(tmp_path) == before


def test_embed_stage_wires_the_store_the_bulk_timeout_and_the_environment_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    closed: list[str] = []

    class _Closeable:
        def close(self) -> None:
            closed.append("closed")

    def client(**kwargs: Any) -> _Closeable:
        seen.update(kwargs)
        return _Closeable()

    async def run(config: object, store: object, qdrant: object, embedder: Any) -> int:
        seen["key"] = embedder._api_key
        return 7

    monkeypatch.setattr(cli, "QdrantClient", client)
    monkeypatch.setattr(cli, "open_source_store", lambda config, qdrant: _Closeable())
    monkeypatch.setattr(cli, "choose_mode", lambda *_args, **_kwargs: "full")
    monkeypatch.setattr(cli, "run_embed", run)
    monkeypatch.setenv("EMBEDDING_API_KEY", "sentinel-key")
    config = make_config(tmp_path, embedding_url="http://100.64.0.9:8080")
    assert cli._embed(config, io.StringIO()) == 7
    assert seen["timeout"] >= 60
    assert seen["key"] == "sentinel-key"
    assert closed == ["closed", "closed"]  # the store and the Qdrant client


# -- embed: full run, catch-up, nothing, dry run --------------------------------------------------


class _StubStore:
    """Stands in for the article store of the served snapshot: it has a tag and can be closed."""

    snapshot = make_snapshot("2026-12-01")

    def close(self) -> None:
        """Nothing to release."""


class _EmbedWorld:
    """What `_embed` touches, replaced by recorders, with `mode` as `choose_mode`'s answer."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, mode: str | Exception) -> None:
        self.calls: list[str] = []
        #: Raised by `run_catch_up` when set.
        self.refuse: Exception | None = None
        self.choose_args: dict[str, Any] = {}
        self.embedder_seen: list[Any] = []
        self.dry_run_seen: list[bool] = []
        #: What `run_repair` was asked: the embedder it was given, and whether it was a dry run.
        self.repair_seen: list[tuple[Any, bool]] = []
        self.repair_report = RepairReport(
            pages=7_270_000,
            fixed=412,
            embedded=3,
            moved=1,
            kept=20,
            deleted=2_367,
            passages=41_848_746,
            expected=41_848_746,
            seconds=7_300.0,
            dry_run=False,
        )
        self.report = CatchUpReport(
            mode="catch_up",
            target="20261201",
            applied="20261001",
            listed={"added": 3, "changed": 40, "removed": 1},
            embedded=11,
            moved=5,
            kept=30,
            deleted=2,
            passages=1234,
            seconds=61.0,
            dry_run=False,
        )
        self.mode = mode
        monkeypatch.setattr(cli, "QdrantClient", lambda **_: self)
        monkeypatch.setattr(cli, "open_source_store", lambda config, qdrant: _StubStore())
        monkeypatch.setattr(cli, "choose_mode", self._choose)
        monkeypatch.setattr(cli, "run_embed", self._run_embed)
        monkeypatch.setattr(cli, "run_catch_up", self._run_catch_up)
        monkeypatch.setattr(cli, "run_repair", self._run_repair)

    def close(self) -> None:
        """The Qdrant client's close."""

    def _choose(self, config: object, client: object, store: object, *, full: bool) -> str:
        self.choose_args = {"full": full}
        if isinstance(self.mode, Exception):
            raise self.mode
        return self.mode

    async def _run_embed(self, *_args: object, **_kwargs: object) -> int:
        self.calls.append("run_embed")
        return 99

    async def _run_catch_up(
        self,
        config: object,
        client: object,
        store: object,
        embedder: Any,
        *,
        dry_run: bool = False,
    ) -> CatchUpReport:
        self.calls.append("run_catch_up")
        self.embedder_seen.append(embedder)
        self.dry_run_seen.append(dry_run)
        if self.refuse is not None:
            raise self.refuse
        return replace(self.report, dry_run=dry_run)

    async def _run_repair(
        self, config: object, client: object, embedder: Any, *, dry_run: bool = False
    ) -> RepairReport:
        self.calls.append("run_repair")
        self.repair_seen.append((embedder, dry_run))
        if self.refuse is not None:
            raise self.refuse
        return replace(self.repair_report, dry_run=dry_run)


def test_embed_with_nothing_to_do_prints_it_and_runs_neither_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "nothing")
    out = io.StringIO()
    assert cli._embed(make_config(tmp_path), out) == 0
    assert world.calls == []
    assert "reflects snapshot 20261201" in out.getvalue()


def test_embed_catch_up_runs_the_engine_with_an_embedder_and_prints_counts_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sentinel-key")
    out = io.StringIO()
    config = make_config(tmp_path, embedding_url="http://100.64.0.9:8080")
    assert cli._embed(config, out) == 1234
    assert world.calls == ["run_catch_up"]
    assert world.dry_run_seen == [False]
    assert world.embedder_seen[0]._api_key == "sentinel-key"
    line = out.getvalue()
    assert line == (
        "catch-up 20261001 -> 20261201 done in 61 s: pages listed added=3 changed=40 removed=1; "
        "embedded=11 moved=5 kept=30 deleted=2; 1234 points held now\n"
    )
    assert "sentinel-key" not in line


def test_embed_dry_run_plans_without_an_embedder_and_without_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    out = io.StringIO()
    assert cli._embed(make_config(tmp_path), out, dry_run=True) == 1234
    assert world.calls == ["run_catch_up"]
    assert world.embedder_seen == [None]
    assert world.dry_run_seen == [True]
    assert out.getvalue() == (
        "catch-up 20261001 -> 20261201, dry run, nothing written: "
        "pages listed added=3 changed=40 removed=1; 1234 points held now\n"
    )


def test_embed_full_mode_runs_the_full_stage_and_never_the_catch_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "full")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sentinel-key")
    config = make_config(tmp_path, embedding_url="http://100.64.0.9:8080")
    assert cli._embed(config, io.StringIO(), full=True) == 99
    assert world.calls == ["run_embed"]
    assert world.choose_args == {"full": True}


def test_embed_dry_run_where_a_full_run_would_start_is_refused_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "full")
    with pytest.raises(EmbedRefused, match="--dry-run plans a catch-up"):
        cli._embed(make_config(tmp_path), io.StringIO(), dry_run=True)
    assert world.calls == []


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], (False, False, False, False)),
        (["--full"], (True, False, False, False)),
        (["--dry-run"], (False, True, False, False)),
        (["--catch-up-only"], (False, False, True, False)),
        (["--repair"], (False, False, False, True)),
        (["--repair", "--dry-run"], (False, True, False, True)),
        (["--dry-run", "--repair"], (False, True, False, True)),
    ],
)
def test_embed_flags_reach_the_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    expected: tuple[bool, bool, bool, bool],
) -> None:
    seen: list[tuple[bool, bool, bool, bool]] = []

    def stage(
        config: object,
        out: object,
        *,
        full: bool,
        dry_run: bool,
        catch_up_only: bool,
        repair: bool,
    ) -> int:
        seen.append((full, dry_run, catch_up_only, repair))
        return 0

    monkeypatch.setattr(cli, "_embed", stage)
    assert _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", *flags])[0] == 0
    assert seen == [expected]


@pytest.mark.parametrize(
    "flags",
    [
        ["--full", "--dry-run"],
        ["--catch-up-only", "--full"],
        ["--catch-up-only", "--dry-run"],
        ["--repair", "--full"],
        ["--full", "--repair"],
        ["--repair", "--catch-up-only"],
        ["--repair", "--dry-run", "--full"],
    ],
)
def test_embed_flags_that_exclude_each_other_exit_2_and_start_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    called: list[str] = []
    monkeypatch.setattr(cli, "_embed", lambda *_args, **_kwargs: called.append("embed"))
    with pytest.raises(SystemExit) as raised:
        _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", *flags])
    assert raised.value.code == 2
    assert called == []


# -- embed --catch-up-only: what an automatic start may run ----------------------------------------


def test_embed_catch_up_only_without_an_embedding_url_exits_0_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    with caplog.at_level(logging.INFO, logger="wiki_mirror.main"):
        code, _, err = _run(["--config", str(_settings(tmp_path)), "embed", "--catch-up-only"])
    assert (code, err) == (0, "")
    assert world.calls == []
    assert world.choose_args == {}  # `choose_mode` was never asked, nor Qdrant opened
    assert "no embedding_url is set" in caplog.text


def test_embed_catch_up_only_with_nothing_to_do_exits_0_and_runs_neither_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "nothing")
    code, _, _ = _run(
        ["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--catch-up-only"]
    )
    assert code == 0
    assert world.calls == []


def test_embed_catch_up_only_where_a_full_run_would_start_exits_0_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Rows 2 and 3 of `choose_mode` (an unfinished full collection, no alias) say "full": a
    # days-long run that only a person starts.
    world = _EmbedWorld(monkeypatch, "full")
    with caplog.at_level(logging.INFO, logger="wiki_mirror.main"):
        code, _, _ = _run(
            ["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--catch-up-only"]
        )
    assert code == 0
    assert world.calls == []
    assert "no catch-up to do" in caplog.text


def test_embed_catch_up_only_with_a_catch_up_due_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sentinel-key")
    code, out, _ = _run(
        ["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--catch-up-only"]
    )
    assert code == 0
    assert world.calls == ["run_catch_up"]
    assert world.choose_args == {"full": False}
    assert "catch-up 20261001 -> 20261201 done" in out


@pytest.mark.parametrize("where", ["choose_mode", "run_catch_up"])
def test_embed_catch_up_only_refusal_still_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # An automatic run that meets the safety valve must fail loudly, not be skipped.
    refusal = EmbedRefused("the safety valve refused; run `embed --full`")
    world = _EmbedWorld(monkeypatch, refusal if where == "choose_mode" else "catch_up")
    world.refuse = refusal if where == "run_catch_up" else None
    code, _, err = _run(
        ["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--catch-up-only"]
    )
    assert code == 2
    assert "the safety valve refused" in err


def test_embed_catch_up_only_failing_for_another_reason_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    world.refuse = EmbedError("the embedding server went away")
    code, _, err = _run(
        ["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--catch-up-only"]
    )
    assert code == 1
    assert "went away" in err


# -- embed: a finished catch-up ends the run ------------------------------------------------------


def test_embed_has_no_wait_for_green_left() -> None:
    # Serving decides when the semantic index is ready (`serving._unindexed_points`); the run ends
    # when the catch-up does, so the unit stops holding the build lock and Qdrant's memory.
    assert not hasattr(cli, "wait_for_green")


def test_embed_catch_up_ends_with_the_run_whatever_state_qdrant_is_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No call to Qdrant's status follows the catch-up: the fake client has none to answer.
    world = _EmbedWorld(monkeypatch, "catch_up")
    code, _, _ = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 0
    assert world.calls == ["run_catch_up"]


def test_embed_dry_run_where_a_full_run_would_start_exits_2_through_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "full")
    code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--dry-run"])
    assert code == 2
    assert "--dry-run plans a catch-up" in err
    assert world.calls == []


@pytest.mark.parametrize("where", ["choose_mode", "run_catch_up"])
def test_embed_refusal_exits_2_with_its_message_and_leaves_the_build_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # The valve, a base count mismatch, a missing store of the applied snapshot, settings that
    # differ, a keyword index older than the semantic one and a verify that failed twice are all
    # `EmbedRefused` (qualified in test_catchup.py); what is qualified here is what the command
    # line does with one: exit 2, so the unit's RestartPreventExitStatus=2 stops the retries.
    refusal = EmbedRefused("the safety valve refused; run `embed --full`")
    world = _EmbedWorld(monkeypatch, refusal if where == "choose_mode" else "catch_up")
    world.refuse = refusal if where == "run_catch_up" else None
    write_build_state(tmp_path / "data", BuildState(phase="serving"))
    before = _state(tmp_path)
    code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 2
    assert "the safety valve refused; run `embed --full`" in err
    assert _state(tmp_path) == before
    with build_lock(tmp_path / "data"):  # the lock was let go
        pass


def test_embed_catch_up_failing_for_another_reason_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    world.refuse = EmbedError("the embedding server went away")
    code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed"])
    assert code == 1
    assert "went away" in err


def test_embed_help_names_the_new_flags() -> None:
    out = io.StringIO()
    with pytest.raises(SystemExit) as raised, contextlib.redirect_stdout(out):
        _run(["embed", "--help"])
    assert raised.value.code == 0
    assert "--full" in out.getvalue()
    assert "--dry-run" in out.getvalue()
    assert "--repair" in out.getvalue()


# -- embed --repair: the collection brought back to what its snapshot's store says ---------------


def test_embed_repair_runs_the_sweep_with_an_embedder_and_prints_counts_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sentinel-key")
    out = io.StringIO()
    config = make_config(tmp_path, embedding_url="http://100.64.0.9:8080")
    assert cli._embed(config, out, repair=True) == 41_848_746
    # Neither the lexical collection nor the served snapshot is looked at: the sweep reads the
    # store of the semantic state's own snapshot.
    assert world.calls == ["run_repair"]
    assert world.choose_args == {}
    [(embedder, dry_run)] = world.repair_seen
    assert (embedder._api_key, dry_run) == ("sentinel-key", False)
    line = out.getvalue()
    assert line == (
        "repair done in 7300 s: 7270000 pages swept, 412 needed work; embedded=3 moved=1 "
        "kept=20 deleted=2367; 41848746 points held now (41848746 expected)\n"
    )
    assert "sentinel-key" not in line


def test_embed_repair_dry_run_needs_no_embedder_and_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    world.repair_report = replace(world.repair_report, passages=41_852_517)
    out = io.StringIO()
    assert cli._embed(make_config(tmp_path), out, repair=True, dry_run=True) == 41_852_517
    assert world.calls == ["run_repair"]
    assert world.repair_seen == [(None, True)]
    assert out.getvalue() == (
        "repair, dry run, nothing written: 7270000 pages swept, 412 disagree with the store; "
        "would write embedded=3 moved=1 kept=20 deleted=2367; 41852517 points held now, "
        "41848746 expected\n"
    )


def test_embed_repair_through_the_command_line_runs_the_sweep_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    monkeypatch.setenv("EMBEDDING_API_KEY", "sentinel-key")
    code, out, _ = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--repair"])
    assert code == 0
    assert world.calls == ["run_repair"]
    assert out.startswith("repair done in")


def test_embed_repair_dry_run_through_the_command_line_runs_the_sweep_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    write_build_state(tmp_path / "data", BuildState(phase="serving"))
    before = _state(tmp_path)
    code, out, _ = _run(
        ["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--repair", "--dry-run"]
    )
    assert code == 0
    assert world.repair_seen == [(None, True)]
    assert out.startswith("repair, dry run, nothing written:")
    assert _state(tmp_path) == before


@pytest.mark.parametrize("flags", [["--repair"], ["--repair", "--dry-run"]])
def test_embed_repair_without_an_embedding_url_exits_2_and_says_which_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    code, _, err = _run(["--config", str(_settings(tmp_path)), "embed", *flags])
    assert code == 2
    assert "embedding_url" in err
    assert world.calls == []


def test_embed_repair_refusal_exits_2_with_its_message_and_leaves_the_build_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A catch-up pending, a store that is not the collection's, the trip, a count that stays wrong:
    # all `EmbedRefused` (qualified in test_catchup.py); here, what the command line does with
    # one: exit 2, so the unit's RestartPreventExitStatus=2 stops the retries.
    world = _EmbedWorld(monkeypatch, "catch_up")
    world.refuse = EmbedRefused("a catch-up of the collection is pending; run `embed --full`")
    write_build_state(tmp_path / "data", BuildState(phase="serving"))
    before = _state(tmp_path)
    code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--repair"])
    assert code == 2
    assert "a catch-up of the collection is pending" in err
    assert _state(tmp_path) == before
    with build_lock(tmp_path / "data"):  # the lock was let go
        pass


def test_embed_repair_failing_for_another_reason_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    world.refuse = EmbedError("the embedding server went away")
    code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", "--repair"])
    assert code == 1
    assert "went away" in err


@pytest.mark.parametrize("flags", [["--repair"], ["--repair", "--dry-run"]])
def test_embed_repair_while_a_build_holds_the_lock_exits_1_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    world = _EmbedWorld(monkeypatch, "catch_up")
    with build_lock(tmp_path / "data"):
        code, _, err = _run(["--config", str(_settings(tmp_path, _EMBED_URL)), "embed", *flags])
    assert code == 1
    assert "a build is already running" in err
    assert world.calls == []


# -- embed against the real engine ---------------------------------------------------------------

#: The settings of the embed tests below: the fake model's length, no free-disk floor (the machine
#: running the tests must not decide), and the embedding server's address (never called).
_EMBED_SETTINGS = (
    f"{_EMBED_URL}embedding_dimensions: {TOPIC_DIMS}\nmin_free_disk_gb: 0\n"
)


def _month(label: str, changed: Collection[int] = ()) -> list[Article]:
    """Five articles; those in `changed` carry `label` in their text, so they differ by month."""
    articles = []
    for page_id in range(1, 6):
        edition = label if page_id in changed else "base"
        text = f"Page {page_id} is a planet, in the {edition} text."
        articles.append(make_article(page_id, f"Page {page_id}", {"": text}))
    return articles


def _october_and_november(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: Collection[int]
) -> Path:
    """The state after a monthly build: a semantic index of October, the keyword index on November.

    `cli` is given the one in-memory Qdrant client holding both. Returns the settings file.
    """
    config = make_config(tmp_path, embedding_dimensions=TOPIC_DIMS)
    client = memory_client()
    october, november = make_snapshot("2026-10-01"), make_snapshot("2026-11-01")
    build_snapshot(config, client, _month("october"), october)
    add_semantic_index(config, client, _month("october"), october)
    build_snapshot(config, client, _month("november", changed), november)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    return _settings(tmp_path, _EMBED_SETTINGS)


def _semantic_state_bytes(tmp_path: Path) -> bytes:
    return semantic_state_file(tmp_path / "data", "20261001").read_bytes()


def test_embed_dry_run_plans_the_catch_up_through_the_command_line_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _october_and_november(tmp_path, monkeypatch, changed={2})
    before = _semantic_state_bytes(tmp_path)
    code, out, err = _run(["--config", str(settings), "embed", "--dry-run"])
    assert (code, err) == (0, "")
    assert out == (
        "catch-up 20261001 -> 20261101, dry run, nothing written: pages listed "
        "added=0 removed=0 changed=1 renamed=0 disambiguation=0 recheck=0; "
        "5 points held now\n"
    )
    assert _semantic_state_bytes(tmp_path) == before
    assert list((tmp_path / "data" / "state").glob("catchup_*")) == []


def test_embed_refuses_a_catch_up_over_the_safety_valve_with_exit_2_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _october_and_november(tmp_path, monkeypatch, changed={1, 2, 3, 4, 5})
    before = _semantic_state_bytes(tmp_path)
    code, _, err = _run(["--config", str(settings), "embed"])
    assert code == 2
    assert "`embed --full`" in err
    assert _semantic_state_bytes(tmp_path) == before
    assert list((tmp_path / "data" / "state").glob("catchup_*")) == []


def test_embed_refuses_when_the_store_of_the_applied_snapshot_is_gone_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _october_and_november(tmp_path, monkeypatch, changed={2})
    store_path(tmp_path / "data", make_snapshot("2026-10-01")).unlink()
    code, _, err = _run(["--config", str(settings), "embed"])
    assert code == 2
    assert "snapshot 20261001" in err


def test_embed_refuses_when_the_settings_differ_from_the_collections_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _october_and_november(tmp_path, monkeypatch, changed={2})
    settings = _settings(tmp_path, f"{_EMBED_SETTINGS}embedding_model: another-model\n")
    code, _, err = _run(["--config", str(settings), "embed", "--dry-run"])
    assert code == 2
    assert "`embed --full`" in err


def test_embed_with_a_collection_that_reflects_the_served_snapshot_says_so_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, embedding_dimensions=TOPIC_DIMS)
    client = memory_client()
    build_snapshot(config, client, _month("october"))
    add_semantic_index(config, client, _month("october"))
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: client)
    code, out, _ = _run(["--config", str(_settings(tmp_path, _EMBED_SETTINGS)), "embed"])
    assert code == 0
    assert out == "embed: the semantic index reflects snapshot 20261001\n"


def test_status_runs_while_a_build_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    with build_lock(tmp_path / "data"):
        code, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert code == 0
    assert json.loads(out)["build"]["phase"] == "idle"


# -- pages: the reader's pages pass, and media: its image fetcher ---------------------------------


def _pages_settings(tmp_path: Path) -> Path:
    """Settings for a pages pass in this process, with the NAS under `tmp_path`."""
    return _settings(
        tmp_path, f"snapshot_dir: {tmp_path / 'nas'}\nparse_workers: 1\nmin_free_disk_gb: 0\n"
    )


def _store(tmp_path: Path, date: str, *, complete: bool = True) -> None:
    """Leave an article store of the snapshot of `date`, as a build (or a killed parse) does."""
    write_store(
        make_config(tmp_path), [make_article(1, "One")], make_snapshot(date), finalize=complete
    )


def _indexed(tmp_path: Path, *dates: str) -> None:
    """Leave what a build of each snapshot leaves: a complete store and a finished index state."""
    client = memory_client()
    for date in dates:
        build_snapshot(
            make_config(tmp_path), client, [make_article(1, "One")], make_snapshot(date)
        )


def _index_state(tmp_path: Path, tag: str, *, finished: bool) -> None:
    """Write the index state of the collection born `tag`, as `index` serialises it."""
    state = index._IndexState(
        born=tag,
        last_page_id=1,
        passages=1,
        over_stride=0,
        empty=0,
        complete=finished,
        applied_snapshot=tag if finished else "",
    )
    path = index.index_state_file(tmp_path / "data", tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(state.as_json(), encoding="utf-8")


def _passes(monkeypatch: pytest.MonkeyPatch, problem: Exception | None = None) -> list[str]:
    """Replace the pages stage with a recorder of the snapshot dates it was given."""
    dates: list[str] = []

    def run_pages(config: object, snapshot: SnapshotMeta) -> Path:
        dates.append(snapshot.date)
        if problem is not None:
            raise problem
        return Path("unused")

    monkeypatch.setattr(cli, "run_pages", run_pages)
    return dates


def _build_json(tmp_path: Path) -> Path:
    """The build state's file."""
    return tmp_path / "data" / "state" / "build.json"


def test_pages_builds_the_newest_indexed_snapshots_pages_file_and_status_shows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = str(_pages_settings(tmp_path))
    _indexed(tmp_path, "2026-09-01", "2026-10-01")
    snapshot = make_snapshot("2026-10-01")
    record = {
        "identifier": 7,
        "name": "Seven",
        "version": {"identifier": 70},
        "article_body": {"html": "<p>Seven is a number.</p>"},
    }
    payload = (json.dumps(record) + "\n").encode()
    directory = snapshot_dir(make_config(tmp_path, snapshot_dir=tmp_path / "nas"), snapshot)
    directory.mkdir(parents=True)
    with tarfile.open(chunk_path(directory, snapshot.chunk_ids[0]), "w:gz") as archive:
        member = tarfile.TarInfo("chunk.ndjson")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    code, _, err = _run(["--config", settings, "pages"])
    assert (code, err) == (0, "")
    page = read_page(pages_path(tmp_path / "data", snapshot), 7)
    assert page is not None
    assert "Seven is a number." in page.html
    assert not _build_json(tmp_path).exists()
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    report = json.loads(_run(["--config", settings, "status"])[1])["pages"]
    assert (report["snapshot_date"], report["phase"]) == ("2026-10-01", "complete")
    assert (report["chunks_done"], report["chunks_total"], report["pages"]) == (1, 1, 1)


@pytest.mark.parametrize("state", [None, "unfinished"])
def test_pages_passes_over_a_newer_complete_store_that_was_never_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str | None
) -> None:
    # A build that parsed, then failed to index: its month is not the one served.
    _indexed(tmp_path, "2026-10-01")
    _store(tmp_path, "2026-11-01")
    if state is not None:
        _index_state(tmp_path, "20261101", finished=False)
    dates = _passes(monkeypatch)
    assert _run(["--config", str(_pages_settings(tmp_path)), "pages"])[0] == 0
    assert dates == ["2026-10-01"]


def test_pages_passes_over_an_indexed_snapshot_whose_store_is_not_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _indexed(tmp_path, "2026-10-01")
    _store(tmp_path, "2026-11-01", complete=False)
    _index_state(tmp_path, "20261101", finished=True)
    dates = _passes(monkeypatch)
    assert _run(["--config", str(_pages_settings(tmp_path)), "pages"])[0] == 0
    assert dates == ["2026-10-01"]


def test_pages_closes_the_article_store_before_the_long_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _indexed(tmp_path, "2026-10-01")
    closed: list[bool] = []
    real_close = cli.ArticleStore.close

    def close(store: Any) -> None:
        closed.append(True)
        real_close(store)

    def run_pages(config: object, snapshot: SnapshotMeta) -> Path:
        assert closed == [True]
        return Path("unused")

    monkeypatch.setattr(cli.ArticleStore, "close", close)
    monkeypatch.setattr(cli, "run_pages", run_pages)
    assert _run(["--config", str(_pages_settings(tmp_path)), "pages"])[0] == 0


@pytest.mark.parametrize(
    "leftover", ["nothing", "incomplete store", "store never indexed", "index but no store"]
)
def test_pages_without_an_indexed_snapshot_exits_1_and_says_to_build_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leftover: str
) -> None:
    if leftover == "incomplete store":
        _store(tmp_path, "2026-10-01", complete=False)
    elif leftover == "store never indexed":
        _store(tmp_path, "2026-10-01")
    elif leftover == "index but no store":
        _index_state(tmp_path, "20261001", finished=True)
    dates = _passes(monkeypatch)
    code, _, err = _run(["--config", str(_pages_settings(tmp_path)), "pages"])
    assert code == 1
    assert "no indexed snapshot to build pages for; run a build first" in err
    assert dates == []
    assert not _build_json(tmp_path).exists()


@pytest.mark.parametrize(
    "problem", [BuildError("2 of 435 chunks failed"), OSError("disk full"), RuntimeError("boom")]
)
def test_a_failing_pages_pass_exits_1_and_leaves_build_json_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: Exception
) -> None:
    _indexed(tmp_path, "2026-10-01")
    write_build_state(tmp_path / "data", BuildState(phase="serving", chunks_total=435))
    before = _build_json(tmp_path).read_bytes()
    _passes(monkeypatch, problem)
    code, _, err = _run(["--config", str(_pages_settings(tmp_path)), "pages"])
    assert code == 1
    assert f"pages failed: {type(problem).__name__}" in err
    assert _build_json(tmp_path).read_bytes() == before
    with build_lock(tmp_path / "data"):  # the lock was let go
        pass


def test_pages_while_the_build_lock_is_held_exits_1_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _indexed(tmp_path, "2026-10-01")
    write_build_state(tmp_path / "data", BuildState(phase="parsing", chunks_parsed=120))
    before = _build_json(tmp_path).read_bytes()
    dates = _passes(monkeypatch)
    with build_lock(tmp_path / "data"):
        code, _, err = _run(["--config", str(_pages_settings(tmp_path)), "pages"])
    assert code == 1
    assert "a build is already running" in err
    assert dates == []
    assert _build_json(tmp_path).read_bytes() == before
    assert not (tmp_path / "data" / "state" / "pages.json").exists()


@pytest.mark.parametrize("status", [0, 1])
def test_media_returns_the_fetchers_status_without_holding_the_build_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    seen: list[Path] = []

    def run_media(config: Any) -> int:
        # The lock is free while the fetcher runs: a build never waits for it.
        with build_lock(config.data_dir):
            seen.append(config.data_dir)
        return status

    monkeypatch.setattr(cli, "run_media", run_media)
    assert _run(["--config", str(_settings(tmp_path)), "media"])[0] == status
    assert seen == [tmp_path / "data"]
    assert not _build_json(tmp_path).exists()


def test_media_starts_while_a_build_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "run_media", lambda config: 0)
    with build_lock(tmp_path / "data"):
        code, _, err = _run(["--config", str(_settings(tmp_path)), "media"])
    assert (code, err) == (0, "")


def test_status_shows_where_the_pages_pass_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {
        "snapshot_date": "2026-10-01",
        "phase": "failed",
        "chunks_total": 435,
        "chunks_done": 120,
        "pages": 2_000_000,
        "cleaner_version": 1,
        "error": "BuildError: 1 of 315 chunks failed",
        "updated_at": "2026-10-03T01:00:00Z",
    }
    path = tmp_path / "data" / "state" / "pages.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "status"])
    assert code == 0
    assert json.loads(out)["pages"] == state


def test_status_before_any_pages_pass_says_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "read_build_state", FakeStateStore().read)
    monkeypatch.setattr(cli, "QdrantClient", lambda **_: memory_client())
    report = json.loads(_run(["--config", str(_settings(tmp_path)), "status"])[1])["pages"]
    assert (report["phase"], report["snapshot_date"], report["error"]) == ("idle", "", "")


# -- key --------------------------------------------------------------------------------------


def _clients(tmp_path: Path) -> dict[str, str]:
    """The clients file of the test, parsed (empty when absent)."""
    path = tmp_path / "clients.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_key_add_prints_the_key_once_and_stores_only_its_hash(tmp_path: Path) -> None:
    code, out, err = _run(["--config", str(_settings(tmp_path)), "key", "add", "claude-code"])
    key = out.strip().splitlines()[-1]
    assert code == 0
    assert len(key) >= 64
    assert "will not be shown again" in out
    assert out.count(key) == 1
    assert key not in err
    assert key not in (tmp_path / "clients.json").read_text(encoding="utf-8")
    assert _clients(tmp_path) == {"claude-code": hash_key(key)}


def test_key_add_new_file_is_group_readable_not_world_readable(tmp_path: Path) -> None:
    _run(["--config", str(_settings(tmp_path)), "key", "add", "worker"])
    mode = stat.S_IMODE((tmp_path / "clients.json").stat().st_mode)
    assert mode == 0o640
    assert (tmp_path / "clients.json").stat().st_gid == tmp_path.stat().st_gid


def test_key_add_primary_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    code, out, err = _run(["--config", str(_settings(tmp_path)), "key", "add", "primary"])
    assert code == 2
    assert "WIKI_MIRROR_API_KEY" in err
    assert out == ""
    assert not (tmp_path / "clients.json").exists()


@pytest.mark.parametrize("name", ["Claude", "1abc", "has space", "under_score", "x" * 33])
def test_key_add_invalid_name_is_refused(tmp_path: Path, name: str) -> None:
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "key", "add", name])
    assert (code, out) == (2, "")
    assert not (tmp_path / "clients.json").exists()


def test_key_add_existing_name_is_refused_and_keeps_the_first_key(tmp_path: Path) -> None:
    args = ["--config", str(_settings(tmp_path)), "key", "add", "worker"]
    _run(args)
    before = _clients(tmp_path)
    code, out, err = _run(args)
    assert (code, out) == (1, "")
    assert "already exists" in err
    assert _clients(tmp_path) == before


def test_key_add_as_a_non_root_user_is_refused(tmp_path: Path) -> None:
    code, out, err = _run(
        ["--config", str(_settings(tmp_path)), "key", "add", "worker"], euid=1000
    )
    assert (code, out) == (2, "")
    assert "root" in err
    assert not (tmp_path / "clients.json").exists()


def test_key_add_never_overwrites_a_malformed_clients_file(tmp_path: Path) -> None:
    (tmp_path / "clients.json").write_text("{not json", encoding="utf-8")
    code, out, _ = _run(["--config", str(_settings(tmp_path)), "key", "add", "worker"])
    assert (code, out) == (1, "")
    assert (tmp_path / "clients.json").read_text(encoding="utf-8") == "{not json"


def test_key_list_prints_names_only(tmp_path: Path) -> None:
    config = str(_settings(tmp_path))
    for name in ("worker", "claude-code"):
        _run(["--config", config, "key", "add", name])
    code, out, _ = _run(["--config", config, "key", "list"], euid=1000)
    assert code == 0
    assert out.splitlines() == ["claude-code", "worker"]
    assert all(digest not in out for digest in _clients(tmp_path).values())


def test_key_list_with_no_clients_says_so_on_stderr(tmp_path: Path) -> None:
    code, out, err = _run(["--config", str(_settings(tmp_path)), "key", "list"])
    assert (code, out) == (0, "")
    assert "only the primary key" in err


def test_key_revoke_removes_the_client(tmp_path: Path) -> None:
    config = str(_settings(tmp_path))
    for name in ("worker", "claude-code"):
        _run(["--config", config, "key", "add", name])
    code, _, _ = _run(["--config", config, "key", "revoke", "worker"])
    assert code == 0
    assert list(_clients(tmp_path)) == ["claude-code"]


def test_key_revoke_unknown_name_exits_1(tmp_path: Path) -> None:
    code, _, err = _run(["--config", str(_settings(tmp_path)), "key", "revoke", "nobody"])
    assert code == 1
    assert "no client named" in err


def test_key_revoke_primary_is_refused(tmp_path: Path) -> None:
    code, _, err = _run(["--config", str(_settings(tmp_path)), "key", "revoke", "primary"])
    assert code == 2
    assert "mirror.env" in err


def test_key_commands_leave_no_temporary_files_behind(tmp_path: Path) -> None:
    config = str(_settings(tmp_path))
    _run(["--config", config, "key", "add", "worker"])
    _run(["--config", config, "key", "revoke", "worker"])
    assert sorted(path.name for path in tmp_path.iterdir() if "clients" in path.name) == [
        "clients.json"
    ]

