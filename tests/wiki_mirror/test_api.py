"""Qualifies the mirror's HTTP API: auth, request ids, validation, errors, shapes, health.

Runs the FastAPI app in-process through `TestClient` over a real finalized store and an
in-memory index (search and article routes) or a stub search (error paths), so the contract with
the primary client (JSON shapes, status codes, `X-Request-ID`) is checked without a server.
Failure paths named here: no key, a wrong key and a revoked key (401), a bad request id
(replaced), unknown fields and out-of-range values (422), no snapshot yet (503 not_ready),
Qdrant refusing or not replying in time (503 index_unavailable), a search refused because too
many are running (503 search_busy), a crash (JSON 500), a malformed clients file (refused at
start, ignored at runtime), the alias moving or its store being unusable, and every health state.
The search modes: an unknown mode (422), and `semantic` or `hybrid` with no usable semantic index,
after the monthly build, with the embedding server failing, timing out or refusing the key (503
semantic_unavailable, never keyword results, never the key or the query), and health's
`search_modes` and `searchable_reason`. The causes that turn health `degraded` for a person to act
on (docs/DECISIONS.md D12): a held, failed or rolled-back code update, a deferral past
`UPDATE_DEFERRED_DAYS` and a build silent for `BUILD_STALLED_HOURS`, each with its boundary, its
clearing, its one log line each way, and the reading of a missing or invalid time as unknown; and a
served collection that holds another number of points than its state says, as the maintenance job
counted it (a count for another promise, for a run in progress or while a build runs is ignored,
and health never counts), and a pending repair that has written nothing for
`REPAIR_STALLED_HOURS`, which the count check cannot see. One
test drives the route through every embedding failure that logs (busy, rejected, bad_reply,
unreachable, breaker_open), with the key and the question in the fake server's own error text and
every logger at DEBUG, and finds neither in a log line or a reply.

The guard's one exception, the reader's cookie (docs/ROADMAP.md "The reader"): the cookie refused
on every path outside `/reader`, under a root path that could remap one and when it holds the
primary key, a browser without a key sent to sign in (401 for a write), a revoked key's cookie, a
shadowing cookie, a write posted from another origin (403), no cookie value in any log line, and
which paths need no key. Also the reader's wiring to the pages file and the image fetcher's
socket: a signed-out image request and a cross-site post to the image tools tell the fetcher
nothing.

See docs/DESIGN.md section 6.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from starlette.responses import PlainTextResponse
from starlette.testclient import WebSocketDisconnect
from starlette.types import Receive, Scope, Send

from tests.fixtures.clock import FrozenClock
from tests.fixtures.wiki_mirror_fakes import (
    API_KEY,
    FakeEmbeddingServer,
    FakeState,
    FakeStateStore,
    StubServed,
    add_semantic_index,
    build_snapshot,
    index_without_store,
    make_article,
    make_config,
    make_snapshot,
    memory_client,
    served_over,
    write_store,
)
from wiki_mirror.api import (
    BUILD_STALLED_HOURS,
    MAINTENANCE_STALE_MINUTES,
    PROGRESS_STALLED_MINUTES,
    QDRANT_CRASH_REPORT_HOURS,
    REPAIR_STALLED_HOURS,
    SEMANTIC_BEHIND_DAYS,
    STALE_AFTER_DAYS,
    UPDATE_DEFERRED_DAYS,
    ServiceHealth,
    _Guard,
    build_service,
    create_app,
)
from wiki_mirror.config import MirrorConfig
from wiki_mirror.embed import semantic_state_file
from wiki_mirror.keys import (
    RECHECK_SECONDS,
    ClientKeyError,
    ClientKeys,
    add_client,
    revoke_client,
)
from wiki_mirror.pagehtml import CLEANER_VERSION, clean_page
from wiki_mirror.pagestore import (
    PageRow,
    PageStoreWriter,
    building_path,
    compress_html,
    pages_path,
)
from wiki_mirror.progress import ProgressPublisher, progress_file
from wiki_mirror.records import MAX_PAGE_ID, Article
from wiki_mirror.search import SearchBusyError, SearchReply, SemanticUnavailableError
from wiki_mirror.serving import ALIAS_RECHECK_SECONDS, ServedSnapshot

pytestmark = pytest.mark.contract

_AUTH = {"Authorization": f"Bearer {API_KEY}"}
_FILLER = "The committee reviewed the proposal and recorded its findings in the minutes. "

#: Builds an app over a real store and index; arguments are `MirrorConfig` overrides.
AppFactory = Callable[..., tuple[TestClient, MirrorConfig]]


def _now() -> datetime:
    """The health clock of every test that is not about staleness.

    Between the dates of the test snapshots (2026-10-01 and 2026-11-01), so neither is past the
    staleness limit and the tests do not age out as the real calendar moves on.
    """
    return datetime(2026, 11, 5, tzinfo=UTC)


def _articles(label: str = "") -> list[Article]:
    """Two articles: one with a long body (for paged reads) and one short."""
    long_body = "\n\n".join(f"Paragraph {n} about zeppelins. {_FILLER * 4}" for n in range(30))
    return [
        make_article(3, "Zeppelin", {"": long_body}),
        make_article(5, "Mercury", {"": f"Mercury is a planet. {label} {_FILLER}"}),
    ]


@pytest.fixture
def app_factory(tmp_path: Path, frozen_clock: FrozenClock) -> Iterator[AppFactory]:
    """Makes apps over `_articles` and closes every snapshot holder they used."""
    holders: list[ServedSnapshot] = []

    def make(**config: object) -> tuple[TestClient, MirrorConfig]:
        served, client, settings = served_over(
            tmp_path, _articles(), clock=frozen_clock.monotonic, **config
        )
        holders.append(served)
        health = ServiceHealth(
            settings, served, client, state_reader=FakeStateStore().read, clock=_now
        )
        return TestClient(create_app(settings, served, health)), settings

    yield make
    for holder in holders:
        holder.close()


class _StubSearch:
    """A search that raises what it is given, to drive the error paths."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def search(
        self, query: str, limit: int, mode: str = "lexical", *, request_id: str | None = None
    ) -> SearchReply:
        raise self._error


def _stub_app(config: MirrorConfig, error: Exception) -> TestClient:
    """An app whose search raises `error`."""
    return TestClient(create_app(config, StubServed(_StubSearch(error)), lambda: {"status": "ok"}))  # type: ignore[arg-type]


def _empty_app(config: MirrorConfig, health: dict[str, Any] | None = None) -> TestClient:
    """An app with no snapshot to serve."""
    return TestClient(create_app(config, StubServed(None), lambda: health or {}))  # type: ignore[arg-type]


# -- authentication ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/v1/wiki/search"),
        ("get", "/v1/wiki/article?page_id=3"),
        ("get", "/v1/wiki/health"),
        ("get", "/v1/wiki/nothing-here"),
        ("post", "/mcp"),
        ("get", "/mcp"),
    ],
)
def test_api_request_without_a_key_is_401_on_every_route(
    app_factory: AppFactory, method: str, path: str
) -> None:
    client, _ = app_factory()
    body = {"query": "zeppelin"} if method == "post" else None
    response = client.request(method, path, json=body)
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_api_wrong_key_is_401_and_does_not_echo_either_key(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/health", headers={"Authorization": "Bearer " + "x" * 40})
    assert response.status_code == 401
    assert API_KEY not in response.text
    assert "x" * 40 not in response.text


def test_api_key_with_a_wrong_scheme_is_401(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/health", headers={"Authorization": f"Basic {API_KEY}"})
    assert response.status_code == 401


def test_api_empty_bearer_token_is_401(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    assert client.get("/v1/wiki/health", headers={"Authorization": "Bearer "}).status_code == 401


def test_api_bad_key_beats_a_bad_body_so_validation_never_leaks_to_strangers(
    app_factory: AppFactory,
) -> None:
    client, _ = app_factory()
    assert client.post("/v1/wiki/search", json={"bogus": 1}).status_code == 401


def test_create_app_without_an_api_key_refuses(tmp_path: Path) -> None:
    config = make_config(tmp_path, api_key=None)
    with pytest.raises(ValueError, match="WIKI_MIRROR_API_KEY"):
        create_app(config, StubServed(None), lambda: {})  # type: ignore[arg-type]


def test_api_unknown_path_with_a_key_is_the_json_404(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/nothing-here", headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (404, "not_found")


# -- per-agent keys ---------------------------------------------------------------------------


def _keyed_app(
    tmp_path: Path, frozen_clock: FrozenClock
) -> tuple[TestClient, Path, ServedSnapshot]:
    """An app whose keys come from a clients file in `tmp_path`, on the test clock."""
    served, client, settings = served_over(
        tmp_path, _articles(), clock=frozen_clock.monotonic, clients_file=tmp_path / "clients.json"
    )
    keys = ClientKeys(settings.clients_file, API_KEY, clock=frozen_clock.monotonic)
    health = ServiceHealth(settings, served, client, state_reader=FakeStateStore().read, clock=_now)
    app = create_app(settings, served, health, keys=keys)
    return TestClient(app), settings.clients_file, served


def test_api_listed_agent_key_is_accepted(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    path = tmp_path / "clients.json"
    key = add_client(path, "claude-code")
    client, _, served = _keyed_app(tmp_path, frozen_clock)
    response = client.get("/v1/wiki/health", headers={"Authorization": f"Bearer {key}"})
    served.close()
    assert response.status_code == 200


def test_api_search_logs_the_name_of_the_agent_that_asked(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    key = add_client(tmp_path / "clients.json", "claude-code")
    client, _, served = _keyed_app(tmp_path, frozen_clock)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        client.post(
            "/v1/wiki/search",
            json={"query": "zeppelin"},
            headers={"Authorization": f"Bearer {key}", "X-Request-ID": "req-5"},
        )
        client.post("/v1/wiki/search", json={"query": "zeppelin"}, headers=_AUTH)
    served.close()
    assert "search request=req-5 client=claude-code" in caplog.text
    assert "client=primary" in caplog.text


def test_api_revoked_agent_key_is_401_without_restarting(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    path = tmp_path / "clients.json"
    key = add_client(path, "worker")
    client, _, served = _keyed_app(tmp_path, frozen_clock)
    headers = {"Authorization": f"Bearer {key}"}
    assert client.get("/v1/wiki/health", headers=headers).status_code == 200
    revoke_client(path, "worker")
    frozen_clock.advance(RECHECK_SECONDS + 1)
    after = client.get("/v1/wiki/health", headers=headers)
    served.close()
    assert after.status_code == 401


def test_api_agent_key_added_while_running_is_accepted_without_restarting(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    client, path, served = _keyed_app(tmp_path, frozen_clock)
    key = add_client(path, "worker")
    headers = {"Authorization": f"Bearer {key}"}
    assert client.get("/v1/wiki/health", headers=headers).status_code == 401
    frozen_clock.advance(RECHECK_SECONDS + 1)
    after = client.get("/v1/wiki/health", headers=headers)
    served.close()
    assert after.status_code == 200


def test_api_malformed_clients_file_at_runtime_keeps_the_last_good_keys(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    path = tmp_path / "clients.json"
    key = add_client(path, "worker")
    client, _, served = _keyed_app(tmp_path, frozen_clock)
    path.write_text("{not json", encoding="utf-8")
    os.utime(path, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
    frozen_clock.advance(RECHECK_SECONDS + 1)
    headers = {"Authorization": f"Bearer {key}"}
    codes = (
        client.get("/v1/wiki/health", headers=headers).status_code,
        client.get("/v1/wiki/health", headers=_AUTH).status_code,
    )
    served.close()
    assert codes == (200, 200)


def test_create_app_with_a_malformed_clients_file_refuses_to_start(tmp_path: Path) -> None:
    path = tmp_path / "clients.json"
    path.write_text("{not json", encoding="utf-8")
    config = make_config(tmp_path, clients_file=path)
    with pytest.raises(ClientKeyError):
        create_app(config, StubServed(None), lambda: {})  # type: ignore[arg-type]


# -- request ids ------------------------------------------------------------------------------


def test_api_valid_request_id_is_echoed(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/health", headers={**_AUTH, "X-Request-ID": "turn-42:a.b_c"})
    assert response.headers["X-Request-ID"] == "turn-42:a.b_c"


@pytest.mark.parametrize("bad", ["has space", "x" * 65, "semi;colon", "slash/id"])
def test_api_malformed_request_id_is_replaced_with_a_generated_one(
    app_factory: AppFactory, bad: str
) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/health", headers={**_AUTH, "X-Request-ID": bad})
    assert response.headers["X-Request-ID"] != bad
    assert len(response.headers["X-Request-ID"]) == 32


def test_api_missing_request_id_is_generated_even_on_a_401(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/health")
    assert len(response.headers["X-Request-ID"]) == 32


# -- search -----------------------------------------------------------------------------------


def test_api_search_returns_the_contract_shape(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.post(
        "/v1/wiki/search", json={"query": "mercury planet", "limit": 3}, headers=_AUTH
    )
    body = response.json()
    assert response.status_code == 200
    assert set(body) == {"snapshot", "mode", "results"}
    assert set(body["results"][0]) == {
        "page_id",
        "revision_id",
        "title",
        "section",
        "snippet",
        "score",
        "url",
        "disambiguation",
    }
    assert body["results"][0]["url"] == "https://en.wikipedia.org/wiki/Mercury?oldid=51"


def test_api_search_limit_defaults_to_eight(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    articles = [make_article(n, f"Topic{n}") for n in range(1, 13)]
    served, client, settings = served_over(tmp_path, articles, clock=frozen_clock.monotonic)
    app = build_service(settings, served, client, state_reader=FakeStateStore().read, clock=_now)
    response = TestClient(app).post(
        "/v1/wiki/search", json={"query": "described article subject"}, headers=_AUTH
    )
    served.close()
    assert len(response.json()["results"]) == 8


@pytest.mark.parametrize(
    "body",
    [
        {"query": "x", "surprise": True},
        {"query": "x", "mode": "fuzzy"},
        {"query": "x", "mode": None},
        {"query": "x", "limit": 0},
        {"query": "x", "limit": 21},
        {"query": ""},
        {"query": "q" * 501},
        {"limit": 3},
    ],
)
def test_api_search_invalid_body_is_422_in_the_error_shape(
    app_factory: AppFactory, body: dict[str, Any]
) -> None:
    client, _ = app_factory()
    response = client.post("/v1/wiki/search", json=body, headers=_AUTH)
    assert response.status_code == 422
    assert set(response.json()) == {"error", "detail"}
    assert response.json()["error"] == "invalid_request"


def test_api_search_422_detail_never_repeats_the_query_text(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    secret = "my private medical question " * 30
    response = client.post("/v1/wiki/search", json={"query": secret}, headers=_AUTH)
    assert response.status_code == 422
    assert "private" not in response.text


def test_api_search_without_a_snapshot_is_503_not_ready(tmp_path: Path) -> None:
    client = _empty_app(make_config(tmp_path), {"status": "empty"})
    response = client.post("/v1/wiki/search", json={"query": "zeppelin"}, headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (503, "not_ready")


def test_api_search_when_qdrant_refuses_is_503_index_unavailable(tmp_path: Path) -> None:
    error = UnexpectedResponse(404, "Not Found", b"alias missing", {})  # type: ignore[arg-type]
    client = _stub_app(make_config(tmp_path), error)
    response = client.post("/v1/wiki/search", json={"query": "zeppelin"}, headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (503, "index_unavailable")


def test_api_search_unexpected_crash_is_a_json_500_with_the_request_id(tmp_path: Path) -> None:
    client = _stub_app(make_config(tmp_path), RuntimeError("boom"))
    response = client.post(
        "/v1/wiki/search", json={"query": "zeppelin"}, headers={**_AUTH, "X-Request-ID": "r-1"}
    )
    assert response.status_code == 500
    assert response.json()["error"] == "internal"
    assert response.headers["X-Request-ID"] == "r-1"
    assert "boom" not in response.text


def test_api_search_logs_the_query_length_and_never_the_query(
    app_factory: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client, _ = app_factory()
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        client.post(
            "/v1/wiki/search",
            json={"query": "zeppelin secretword"},
            headers={**_AUTH, "X-Request-ID": "req-77"},
        )
    assert "query_chars=19" in caplog.text
    assert "request=req-77" in caplog.text
    assert "secretword" not in caplog.text
    assert "mode=lexical" in caplog.text


# -- search modes -----------------------------------------------------------------------------

_SEARCH_RESULT_FIELDS = {
    "page_id",
    "revision_id",
    "title",
    "section",
    "snippet",
    "score",
    "url",
    "disambiguation",
}


@dataclass
class SemanticApp:
    """An app whose snapshot has a semantic index, and the fake server that embeds questions."""

    client: TestClient
    server: FakeEmbeddingServer
    served: ServedSnapshot
    qdrant: QdrantClient
    config: MirrorConfig
    clock: FrozenClock


@pytest.fixture
def semantic_app(tmp_path: Path, frozen_clock: FrozenClock) -> Iterator[SemanticApp]:
    """An app over `_articles` with a paired semantic index; its holder is closed afterwards."""
    server = FakeEmbeddingServer()
    served, qdrant, settings = served_over(
        tmp_path, _articles(), clock=frozen_clock.monotonic, semantic=server
    )
    health = ServiceHealth(settings, served, qdrant, state_reader=FakeStateStore().read, clock=_now)
    app = TestClient(create_app(settings, served, health))
    yield SemanticApp(app, server, served, qdrant, settings, frozen_clock)
    served.close()


def _search(app: SemanticApp | TestClient, **body: object) -> Any:
    """POST a search with the primary key."""
    client = app.client if isinstance(app, SemanticApp) else app
    return client.post("/v1/wiki/search", json=body, headers=_AUTH)


def test_api_search_without_a_mode_is_lexical(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    assert _search(client, query="mercury planet").json()["mode"] == "lexical"


@pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid"])
def test_api_search_every_mode_returns_the_same_shape_and_names_itself(
    semantic_app: SemanticApp, mode: str
) -> None:
    response = _search(semantic_app, query="mercury planet", mode=mode)
    body = response.json()
    assert response.status_code == 200
    assert (set(body), body["mode"]) == ({"snapshot", "mode", "results"}, mode)
    assert set(body["results"][0]) == _SEARCH_RESULT_FIELDS
    assert body["results"][0]["title"] == "Mercury"
    assert body["results"][0]["page_id"] == 5


def test_api_search_semantic_asks_the_embedding_server_and_lexical_does_not(
    semantic_app: SemanticApp,
) -> None:
    _search(semantic_app, query="mercury planet", mode="lexical")
    assert semantic_app.server.requests == []
    _search(semantic_app, query="mercury planet", mode="semantic")
    assert len(semantic_app.server.requests) == 1


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_api_search_semantic_mode_without_a_semantic_index_is_503_and_never_keyword_results(
    app_factory: AppFactory, mode: str
) -> None:
    client, _ = app_factory()
    response = _search(client, query="mercury planet", mode=mode)
    assert response.status_code == 503
    assert set(response.json()) == {"error", "detail"}
    assert response.json()["error"] == "semantic_unavailable"
    assert "no semantic index yet" in response.json()["detail"]


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_api_search_after_the_monthly_build_is_503_until_the_semantic_catch_up(
    semantic_app: SemanticApp, mode: str
) -> None:
    november = make_snapshot("2026-11-01")
    build_snapshot(semantic_app.config, semantic_app.qdrant, _articles("november"), november)
    semantic_app.clock.advance(ALIAS_RECHECK_SECONDS + 1)
    semantic = _search(semantic_app, query="mercury planet", mode=mode)
    lexical = _search(semantic_app, query="mercury planet")
    assert semantic.status_code == 503
    assert semantic.json()["error"] == "semantic_unavailable"
    assert "of snapshot 20261001" in semantic.json()["detail"]
    assert "of 20261101" in semantic.json()["detail"]
    assert (lexical.status_code, lexical.json()["snapshot"]) == (200, "2026-11-01")


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_api_search_embedding_server_failing_is_503_semantic_unavailable_with_its_reason(
    semantic_app: SemanticApp, mode: str
) -> None:
    semantic_app.server.reply = httpx.Response(500, text="the router's own error page")
    response = _search(semantic_app, query="mercury planet", mode=mode)
    assert response.status_code == 503
    assert response.json() == {
        "error": "semantic_unavailable",
        "detail": "the embedding server answered 500",
    }


def test_api_search_embedding_server_not_answering_is_503_naming_the_timeout(
    semantic_app: SemanticApp,
) -> None:
    semantic_app.server.reply = httpx.ReadTimeout("slow")
    response = _search(semantic_app, query="mercury planet", mode="semantic")
    assert response.status_code == 503
    assert "did not answer within" in response.json()["detail"]


def test_api_search_refused_embedding_key_is_503_without_the_key_or_the_query(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    key = "sk-sentinel-0123456789abcdef"
    server = FakeEmbeddingServer()
    server.reply = httpx.Response(401, text=f"bad key {key} for my private question")
    # The holder reads the key from its environment, as the service does from mirror.env.
    served, qdrant, settings = served_over(
        tmp_path,
        _articles(),
        clock=frozen_clock.monotonic,
        semantic=server,
        environ={"EMBEDDING_API_KEY": key},
    )
    health = ServiceHealth(settings, served, qdrant, state_reader=FakeStateStore().read, clock=_now)
    try:
        client = TestClient(create_app(settings, served, health))
        response = _search(client, query="my private question", mode="hybrid")
    finally:
        served.close()
    assert response.status_code == 503
    assert response.json()["error"] == "semantic_unavailable"
    assert key not in response.text
    assert "private" not in response.text


def test_api_search_embedding_failures_log_neither_the_key_nor_the_query(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    key = "sk-sentinel-0123456789abcdef"
    question = "my private question"
    # Every failure the fake server produces carries both in its own text, so a path that echoed
    # an exception or a body into a log line or a reply would show them.
    secret = f"{key} {question}"
    server = FakeEmbeddingServer()
    answering = server.transport
    gate, blocking, arrived = threading.Event(), threading.Event(), threading.Semaphore(0)

    def handler(request: httpx.Request) -> httpx.Response:
        if blocking.is_set():
            arrived.release()
            assert gate.wait(5), "the test never opened the gate"
        return answering.handle_request(request)  # type: ignore[return-value]

    server.transport = httpx.MockTransport(handler)
    served, qdrant, settings = served_over(
        tmp_path,
        _articles(),
        clock=frozen_clock.monotonic,
        semantic=server,
        environ={"EMBEDDING_API_KEY": key},
    )
    health = ServiceHealth(settings, served, qdrant, state_reader=FakeStateStore().read, clock=_now)
    app = create_app(settings, served, health)
    replies: list[httpx.Response] = []

    def ask() -> httpx.Response:
        reply = _search(TestClient(app), query=question, mode="hybrid")
        replies.append(reply)
        return reply

    try:
        # A lexical search first: the holder's first look pairs the semantic index and builds the
        # embedder, which turns the `httpx` logger down to WARNING.
        _search(TestClient(app), query=question)
        with (
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpx"),
            caplog.at_level(logging.DEBUG, logger="httpcore"),
        ):
            # busy: four searches held inside the embedding server, a fifth turned away.
            blocking.set()
            held = [threading.Thread(target=ask) for _ in range(4)]
            for thread in held:
                thread.start()
            try:
                for _ in held:
                    assert arrived.acquire(timeout=5)
                busy = ask()
            finally:
                blocking.clear()
                gate.set()
                for thread in held:
                    thread.join(5)
            server.reply = httpx.Response(401, text=secret)
            rejected = ask()
            server.reply = httpx.Response(200, text=secret)
            bad_reply = ask()
            server.reply = httpx.ConnectError(f"refused: {secret}")
            unreachable = [ask() for _ in range(3)]
            breaker_open = ask()
    finally:
        served.close()
    for reply in (busy, rejected, bad_reply, *unreachable, breaker_open):
        assert reply.status_code == 503
        assert reply.json()["error"] == "semantic_unavailable"
    assert "busy with other searches" in busy.json()["detail"]
    assert breaker_open.json()["detail"].startswith("the embedding server failed 3 times")
    # Each failure path logged its kind, so the checks below saw log lines from every one.
    for kind in ("busy", "rejected", "bad_reply", "unreachable", "breaker_open"):
        assert f"kind={kind}" in caplog.text
    assert key not in caplog.text
    assert question not in caplog.text
    assert not any(key in reply.text or question in reply.text for reply in replies)


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_api_search_forwards_the_request_id_to_the_embedding_server(
    semantic_app: SemanticApp, mode: str
) -> None:
    semantic_app.client.post(
        "/v1/wiki/search",
        json={"query": "mercury planet", "mode": mode},
        headers={**_AUTH, "X-Request-ID": "turn-42:a.b_c"},
    )
    (request,) = semantic_app.server.requests
    assert request.headers["x-request-id"] == "turn-42:a.b_c"


def test_api_search_replaced_request_id_is_the_one_forwarded_to_the_embedding_server(
    semantic_app: SemanticApp,
) -> None:
    response = semantic_app.client.post(
        "/v1/wiki/search",
        json={"query": "mercury planet", "mode": "semantic"},
        headers={**_AUTH, "X-Request-ID": "has space"},
    )
    (request,) = semantic_app.server.requests
    assert request.headers["x-request-id"] == response.headers["X-Request-ID"]
    assert request.headers["x-request-id"] != "has space"


def test_api_search_semantic_failure_is_logged_with_its_kind_and_never_the_query(
    semantic_app: SemanticApp, caplog: pytest.LogCaptureFixture
) -> None:
    semantic_app.server.reply = httpx.Response(403, text="no")
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.api"):
        _search(semantic_app, query="a very private question", mode="semantic")
    assert "kind=rejected" in caplog.text
    assert "mode=semantic" in caplog.text
    assert "private" not in caplog.text


def test_api_search_semantic_success_is_logged_with_its_mode_and_never_the_query(
    semantic_app: SemanticApp, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        _search(semantic_app, query="a very private question", mode="hybrid")
    assert "mode=hybrid" in caplog.text
    assert "query_chars=23" in caplog.text
    assert "private" not in caplog.text


def test_api_search_semantic_when_qdrant_refuses_is_503_index_unavailable_not_semantic(
    tmp_path: Path,
) -> None:
    error = UnexpectedResponse(404, "Not Found", b"collection missing", {})  # type: ignore[arg-type]
    client = _stub_app(make_config(tmp_path), error)
    response = _search(client, query="zeppelin", mode="semantic")
    assert (response.status_code, response.json()["error"]) == (503, "index_unavailable")


def test_api_search_semantic_unavailable_from_the_search_is_503_with_its_reason(
    tmp_path: Path,
) -> None:
    error = SemanticUnavailableError("the stand-in reason", "unpaired")
    client = _stub_app(make_config(tmp_path), error)
    response = _search(client, query="zeppelin", mode="semantic")
    assert response.status_code == 503
    assert response.json() == {"error": "semantic_unavailable", "detail": "the stand-in reason"}


def test_api_search_refused_as_busy_is_503_search_busy_and_warned_without_the_query(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    client = _stub_app(make_config(tmp_path), SearchBusyError())
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.api"):
        response = client.post(
            "/v1/wiki/search",
            json={"query": "a very private question"},
            headers={**_AUTH, "X-Request-ID": "r-1"},
        )
    assert response.status_code == 503
    assert response.json() == {
        "error": "search_busy",
        "detail": "too many searches are running just now; try again shortly",
    }
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "search_busy"]
    assert (record.levelname, record.component, record.request_id) == ("WARNING", "api", "r-1")  # type: ignore[attr-defined]
    assert "private" not in caplog.text


def test_api_search_when_qdrant_does_not_reply_in_time_is_503_index_unavailable(
    tmp_path: Path,
) -> None:
    error = ResponseHandlingException(httpx.ReadTimeout("timed out"))
    client = _stub_app(make_config(tmp_path), error)
    response = _search(client, query="zeppelin")
    assert (response.status_code, response.json()["error"]) == (503, "index_unavailable")


# -- article ----------------------------------------------------------------------------------


def test_api_article_by_page_id_returns_the_first_window(app_factory: AppFactory) -> None:
    client, _ = app_factory(max_read_chars=1000)
    body = client.get("/v1/wiki/article?page_id=3&offset=0", headers=_AUTH).json()
    assert body["title"] == "Zeppelin"
    assert (body["offset"], len(body["text"])) == (0, body["next_offset"])
    assert body["total_chars"] > 1000
    assert set(body) == {
        "page_id",
        "revision_id",
        "title",
        "snapshot",
        "revision_time",
        "url",
        "license",
        "offset",
        "next_offset",
        "total_chars",
        "text",
    }


def test_api_article_by_title_with_underscores_resolves(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/article?title=mercury", headers=_AUTH)
    assert response.json()["page_id"] == 5


def test_api_article_second_window_starts_at_the_next_offset(app_factory: AppFactory) -> None:
    client, _ = app_factory(max_read_chars=1000)
    first = client.get("/v1/wiki/article?page_id=3", headers=_AUTH).json()
    second = client.get(
        f"/v1/wiki/article?page_id=3&offset={first['next_offset']}", headers=_AUTH
    ).json()
    assert second["offset"] == first["next_offset"]


def test_api_article_unknown_page_is_404_not_found(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/v1/wiki/article?page_id=999", headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (404, "not_found")


@pytest.mark.parametrize(
    "query", ["", "?page_id=3&title=Zeppelin", "?page_id=abc", "?page_id=3&offset=-1", "?title="]
)
def test_api_article_bad_selector_is_422(app_factory: AppFactory, query: str) -> None:
    client, _ = app_factory()
    response = client.get(f"/v1/wiki/article{query}", headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (422, "invalid_request")


def test_api_article_without_a_snapshot_is_503_not_ready(tmp_path: Path) -> None:
    client = _empty_app(make_config(tmp_path))
    response = client.get("/v1/wiki/article?page_id=3", headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (503, "not_ready")


# -- following the alias ----------------------------------------------------------------------


def test_api_started_with_nothing_built_serves_the_first_build_without_a_new_app(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    app = TestClient(
        build_service(config, served, qdrant, state_reader=FakeStateStore().read, clock=_now)
    )
    search = {"query": "mercury planet"}
    assert app.post("/v1/wiki/search", json=search, headers=_AUTH).status_code == 503
    build_snapshot(config, qdrant, _articles("october"), make_snapshot("2026-10-01"))
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    after = app.post("/v1/wiki/search", json=search, headers=_AUTH)
    served.close()
    assert (after.status_code, after.json()["snapshot"]) == (200, "2026-10-01")


def test_api_alias_moving_to_a_new_snapshot_is_served_without_a_restart(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    build_snapshot(config, qdrant, _articles("october"), make_snapshot("2026-10-01"))
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    app = TestClient(
        build_service(config, served, qdrant, state_reader=FakeStateStore().read, clock=_now)
    )
    article = "/v1/wiki/article?title=Mercury"
    assert app.get(article, headers=_AUTH).json()["snapshot"] == "2026-10-01"
    build_snapshot(config, qdrant, _articles("november"), make_snapshot("2026-11-01"))
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    after = app.get(article, headers=_AUTH).json()
    served.close()
    assert (after["snapshot"], "november" in after["text"]) == ("2026-11-01", True)


def test_api_new_store_incomplete_keeps_serving_the_old_snapshot_and_health_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    build_snapshot(config, qdrant, _articles("october"), make_snapshot("2026-10-01"))
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    app = TestClient(
        build_service(config, served, qdrant, state_reader=FakeStateStore().read, clock=_now)
    )
    assert app.get("/v1/wiki/health", headers=_AUTH).json()["status"] == "ok"
    november = make_snapshot("2026-11-01")
    write_store(config, _articles("november"), november, finalize=False)
    index_without_store(config, qdrant, _articles("november"), november)
    frozen_clock.advance(ALIAS_RECHECK_SECONDS + 1)
    health = app.get("/v1/wiki/health", headers=_AUTH).json()
    article = app.get("/v1/wiki/article?title=Mercury", headers=_AUTH).json()
    served.close()
    assert (health["status"], health["snapshot"]) == ("degraded", "2026-10-01")
    assert article["snapshot"] == "2026-10-01"


# -- health -----------------------------------------------------------------------------------


def _health(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    state: FakeState,
    *,
    indexed: bool = True,
    client: QdrantClient | None = None,
) -> dict[str, Any]:
    """Run `ServiceHealth` over an (optionally) indexed real store and a given build state."""
    if indexed:
        served, qdrant, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    else:
        config = make_config(tmp_path)
        qdrant = memory_client()
        served = ServedSnapshot(config, client or qdrant, clock=frozen_clock.monotonic)
    reader = FakeStateStore(state).read
    health = ServiceHealth(config, served, client or qdrant, state_reader=reader, clock=_now)
    try:
        return health()
    finally:
        served.close()


def test_health_serving_snapshot_is_ok_with_counts_and_the_build_state(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving", snapshot_date="2026-10-01"))
    assert report["status"] == "ok"
    assert (report["snapshot"], report["articles"], report["collection"]) == (
        "2026-10-01",
        2,
        "wikipedia_lexical_20261001",
    )
    assert report["passages"] > 0
    assert report["build"]["phase"] == "serving"
    assert set(report) == {
        "status",
        "reasons",
        "semantic",
        "semantic_progress",
        "maintenance",
        "snapshot",
        "applied_snapshot",
        "articles",
        "passages",
        "collection",
        "build",
        "update",
        "search_modes",
    }


_UPDATE_RECORD = {
    "at": "2026-10-18T02:21:07-05:00",
    "from": "d127090abcde",
    "to": "e238101fghij",
    "outcome": "updated",
    "detail": "healthy at e238101",
    "unattended": True,
}


def _write_update_record(tmp_path: Path, content: str) -> None:
    """Leave `content` where `update.sh` leaves its record (config data_dir is tmp_path/data)."""
    path = tmp_path / "data" / "state" / "update.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_health_reports_the_last_update_from_the_updaters_file(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_update_record(tmp_path, json.dumps(_UPDATE_RECORD))
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert report["update"] == {**_UPDATE_RECORD, "deferred_since": None}


def test_health_without_an_update_record_reports_null(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert report["update"] is None


def test_health_with_a_garbage_update_record_reports_null_and_still_answers(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_update_record(tmp_path, "{not json")
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert report["update"] is None
    assert report["status"] == "ok"


def test_health_reports_the_applied_snapshot_the_collection_reflects(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert report["applied_snapshot"] == "20261001"


def test_health_nothing_served_reports_no_applied_snapshot(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(), indexed=False)
    assert report["applied_snapshot"] is None


def test_health_counts_the_new_store_when_the_applied_snapshot_moves_under_the_same_collection(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    health = ServiceHealth(config, served, client, state_reader=FakeStateStore().read, clock=_now)
    first = health()
    november = make_snapshot("2026-11-01")
    write_store(config, [*_articles(), make_article(7, "Venus")], november)
    state = config.data_dir / "state" / "index_lexical_20261001.json"
    moved = json.loads(state.read_text(encoding="utf-8"))
    moved["applied_snapshot"] = "20261101"
    state.write_text(json.dumps(moved), encoding="utf-8")
    second = health()  # health looks fresh each time, so it sees the move at once
    served.close()
    assert (first["collection"], second["collection"]) == ("wikipedia_lexical_20261001",) * 2
    assert (first["articles"], second["articles"]) == (2, 3)
    assert (first["applied_snapshot"], second["applied_snapshot"]) == ("20261001", "20261101")


def test_health_failed_build_while_serving_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="failed", error="parse: OSError"))
    assert report["status"] == "degraded"
    assert report["build"]["error"] == "parse: OSError"


def test_health_alias_ahead_of_every_store_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    build_snapshot(config, qdrant, _articles(), make_snapshot("2026-10-01"))
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        qdrant,
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    assert health()["status"] == "ok"
    index_without_store(config, qdrant, _articles(), make_snapshot("2026-11-01"))
    report = health()
    served.close()
    assert report["status"] == "degraded"


def test_health_download_running_with_nothing_indexed_is_building(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="downloading"), indexed=False)
    assert (report["status"], report["collection"], report["passages"]) == ("building", None, 0)


def test_health_nothing_indexed_and_no_build_is_empty(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    assert _health(tmp_path, frozen_clock, FakeState(), indexed=False)["status"] == "empty"


def test_health_qdrant_down_is_degraded_not_an_error(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    class Down:
        def get_aliases(self) -> Any:
            raise ConnectionError

    report = _health(
        tmp_path,
        frozen_clock,
        FakeState(phase="serving"),
        indexed=False,
        client=Down(),  # type: ignore[arg-type]
    )
    assert report["status"] == "degraded"


def test_health_unreadable_build_state_still_answers(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    def broken(data_dir: Path) -> Any:
        raise ValueError

    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    health = ServiceHealth(config, served, client, state_reader=broken, clock=_now)
    report = health()
    served.close()
    assert report["build"]["phase"] == "unknown"


def test_health_counts_the_articles_of_a_store_once(
    tmp_path: Path, frozen_clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    health = ServiceHealth(config, served, client, state_reader=FakeStateStore().read, clock=_now)
    health()
    with served.lease() as serving:
        assert serving is not None
        counted: list[int] = []
        real = serving.store.count
        monkeypatch.setattr(serving.store, "count", lambda: (counted.append(1), real())[1])
        health()
        health()
    served.close()
    assert counted == []


def test_api_health_route_returns_the_health_source_body(tmp_path: Path) -> None:
    client = _empty_app(make_config(tmp_path), {"status": "empty", "n": 1})
    assert client.get("/v1/wiki/health", headers=_AUTH).json() == {"status": "empty", "n": 1}


def test_build_service_without_a_snapshot_serves_not_ready_and_health(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    app = build_service(
        config,
        served,
        qdrant,
        state_reader=FakeStateStore(replace(FakeState(), phase="idle")).read,
        clock=_now,
    )
    client = TestClient(app)
    assert client.get("/v1/wiki/health", headers=_AUTH).json()["status"] == "empty"
    assert client.get("/v1/wiki/article?page_id=1", headers=_AUTH).status_code == 503


# -- a mirror that stops refreshing shows on health --------------------------------------------


class _Clock:
    """A settable UTC clock for the staleness tests."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _stale_health(
    tmp_path: Path, frozen_clock: FrozenClock, clock: _Clock, **kwargs: Any
) -> tuple[ServiceHealth, ServedSnapshot]:
    """A health source over the 2026-10-01 snapshot, reading `clock`."""
    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        client,
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=clock,
        **kwargs,
    )
    return health, served


def test_health_snapshot_older_than_the_limit_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    clock = _Clock(datetime(2026, 10, 1, tzinfo=UTC) + timedelta(days=STALE_AFTER_DAYS + 1))
    health, served = _stale_health(tmp_path, frozen_clock, clock)
    report = health()
    served.close()
    assert (report["status"], report["snapshot"]) == ("degraded", "2026-10-01")


def test_health_snapshot_exactly_at_the_limit_is_still_ok(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    clock = _Clock(datetime(2026, 10, 1, tzinfo=UTC) + timedelta(days=STALE_AFTER_DAYS))
    health, served = _stale_health(tmp_path, frozen_clock, clock)
    report = health()
    served.close()
    assert report["status"] == "ok"


def test_health_limit_is_the_one_it_was_given(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    clock = _Clock(datetime(2026, 10, 11, tzinfo=UTC))
    health, served = _stale_health(tmp_path, frozen_clock, clock, stale_after_days=5)
    report = health()
    served.close()
    assert report["status"] == "degraded"


def test_health_stale_snapshot_is_logged_once_and_again_when_it_is_fresh(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    clock = _Clock(datetime(2026, 12, 1, tzinfo=UTC))
    health, served = _stale_health(tmp_path, frozen_clock, clock)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(3)]
        clock.now = datetime(2026, 10, 5, tzinfo=UTC)
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["degraded", "degraded", "degraded", "ok"]
    assert caplog.text.count("past the 40-day limit") == 1
    assert "2026-10-01" in caplog.text
    assert caplog.text.count("fresh again") == 1


def test_health_snapshot_with_an_unreadable_date_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    # Eight digits, so it names a collection and a store, but it is not a calendar date.
    build_snapshot(config, qdrant, _articles(), make_snapshot("2026-13-45"))
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config, served, qdrant, state_reader=FakeStateStore(FakeState(phase="serving")).read
    )
    report = health()
    served.close()
    assert (report["status"], report["snapshot"]) == ("degraded", "2026-13-45")


def test_health_building_with_nothing_served_is_not_called_stale(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        qdrant,
        state_reader=FakeStateStore(FakeState(phase="downloading")).read,
        clock=_Clock(datetime(2030, 1, 1, tzinfo=UTC)),
    )
    report = health()
    served.close()
    assert report["status"] == "building"


def test_health_index_cut_by_another_chunker_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    state = config.data_dir / "state" / "index_lexical_20261001.json"
    recorded = json.loads(state.read_text(encoding="utf-8"))
    recorded["chunker"] = "v0:1/1"
    state.write_text(json.dumps(recorded), encoding="utf-8")
    health = ServiceHealth(
        config,
        served,
        client,
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    served.close()
    assert (report["status"], report["snapshot"]) == ("degraded", "2026-10-01")


# -- why health is degraded --------------------------------------------------------------------


def test_health_ok_has_no_reasons(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_failed_build_names_the_build_in_reasons(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="failed", error="parse: OSError"))
    assert report["reasons"] == ["the last build failed"]


def test_health_qdrant_down_names_qdrant_in_reasons(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    class Down:
        def get_aliases(self) -> Any:
            raise ConnectionError

    report = _health(
        tmp_path,
        frozen_clock,
        FakeState(phase="serving"),
        indexed=False,
        client=Down(),  # type: ignore[arg-type]
    )
    assert report["reasons"] == [
        "serving has a problem: Qdrant could not be asked where the alias points"
    ]


def test_health_qdrant_failing_to_count_names_qdrant_in_reasons(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)

    class CannotCount:
        def count(self, **_: Any) -> Any:
            raise ConnectionError

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    health = ServiceHealth(
        config,
        served,
        CannotCount(),  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    served.close()
    assert (report["status"], report["reasons"]) == ("degraded", ["Qdrant could not be asked"])


def test_health_serving_problem_is_in_reasons(tmp_path: Path, frozen_clock: FrozenClock) -> None:
    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    state = config.data_dir / "state" / "index_lexical_20261001.json"
    recorded = json.loads(state.read_text(encoding="utf-8"))
    recorded["chunker"] = "v0:1/1"
    state.write_text(json.dumps(recorded), encoding="utf-8")
    health = ServiceHealth(
        config,
        served,
        client,
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    served.close()
    assert len(report["reasons"]) == 1
    assert report["reasons"][0].startswith("serving has a problem:")


def test_health_alias_ahead_of_every_store_gives_the_store_problem_as_the_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    config = make_config(tmp_path)
    qdrant = memory_client()
    build_snapshot(config, qdrant, _articles(), make_snapshot("2026-10-01"))
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        qdrant,
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    health()
    index_without_store(config, qdrant, _articles(), make_snapshot("2026-11-01"))
    report = health()
    served.close()
    assert len(report["reasons"]) == 1
    assert report["reasons"][0].startswith("serving has a problem: the article store for snapshot")


def test_health_holder_not_serving_the_alias_without_a_problem_says_it_has_not_caught_up(
    tmp_path: Path,
) -> None:
    class Counts:
        def count(self, **_: Any) -> Any:
            return SimpleNamespace(count=3)

    health = ServiceHealth(
        make_config(tmp_path),
        StubServed(None, alias="wikipedia_lexical_20261101"),  # type: ignore[arg-type]
        Counts(),  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    assert report["reasons"] == ["the alias moved and serving has not caught up with it yet"]


def test_health_stale_snapshot_is_in_reasons_with_its_age(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    clock = _Clock(datetime(2026, 10, 1, tzinfo=UTC) + timedelta(days=STALE_AFTER_DAYS + 1))
    health, served = _stale_health(tmp_path, frozen_clock, clock)
    report = health()
    served.close()
    assert report["reasons"] == [
        f"the snapshot served is {STALE_AFTER_DAYS + 1} days old, "
        f"past the {STALE_AFTER_DAYS}-day limit"
    ]


# -- the semantic collection on health ---------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_SEMANTIC = "wikipedia_semantic_20261001"


def _qdrant_result(name: str) -> dict[str, Any]:
    """The `result` of a Qdrant reply recorded in `tests/fixtures/qdrant/`."""
    raw = json.loads((_FIXTURES / "qdrant" / name).read_text(encoding="utf-8"))["result"]
    assert isinstance(raw, dict)
    return raw


class _SemanticQdrant:
    """The in-memory client, except that aliases and collection info replay real Qdrant replies.

    The replies are the ones recorded in `tests/fixtures/qdrant/`, parsed into the client's own
    types, so the code under test reads what it would read from the server.
    """

    def __init__(
        self, real: QdrantClient, *, collection: str = "collection_semantic_yellow.json"
    ) -> None:
        self._real = real
        self._collection = collection
        #: Raised by both semantic calls when set.
        self.error: Exception | None = None
        #: Replaces the recorded `optimizer_status` when set.
        self.optimizer_status: Any = None

    def get_aliases(self) -> Any:
        if self.error is not None:
            raise self.error
        return models.CollectionsAliasesResponse.model_validate(_qdrant_result("aliases.json"))

    def get_collection(self, collection_name: str) -> Any:
        assert collection_name == _SEMANTIC
        raw = _qdrant_result(self._collection)
        if self.optimizer_status is not None:
            raw = {**raw, "optimizer_status": self.optimizer_status}
        return models.CollectionInfo.model_validate(raw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _semantic_health(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    *,
    stub: _SemanticQdrant | None = None,
    clock: Callable[[], datetime] = _now,
) -> dict[str, Any]:
    """Health over a real store, with Qdrant answering the semantic questions from fixtures."""
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        stub or _SemanticQdrant(real),  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=clock,
    )
    try:
        return health()
    finally:
        served.close()


def _embed_state(**changes: object) -> str:
    """An embedding run's state file in the form `embed` writes (all fields it reads)."""
    state: dict[str, object] = {
        "born": "20261001",
        "last_page_id": 99,
        "articles": 7,
        "passages": 41590915,
        "over_stride": 0,
        "empty": 0,
        "complete": True,
        "chunker": "v1:1/1",
        "model": "bge-m3",
        "dimensions": 1024,
        "text_form": "indexed_text/title+heading+text/v1",
        "applied_snapshot": "20261001",
    }
    return json.dumps({**state, **changes})


def _write_semantic_state(tmp_path: Path, content: str) -> None:
    """Leave `content` where the embedding run leaves its state for collection `_SEMANTIC`."""
    path = tmp_path / "data" / "state" / "index_semantic_20261001.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_health_semantic_reports_the_collection_the_alias_points_at(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_semantic_state(tmp_path, _embed_state())
    report = _semantic_health(tmp_path, frozen_clock)
    assert report["semantic"] == {
        "collection": _SEMANTIC,
        "status": "yellow",
        "optimizer_status": "ok",
        "points": 41590915,
        "indexed_vectors": 25855559,
        "segments": 85,
        "complete": True,
        # The real client here has no semantic alias of its own (the stub answers the lookup),
        # so the holder has found no index to pair with.
        "searchable_reason": (
            "there is no semantic index yet (the alias wikipedia_semantic does not exist; "
            "`wiki-mirror embed-now` builds it)"
        ),
    }


def test_health_semantic_grey_collection_is_reported_and_leaves_the_status_alone(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    stub = _SemanticQdrant(real, collection="collection_semantic_grey.json")
    health = ServiceHealth(
        config,
        served,
        stub,  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    served.close()
    assert report["semantic"]["status"] == "grey"
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_semantic_optimizer_error_is_reported_with_its_text(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    stub = _SemanticQdrant(real)
    stub.optimizer_status = {"error": "Service internal error: no space left"}
    health = ServiceHealth(
        config,
        served,
        stub,  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    served.close()
    assert report["semantic"]["optimizer_status"] == "error: Service internal error: no space left"


def test_health_without_a_semantic_alias_reports_semantic_null(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert report["semantic"] is None


def test_health_semantic_lookup_failing_reports_null_logs_and_still_answers(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    stub = _SemanticQdrant(real)
    health = ServiceHealth(
        config,
        served,
        stub,  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    stub.error = UnexpectedResponse(500, "boom", b"", None)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.api"):
        report = health()
    served.close()
    assert report["semantic"] is None
    assert report["status"] == "ok"
    assert "semantic collection could not be asked" in caplog.text


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (_embed_state(complete=True), True),
        (_embed_state(complete=False), False),
        (_embed_state(born="20250101"), False),
        (json.dumps({"complete": True}), False),
        (json.dumps([True]), False),
        ("{not json", False),
        (None, False),
    ],
)
def test_health_semantic_complete_follows_the_embedding_state_file(
    tmp_path: Path, frozen_clock: FrozenClock, content: str | None, expected: bool
) -> None:
    if content is not None:
        _write_semantic_state(tmp_path, content)
    report = _semantic_health(tmp_path, frozen_clock)
    assert report["semantic"]["complete"] is expected


# -- the search modes on health ----------------------------------------------------------------


def _health_body(app: SemanticApp) -> dict[str, Any]:
    """`GET /v1/wiki/health` of an app, as JSON."""
    body = app.client.get("/v1/wiki/health", headers=_AUTH).json()
    assert isinstance(body, dict)
    return body


def test_health_search_modes_without_a_semantic_index_is_lexical_only(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="serving"))
    assert report["search_modes"] == ["lexical"]


def test_health_search_modes_with_nothing_served_is_empty(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _health(tmp_path, frozen_clock, FakeState(phase="idle"), indexed=False)
    assert report["search_modes"] == []


def test_health_search_modes_with_a_paired_semantic_index_lists_all_three(
    semantic_app: SemanticApp,
) -> None:
    report = _health_body(semantic_app)
    assert report["search_modes"] == ["lexical", "semantic", "hybrid"]
    assert report["semantic"]["searchable_reason"] is None
    assert report["status"] == "ok"


def test_health_semantic_index_not_paired_is_not_degraded_and_says_why(
    semantic_app: SemanticApp,
) -> None:
    path = semantic_app.config.data_dir / "state" / "index_semantic_20261001.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**state, "complete": False}), encoding="utf-8")
    report = _health_body(semantic_app)
    assert report["search_modes"] == ["lexical"]
    assert "still being built" in report["semantic"]["searchable_reason"]
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_after_the_monthly_build_says_the_semantic_index_is_of_the_earlier_snapshot(
    semantic_app: SemanticApp,
) -> None:
    build_snapshot(
        semantic_app.config, semantic_app.qdrant, _articles("november"), make_snapshot("2026-11-01")
    )
    report = _health_body(semantic_app)
    assert report["search_modes"] == ["lexical"]
    assert "of snapshot 20261001" in report["semantic"]["searchable_reason"]


def test_health_never_calls_the_embedding_server(semantic_app: SemanticApp) -> None:
    _health_body(semantic_app)
    _health_body(semantic_app)
    assert semantic_app.server.requests == []


# -- the maintenance record on health ----------------------------------------------------------

_MAINTENANCE_FIXTURE = _FIXTURES / "maintenance" / "maintenance_after_crash.json"

#: The instant the fixture's record was written.
_RAN_AT = datetime(2026, 10, 23, 12, 30, 4, tzinfo=UTC)


def _stamp(moment: datetime) -> str:
    """A time as the maintenance record writes it."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_maintenance(tmp_path: Path, *, ran_at: datetime, **unit: object) -> dict[str, Any]:
    """Write the fixture record with a new `ran_at` and Qdrant-unit fields; return what it holds.

    The crash is moved three days before the run by default, so a test is about one cause unless
    it moves it itself.
    """
    record = json.loads(_MAINTENANCE_FIXTURE.read_text(encoding="utf-8"))
    record["ran_at"] = _stamp(ran_at)
    record["qdrant"]["last_crash_at"] = _stamp(ran_at - timedelta(days=3))
    record["qdrant"].update(unit)
    path = tmp_path / "data" / "state" / "maintenance.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return record  # type: ignore[no-any-return]


def _maintenance_health(tmp_path: Path, frozen_clock: FrozenClock, now: datetime) -> dict[str, Any]:
    """Health with the clock at `now`; the lexical snapshot (2026-10-01) is fresh then."""
    health, served = _stale_health(tmp_path, frozen_clock, _Clock(now))
    try:
        return health()
    finally:
        served.close()


def test_health_maintenance_is_the_record_the_job_left(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    written = _write_maintenance(tmp_path, ran_at=_RAN_AT)
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT + timedelta(minutes=5))
    assert report["maintenance"] == written
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_without_a_maintenance_record_reports_null_and_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert (report["maintenance"], report["status"], report["reasons"]) == (None, "ok", [])


def test_health_with_a_garbage_maintenance_record_reports_null_and_still_answers(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    path = tmp_path / "data" / "state" / "maintenance.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert (report["maintenance"], report["status"]) == (None, "ok")


def test_health_maintenance_record_older_than_the_limit_is_degraded_with_its_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    report = _maintenance_health(
        tmp_path, frozen_clock, _RAN_AT + timedelta(minutes=MAINTENANCE_STALE_MINUTES, seconds=1)
    )
    assert report["status"] == "degraded"
    assert len(report["reasons"]) == 1
    assert "maintenance job last ran at 2026-10-23T12:30:04Z" in report["reasons"][0]
    assert "stopped" in report["reasons"][0]


def test_health_maintenance_record_exactly_at_the_limit_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    report = _maintenance_health(
        tmp_path, frozen_clock, _RAN_AT + timedelta(minutes=MAINTENANCE_STALE_MINUTES)
    )
    assert report["status"] == "ok"


def test_health_maintenance_record_with_an_unreadable_time_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    record = _write_maintenance(tmp_path, ran_at=_RAN_AT)
    record["ran_at"] = "yesterday"
    (tmp_path / "data" / "state" / "maintenance.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["reasons"] == ["the maintenance job's last run time is unreadable"]


def test_health_qdrant_crash_within_a_day_is_degraded_with_its_time(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    crash = _RAN_AT - timedelta(hours=QDRANT_CRASH_REPORT_HOURS - 1)
    _write_maintenance(tmp_path, ran_at=_RAN_AT, last_crash_at=_stamp(crash))
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["status"] == "degraded"
    assert report["reasons"] == [f"Qdrant was restarted after a failure at {_stamp(crash)}"]


def test_health_qdrant_crash_older_than_a_day_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    crash = _RAN_AT - timedelta(hours=QDRANT_CRASH_REPORT_HOURS, seconds=1)
    _write_maintenance(tmp_path, ran_at=_RAN_AT, last_crash_at=_stamp(crash))
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["status"] == "ok"


def test_health_qdrant_that_never_crashed_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT, last_crash_at=None, restarts=0)
    assert _maintenance_health(tmp_path, frozen_clock, _RAN_AT)["status"] == "ok"


def test_health_qdrant_memory_over_ninety_percent_of_its_cap_is_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT, anon_bytes=91, memory_max_bytes=100)
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["status"] == "degraded"
    assert report["reasons"] == ["Qdrant holds 91% of its memory cap and is close to being killed"]


def test_health_qdrant_memory_at_ninety_percent_of_its_cap_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT, anon_bytes=90, memory_max_bytes=100)
    assert _maintenance_health(tmp_path, frozen_clock, _RAN_AT)["status"] == "ok"


@pytest.mark.parametrize(
    "unit",
    [
        {"anon_bytes": 10**12, "memory_max_bytes": None},
        {"anon_bytes": None, "memory_max_bytes": 100},
    ],
)
def test_health_qdrant_memory_with_an_unknown_figure_is_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock, unit: dict[str, int | None]
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT, **unit)
    assert _maintenance_health(tmp_path, frozen_clock, _RAN_AT)["status"] == "ok"


def test_health_maintenance_causes_add_to_the_existing_reasons(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT, anon_bytes=99, memory_max_bytes=100)
    served, client, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        client,
        state_reader=FakeStateStore(FakeState(phase="failed", error="x")).read,
        clock=_Clock(_RAN_AT),
    )
    report = health()
    served.close()
    assert report["reasons"][0] == "the last build failed"
    assert len(report["reasons"]) == 2


def _hold_semantic(tmp_path: Path, held: str | None) -> None:
    """Set (or clear) `held` on the semantic collection of the record already written."""
    path = tmp_path / "data" / "state" / "maintenance.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    for collection in record["collections"]:
        if collection["alias"] == "wikipedia_semantic":
            collection["held"] = held
    path.write_text(json.dumps(record), encoding="utf-8")


def test_health_a_held_collection_is_degraded_with_its_name_and_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    _hold_semantic(tmp_path, "Qdrant holds 95% of its memory cap")
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        "wikipedia_semantic_20261001 is held by the maintenance job: "
        "Qdrant holds 95% of its memory cap"
    ]


def test_health_a_hold_is_logged_once_and_again_when_it_lifts(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    _hold_semantic(tmp_path, "waiting")
    health, served = _stale_health(tmp_path, frozen_clock, _Clock(_RAN_AT))
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(2)]
        _hold_semantic(tmp_path, None)
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["degraded", "degraded", "ok"]
    assert caplog.text.count("is held by the maintenance job") == 1
    assert caplog.text.count("cause of degraded has cleared") == 1


def test_health_an_unreadable_qdrant_unit_is_degraded_with_its_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(
        tmp_path,
        ran_at=_RAN_AT,
        found=None,
        active=False,
        restarts=None,
        started_at=None,
        last_crash_at=None,
        anon_bytes=None,
        memory_max_bytes=None,
    )
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        "the maintenance job could not read Qdrant's unit, so crashes and memory are not watched"
    ]


def test_health_a_unit_systemd_says_is_not_installed_is_degraded_with_its_own_reason(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT, found=False, last_crash_at=None)
    report = _maintenance_health(tmp_path, frozen_clock, _RAN_AT)
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        "Qdrant's unit is not installed, so the maintenance job does not watch crashes and memory"
    ]


def test_health_failed_passage_count_logs_the_type_once_and_the_recovery_once(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    failing = [True]

    class Flaky:
        def count(self, **kwargs: Any) -> Any:
            if failing[0]:
                raise ConnectionError("SECRET-HOST refused")
            return real.count(**kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    health = ServiceHealth(
        config,
        served,
        Flaky(),  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        down = [health() for _ in range(3)]
        failing[0] = False
        up = health()
    served.close()
    assert all(report["reasons"] == ["Qdrant could not be asked"] for report in down)
    assert up["status"] == "ok"
    assert caplog.text.count("could not be asked (ConnectionError)") == 1
    assert caplog.text.count("Qdrant can be asked again") == 1
    assert "Traceback" not in caplog.text
    assert "SECRET-HOST" not in caplog.text


def test_health_a_second_poll_during_the_first_ones_bookkeeping_waits_and_logs_nothing_twice(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    # Deterministic: events hold the first poll inside its "cause raised" log line, with the
    # health lock taken, while the second poll starts. The second must wait for the lock and then
    # find the cause already raised, so the log line appears once and neither poll fails.
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    _hold_semantic(tmp_path, "waiting")
    health, served = _stale_health(tmp_path, frozen_clock, _Clock(_RAN_AT))
    entered = threading.Event()
    release = threading.Event()
    api_logger = logging.getLogger("wiki_mirror.api")
    real_warning = api_logger.warning

    def slow_warning(*args: Any, **kwargs: Any) -> None:
        entered.set()
        release.wait(timeout=10)
        real_warning(*args, **kwargs)

    results: list[str] = []
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        api_logger.warning = slow_warning  # type: ignore[method-assign]
        try:
            first = threading.Thread(target=lambda: results.append(health()["status"]))
            first.start()
            assert entered.wait(timeout=10)
            second = threading.Thread(target=lambda: results.append(health()["status"]))
            second.start()
            release.set()
            first.join(timeout=10)
            second.join(timeout=10)
        finally:
            del api_logger.warning
    served.close()
    assert results == ["degraded", "degraded"]
    assert caplog.text.count("is held by the maintenance job") == 1


def test_health_semantic_lookup_is_skipped_when_qdrant_already_failed_the_count(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    asked: list[str] = []

    class CannotCount:
        def count(self, **_: Any) -> Any:
            raise ConnectionError

        def get_aliases(self) -> Any:
            asked.append("get_aliases")
            return real.get_aliases()

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    health = ServiceHealth(
        config,
        served,
        CannotCount(),  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    report = health()
    served.close()
    assert report["semantic"] is None
    assert asked == []


def test_health_semantic_failure_log_names_only_the_exception_type_and_is_paired(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    served, real, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    stub = _SemanticQdrant(real)
    health = ServiceHealth(
        config,
        served,
        stub,  # type: ignore[arg-type]
        state_reader=FakeStateStore(FakeState(phase="serving")).read,
        clock=_now,
    )
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        stub.error = UnexpectedResponse(500, "SECRET-BODY", b"SECRET-BODY", None)  # type: ignore[arg-type]
        for _ in range(3):
            health()
        stub.error = None
        health()
    served.close()
    assert caplog.text.count("could not be asked (UnexpectedResponse)") == 1
    assert caplog.text.count("can be asked again") == 1
    assert "SECRET-BODY" not in caplog.text
    assert "Traceback" not in caplog.text


def test_health_a_maintenance_cause_is_logged_once_and_again_when_it_clears(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    clock = _Clock(_RAN_AT + timedelta(minutes=MAINTENANCE_STALE_MINUTES + 5))
    health, served = _stale_health(tmp_path, frozen_clock, clock)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(3)]
        _write_maintenance(tmp_path, ran_at=clock.now)  # the job ran again
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["degraded", "degraded", "degraded", "ok"]
    assert caplog.text.count("maintenance job last ran at") == 1
    assert caplog.text.count("maintenance cause of degraded has cleared") == 1


def test_health_a_stale_maintenance_record_does_not_hide_a_build_in_progress(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    config = make_config(tmp_path)
    qdrant = memory_client()
    served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    health = ServiceHealth(
        config,
        served,
        qdrant,
        state_reader=FakeStateStore(FakeState(phase="downloading")).read,
        clock=_Clock(_RAN_AT + timedelta(days=2)),
    )
    report = health()
    served.close()
    assert (report["status"], report["reasons"]) == ("building", [])


# -- the code update and a stalled build on health ---------------------------------------------

#: The health clock of these tests: 35 days after the 2026-10-01 snapshot, so it is fresh.
_ALERT_NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)

#: update.sh writes `at` and `deferred_since` in local time with an offset; so do the tests.
_LOCAL_ZONE = timezone(timedelta(hours=-5))

_HELD_REASON = "the last code update is held: a format change needs a person's decision"
_FAILED_REASON = "the last code update failed"
_ROLLED_BACK_REASON = "the last code update was rolled back"

_UPDATE_CAUSES = [
    ("held", "update_held", _HELD_REASON),
    ("failed", "update_failed", _FAILED_REASON),
    ("rolled_back", "update_rolled_back", _ROLLED_BACK_REASON),
]


def _local(moment: datetime) -> str:
    """A time as `date --iso-8601=seconds` writes it."""
    return moment.astimezone(_LOCAL_ZONE).isoformat(timespec="seconds")


def _write_outcome(tmp_path: Path, outcome: str, **fields: object) -> None:
    """Leave an update record with `outcome`; `fields` override or add (a None drops the field)."""
    record = {**_UPDATE_RECORD, "outcome": outcome, "detail": "SECRET-DETAIL", **fields}
    _write_update_record(
        tmp_path, json.dumps({key: value for key, value in record.items() if value is not None})
    )


def _alert_health(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    state: FakeState | None = None,
    *,
    indexed: bool = True,
) -> tuple[ServiceHealth, ServedSnapshot, FakeStateStore, _Clock]:
    """A health source at `_ALERT_NOW`, over the 2026-10-01 snapshot or over nothing.

    Returns:
        The source, the holder (the caller closes it), the build-state store (a test changes
        `store.state` to move the build on) and the settable clock.
    """
    if indexed:
        served, qdrant, config = served_over(tmp_path, _articles(), clock=frozen_clock.monotonic)
    else:
        config = make_config(tmp_path)
        qdrant = memory_client()
        served = ServedSnapshot(config, qdrant, clock=frozen_clock.monotonic)
    store = FakeStateStore(state or FakeState(phase="serving"))
    clock = _Clock(_ALERT_NOW)
    health = ServiceHealth(config, served, qdrant, state_reader=store.read, clock=clock)
    return health, served, store, clock


def _alert_report(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    state: FakeState | None = None,
    *,
    indexed: bool = True,
) -> dict[str, Any]:
    """One health report from `_alert_health`."""
    health, served, _, _ = _alert_health(tmp_path, frozen_clock, state, indexed=indexed)
    try:
        return health()
    finally:
        served.close()


@pytest.mark.parametrize(("outcome", "key", "reason"), _UPDATE_CAUSES)
def test_health_a_held_failed_or_rolled_back_update_is_degraded_with_its_fixed_reason(
    tmp_path: Path, frozen_clock: FrozenClock, outcome: str, key: str, reason: str
) -> None:
    del key
    _write_outcome(tmp_path, outcome)
    report = _alert_report(tmp_path, frozen_clock)
    assert report["status"] == "degraded"
    assert report["reasons"] == [reason]
    assert report["update"]["outcome"] == outcome
    assert "SECRET-DETAIL" not in json.dumps(report["reasons"])


@pytest.mark.parametrize(("outcome", "key", "reason"), _UPDATE_CAUSES)
def test_health_a_bad_update_clears_when_the_next_update_succeeds(
    tmp_path: Path, frozen_clock: FrozenClock, outcome: str, key: str, reason: str
) -> None:
    del key, reason
    health, served, _, _ = _alert_health(tmp_path, frozen_clock)
    _write_outcome(tmp_path, outcome)
    before = health()["status"]
    _write_outcome(tmp_path, "updated")
    after = health()
    served.close()
    assert (before, after["status"], after["reasons"]) == ("degraded", "ok", [])


@pytest.mark.parametrize("outcome", ["updated", "current"])
def test_health_an_update_that_went_through_is_ok(
    tmp_path: Path, frozen_clock: FrozenClock, outcome: str
) -> None:
    _write_outcome(tmp_path, outcome)
    assert _alert_report(tmp_path, frozen_clock)["status"] == "ok"


def test_health_a_deferral_past_the_limit_is_degraded_with_the_days_waited(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    since = _ALERT_NOW - timedelta(days=UPDATE_DEFERRED_DAYS, seconds=1)
    _write_outcome(tmp_path, "deferred", deferred_since=_local(since))
    report = _alert_report(tmp_path, frozen_clock)
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        f"code updates have waited {UPDATE_DEFERRED_DAYS} days for a running build or job"
    ]


def test_health_a_deferral_just_under_the_limit_is_ok(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    since = _ALERT_NOW - timedelta(days=UPDATE_DEFERRED_DAYS) + timedelta(seconds=1)
    _write_outcome(tmp_path, "deferred", deferred_since=_local(since))
    report = _alert_report(tmp_path, frozen_clock)
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_deferral_exactly_at_the_limit_is_ok(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    since = _ALERT_NOW - timedelta(days=UPDATE_DEFERRED_DAYS)
    _write_outcome(tmp_path, "deferred", deferred_since=_local(since))
    assert _alert_report(tmp_path, frozen_clock)["status"] == "ok"


def test_health_a_deferral_names_the_whole_days_it_has_waited(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    since = _ALERT_NOW - timedelta(days=6, hours=23)
    _write_outcome(tmp_path, "deferred", deferred_since=_local(since))
    reasons = _alert_report(tmp_path, frozen_clock)["reasons"]
    assert reasons == ["code updates have waited 6 days for a running build or job"]


@pytest.mark.parametrize(
    "since",
    [None, "", "yesterday", "2026-10-01T00:00:00", "2026-10-01", 20261001, ["2026-10-01"]],
    ids=["absent", "empty", "text", "no-offset", "date-only", "number", "list"],
)
def test_health_a_deferral_with_no_usable_start_raises_nothing(
    tmp_path: Path, frozen_clock: FrozenClock, since: object
) -> None:
    _write_outcome(tmp_path, "deferred", deferred_since=since)
    report = _alert_report(tmp_path, frozen_clock)
    assert (report["status"], report["reasons"]) == ("ok", [])
    assert report["update"]["outcome"] == "deferred"
    assert report["update"]["deferred_since"] is None


def test_health_an_old_start_of_deferrals_does_not_count_once_the_update_went_through(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    since = _ALERT_NOW - timedelta(days=30)
    _write_outcome(tmp_path, "updated", deferred_since=_local(since))
    assert _alert_report(tmp_path, frozen_clock)["status"] == "ok"


@pytest.mark.parametrize("phase", ["downloading", "parsing", "indexing"])
def test_health_a_build_silent_past_the_limit_is_degraded_with_the_hours(
    tmp_path: Path, frozen_clock: FrozenClock, phase: str
) -> None:
    stamp = _stamp(_ALERT_NOW - timedelta(hours=BUILD_STALLED_HOURS, seconds=1))
    report = _alert_report(tmp_path, frozen_clock, FakeState(phase=phase, updated_at=stamp))
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        f"the build has made no progress for {BUILD_STALLED_HOURS} hours"
    ]


def test_health_a_build_silent_for_longer_names_the_whole_hours(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    stamp = _stamp(_ALERT_NOW - timedelta(hours=30, minutes=59))
    state = FakeState(phase="indexing", updated_at=stamp)
    reasons = _alert_report(tmp_path, frozen_clock, state)["reasons"]
    assert reasons == ["the build has made no progress for 30 hours"]


def test_health_a_build_silent_just_under_the_limit_is_ok(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    stamp = _stamp(_ALERT_NOW - timedelta(hours=BUILD_STALLED_HOURS) + timedelta(seconds=1))
    report = _alert_report(tmp_path, frozen_clock, FakeState(phase="indexing", updated_at=stamp))
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_build_silent_exactly_at_the_limit_is_ok(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    stamp = _stamp(_ALERT_NOW - timedelta(hours=BUILD_STALLED_HOURS))
    state = FakeState(phase="parsing", updated_at=stamp)
    assert _alert_report(tmp_path, frozen_clock, state)["status"] == "ok"


@pytest.mark.parametrize("phase", ["idle", "serving"])
def test_health_a_finished_build_is_never_stalled_however_old_its_stamp(
    tmp_path: Path, frozen_clock: FrozenClock, phase: str
) -> None:
    stamp = _stamp(_ALERT_NOW - timedelta(days=20))
    report = _alert_report(tmp_path, frozen_clock, FakeState(phase=phase, updated_at=stamp))
    assert (report["status"], report["reasons"]) == ("ok", [])


@pytest.mark.parametrize(
    "stamp",
    ["", "garbage", "2026-11-04T00:00:00+00:00", "2026-11-04", "2026-11-04T00:00:00"],
    ids=["empty", "text", "iso-offset", "date-only", "no-zone"],
)
def test_health_a_running_build_with_an_unreadable_stamp_raises_nothing(
    tmp_path: Path, frozen_clock: FrozenClock, stamp: str
) -> None:
    state = FakeState(phase="indexing", updated_at=stamp)
    report = _alert_report(tmp_path, frozen_clock, state)
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_stalled_build_adds_to_the_other_reasons(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_outcome(tmp_path, "held")
    stamp = _stamp(_ALERT_NOW - timedelta(days=2))
    report = _alert_report(tmp_path, frozen_clock, FakeState(phase="indexing", updated_at=stamp))
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        _HELD_REASON,
        "the build has made no progress for 48 hours",
    ]


def test_health_a_first_build_that_has_stalled_is_still_building_not_degraded(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    _write_outcome(tmp_path, "failed")
    stamp = _stamp(_ALERT_NOW - timedelta(days=2))
    state = FakeState(phase="downloading", updated_at=stamp)
    report = _alert_report(tmp_path, frozen_clock, state, indexed=False)
    assert (report["status"], report["reasons"]) == ("building", [])


@pytest.mark.parametrize(("outcome", "key", "reason"), _UPDATE_CAUSES)
def test_health_an_update_cause_is_logged_once_and_again_when_it_clears(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    key: str,
    reason: str,
) -> None:
    health, served, _, _ = _alert_health(tmp_path, frozen_clock)
    _write_outcome(tmp_path, outcome)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(3)]
        _write_outcome(tmp_path, "updated")
        statuses.append(health()["status"])
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["degraded", "degraded", "degraded", "ok", "ok"]
    assert caplog.text.count(f"health: degraded: {reason}") == 1
    assert caplog.text.count(f"the {key} cause of degraded has cleared") == 1
    assert "SECRET-DETAIL" not in caplog.text


def test_health_a_long_deferral_is_logged_once_and_again_when_the_update_runs(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    health, served, _, _ = _alert_health(tmp_path, frozen_clock)
    since = _local(_ALERT_NOW - timedelta(days=5))
    _write_outcome(tmp_path, "deferred", deferred_since=since)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(3)]
        _write_outcome(tmp_path, "updated")
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["degraded", "degraded", "degraded", "ok"]
    assert caplog.text.count("health: degraded: code updates have waited 5 days") == 1
    assert caplog.text.count("the update_deferred cause of degraded has cleared") == 1


def test_health_a_stalled_build_is_logged_once_and_again_when_it_moves_on(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    stale = _stamp(_ALERT_NOW - timedelta(hours=BUILD_STALLED_HOURS + 1))
    health, served, store, _ = _alert_health(
        tmp_path, frozen_clock, FakeState(phase="indexing", updated_at=stale)
    )
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(3)]
        store.state = FakeState(phase="indexing", updated_at=_stamp(_ALERT_NOW))
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["degraded", "degraded", "degraded", "ok"]
    assert caplog.text.count("health: degraded: the build has made no progress for 13 hours") == 1
    assert caplog.text.count("the build_stalled cause of degraded has cleared") == 1


def test_health_causes_raised_while_building_are_logged_once_and_again_when_they_clear(
    tmp_path: Path, frozen_clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    _write_outcome(tmp_path, "held")
    state = FakeState(phase="downloading", updated_at=_stamp(_ALERT_NOW))
    health, served, _, _ = _alert_health(tmp_path, frozen_clock, state, indexed=False)
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        statuses = [health()["status"] for _ in range(2)]
        _write_outcome(tmp_path, "updated")
        statuses.append(health()["status"])
    served.close()
    assert statuses == ["building", "building", "building"]
    assert caplog.text.count(f"health: degraded: {_HELD_REASON}") == 1
    assert caplog.text.count("the update_held cause of degraded has cleared") == 1


# -- only HTTP is served ---------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/mcp", "/v1/wiki/health", "/anything"])
def test_api_websocket_is_closed_with_1008_even_with_a_valid_key(
    app_factory: AppFactory, path: str
) -> None:
    client, _ = app_factory()
    with (
        pytest.raises(WebSocketDisconnect) as raised,
        client.websocket_connect(path, headers=_AUTH),
    ):
        pytest.fail("a websocket must not be accepted")
    assert raised.value.code == 1008


def test_api_websocket_refusal_is_logged_with_its_scope_type(
    app_factory: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client, _ = app_factory()
    with (
        caplog.at_level(logging.WARNING, logger="wiki_mirror.api"),
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/mcp"),
    ):
        pytest.fail("a websocket must not be accepted")
    assert "refused a websocket connection" in caplog.text


@pytest.mark.asyncio
async def test_api_scope_type_it_does_not_know_is_dropped_without_reaching_a_route(
    app_factory: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client, _ = app_factory()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        raise AssertionError("an unknown scope has nothing to receive")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    with caplog.at_level(logging.WARNING, logger="wiki_mirror.api"):
        await client.app({"type": "future-protocol", "headers": []}, receive, send)  # type: ignore[arg-type]
    assert sent == []
    assert "refused a future-protocol connection" in caplog.text


def test_api_lifespan_still_runs_through_the_guard(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    with client as started:
        assert started.get("/v1/wiki/health", headers=_AUTH).status_code == 200


# -- page ids are bounded to what SQLite and Qdrant can hold ---------------------------------


def test_api_article_page_id_beyond_64_bits_is_422_not_a_500(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get(f"/v1/wiki/article?page_id={MAX_PAGE_ID + 1}", headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (422, "invalid_request")


def test_api_article_largest_page_id_is_a_plain_404(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get(f"/v1/wiki/article?page_id={MAX_PAGE_ID}", headers=_AUTH)
    assert (response.status_code, response.json()["error"]) == (404, "not_found")


# -- a semantic index left behind shows on health ----------------------------------------------

#: When the November build finished and the lexical alias moved (the build state's `updated_at`).
_NOVEMBER_SERVED_SINCE = datetime(2026, 11, 1, 2, 0, 0, tzinfo=UTC)


def _behind_report(
    tmp_path: Path,
    frozen_clock: FrozenClock,
    elapsed: timedelta,
    *,
    semantic: bool = True,
    caught_up: bool = False,
    semantic_complete: bool = True,
) -> dict[str, Any]:
    """Health of a box that served October with a semantic index, then built November.

    Args:
        tmp_path: The data directory's parent.
        frozen_clock: The holder's clock.
        elapsed: How long after the November build finished health is asked.
        semantic: Whether the box has a semantic index at all.
        caught_up: Whether the semantic index was brought up to November.
        semantic_complete: Whether the semantic index's state says its run completed.
    """
    server = FakeEmbeddingServer()
    served, qdrant, settings = served_over(
        tmp_path,
        _articles(),
        clock=frozen_clock.monotonic,
        semantic=server if semantic else None,
    )
    november = make_snapshot("2026-11-01")
    build_snapshot(settings, qdrant, _articles("november"), november)
    if semantic and caught_up:
        add_semantic_index(settings, qdrant, _articles("november"), november)
    if semantic and not semantic_complete:
        path = semantic_state_file(settings.data_dir, "20261001")
        state = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**state, "complete": False}), encoding="utf-8")
    stamped = _NOVEMBER_SERVED_SINCE.strftime("%Y-%m-%dT%H:%M:%SZ")
    health = ServiceHealth(
        settings,
        served,
        qdrant,
        state_reader=FakeStateStore(FakeState(phase="serving", updated_at=stamped)).read,
        clock=_Clock(_NOVEMBER_SERVED_SINCE + elapsed),
    )
    report = health()
    served.close()
    return report


def test_health_semantic_index_behind_for_over_the_limit_is_degraded_and_says_why(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _behind_report(
        tmp_path, frozen_clock, timedelta(days=SEMANTIC_BEHIND_DAYS, minutes=1)
    )
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        "the semantic index is of snapshot 20261001, behind the served 20261101 for "
        f"{SEMANTIC_BEHIND_DAYS} days; see wiki-mirror status and docs/OPERATIONS.md "
        "(the monthly catch-up)"
    ]


def test_health_semantic_index_behind_for_just_under_the_limit_is_ok(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _behind_report(
        tmp_path, frozen_clock, timedelta(days=SEMANTIC_BEHIND_DAYS) - timedelta(minutes=1)
    )
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_without_a_semantic_index_is_never_degraded_for_it(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _behind_report(tmp_path, frozen_clock, timedelta(days=10), semantic=False)
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_semantic_index_not_complete_is_never_degraded_for_being_behind(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _behind_report(
        tmp_path, frozen_clock, timedelta(days=10), semantic_complete=False
    )
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_semantic_index_current_is_ok_however_long_the_snapshot_has_served(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    report = _behind_report(tmp_path, frozen_clock, timedelta(days=10), caught_up=True)
    assert (report["status"], report["reasons"]) == ("ok", [])


# -- a collection that holds another number of points than its state says --------------------------
#
# Qdrant 1.12.4 gave deleted points back on a restart (2026-12-04) and nothing said so until the
# next catch-up refused at its base count. The maintenance job counts the served collections
# exactly and records each count with the number the state promised; health compares, and never
# counts itself.

_LEXICAL = "wikipedia_lexical_20261001"


@dataclass
class _DriftBox:
    """A box serving October with a semantic index, a fresh maintenance record, and its health."""

    health: ServiceHealth
    served: ServedSnapshot
    config: MirrorConfig
    #: The build state health reads; a test may change its phase.
    build: FakeStateStore
    #: The number of points each collection's state promises.
    lexical: int
    semantic: int

    def write_counts(self, *counts: dict[str, Any]) -> None:
        """Replace the record's counts with these (the fixture record is otherwise untouched)."""
        path = self.config.data_dir / "state" / "maintenance.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["counts"] = list(counts)
        path.write_text(json.dumps(record), encoding="utf-8")

    def change_semantic_state(self, **changes: object) -> None:
        """Change fields of the semantic collection's state, as a run in progress does."""
        path = semantic_state_file(self.config.data_dir, "20261001")
        state = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**state, **changes}), encoding="utf-8")

    def written(self, ago: timedelta) -> None:
        """Make the semantic state file's time `ago` before the health clock's (negative: after)."""
        path = semantic_state_file(self.config.data_dir, "20261001")
        stamp = (_RAN_AT + timedelta(minutes=5) - ago).timestamp()
        os.utime(path, (stamp, stamp))


def _count_entry(collection: str, exact: int, expected: int) -> dict[str, Any]:
    """A count as the maintenance record holds it, taken just before the record was written."""
    return {
        "collection": collection,
        "exact": exact,
        "expected": expected,
        "at": _stamp(_RAN_AT),
        "invocation_id": "eca45b0334914a06bc0c80efc9d8cb79",
    }


@pytest.fixture
def drift(tmp_path: Path, frozen_clock: FrozenClock) -> Iterator[_DriftBox]:
    """A drift box whose record holds no counts yet: October served, semantic index complete."""
    served, qdrant, settings = served_over(
        tmp_path, _articles(), clock=frozen_clock.monotonic, semantic=FakeEmbeddingServer()
    )
    _write_maintenance(tmp_path, ran_at=_RAN_AT)
    build = FakeStateStore(FakeState(phase="serving"))
    health = ServiceHealth(
        settings,
        served,
        qdrant,
        state_reader=build.read,
        clock=_Clock(_RAN_AT + timedelta(minutes=5)),
    )
    promised = {
        name: json.loads(path.read_text(encoding="utf-8"))["passages"]
        for name, path in (
            ("lexical", settings.data_dir / "state" / "index_lexical_20261001.json"),
            ("semantic", semantic_state_file(settings.data_dir, "20261001")),
        )
    }
    box = _DriftBox(health, served, settings, build, promised["lexical"], promised["semantic"])
    box.write_counts()
    try:
        yield box
    finally:
        served.close()


def test_health_a_semantic_collection_holding_more_than_its_state_says_is_degraded(
    drift: _DriftBox,
) -> None:
    held = drift.semantic + 3_771  # the live drift
    drift.write_counts(_count_entry(_SEMANTIC, held, drift.semantic))
    report = drift.health()
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        f"the semantic index holds {held:,} points but its state says {drift.semantic:,}; "
        "run wiki-mirror embed-now --repair (docs/OPERATIONS.md)"
    ]


def test_health_a_keyword_collection_holding_another_number_than_its_state_says_is_degraded(
    drift: _DriftBox,
) -> None:
    drift.write_counts(_count_entry(_LEXICAL, drift.lexical - 2, drift.lexical))
    report = drift.health()
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        f"the keyword index holds {drift.lexical - 2:,} points but its state says "
        f"{drift.lexical:,}; it was damaged since it was built (docs/OPERATIONS.md)"
    ]


def test_health_both_collections_drifting_give_two_reasons(drift: _DriftBox) -> None:
    drift.write_counts(
        _count_entry(_LEXICAL, drift.lexical + 1, drift.lexical),
        _count_entry(_SEMANTIC, drift.semantic - 1, drift.semantic),
    )
    report = drift.health()
    assert report["status"] == "degraded"
    assert len(report["reasons"]) == 2


def test_health_counts_that_equal_their_states_are_ok(drift: _DriftBox) -> None:
    drift.write_counts(
        _count_entry(_LEXICAL, drift.lexical, drift.lexical),
        _count_entry(_SEMANTIC, drift.semantic, drift.semantic),
    )
    report = drift.health()
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_record_with_no_counts_is_ok(drift: _DriftBox) -> None:
    assert (drift.health()["status"], drift.health()["reasons"]) == ("ok", [])


def test_health_without_a_maintenance_record_there_is_no_count_to_compare(
    drift: _DriftBox,
) -> None:
    (drift.config.data_dir / "state" / "maintenance.json").unlink()
    report = drift.health()
    assert (report["maintenance"], report["status"], report["reasons"]) == (None, "ok", [])


def test_health_a_count_taken_for_another_promise_is_ignored(drift: _DriftBox) -> None:
    # A catch-up or a repair finished since the count: the state's number moved, and a count made
    # against the old one says nothing (the job counts again within its next run).
    drift.write_counts(_count_entry(_SEMANTIC, drift.semantic + 5, drift.semantic - 100))
    report = drift.health()
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_count_of_a_collection_that_is_not_served_is_ignored(drift: _DriftBox) -> None:
    drift.write_counts(_count_entry("wikipedia_lexical_20260901", 1, 2))
    report = drift.health()
    assert (report["status"], report["reasons"]) == ("ok", [])


@pytest.mark.parametrize(
    "changes",
    [{"catchup_target": "20261101"}, {"repair_phase": "sweep"}, {"complete": False}],
    ids=["catch-up-pending", "repair-pending", "run-unfinished"],
)
def test_health_a_semantic_collection_a_run_is_changing_promises_nothing(
    drift: _DriftBox, changes: dict[str, object]
) -> None:
    drift.write_counts(_count_entry(_SEMANTIC, drift.semantic + 5, drift.semantic))
    drift.change_semantic_state(**changes)
    report = drift.health()
    assert not [reason for reason in report["reasons"] if "points but its state says" in reason]


def test_health_does_not_look_at_the_counts_while_a_build_runs(drift: _DriftBox) -> None:
    drift.write_counts(_count_entry(_LEXICAL, drift.lexical + 1, drift.lexical))
    drift.build.state = FakeState(phase="indexing", updated_at=_stamp(_RAN_AT))
    report = drift.health()
    assert not [reason for reason in report["reasons"] if "points but its state says" in reason]


def test_health_never_counts_points_itself(
    drift: _DriftBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("health asked Qdrant for a count")

    monkeypatch.setattr(QdrantClient, "count", refuse)
    drift.write_counts(_count_entry(_SEMANTIC, drift.semantic + 1, drift.semantic))
    assert drift.health()["status"] == "degraded"


def test_health_a_count_drift_is_logged_once_when_it_starts_and_once_when_it_clears(
    drift: _DriftBox, caplog: pytest.LogCaptureFixture
) -> None:
    drift.write_counts(_count_entry(_SEMANTIC, drift.semantic + 1, drift.semantic))
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        for _ in range(3):
            assert drift.health()["status"] == "degraded"
        drift.write_counts(_count_entry(_SEMANTIC, drift.semantic, drift.semantic))
        for _ in range(2):
            assert drift.health()["status"] == "ok"
    messages = [record.getMessage() for record in caplog.records]
    assert sum("the semantic index holds" in line for line in messages) == 1
    cleared = [line for line in messages if f"the count:{_SEMANTIC} cause of degraded" in line]
    assert len(cleared) == 1


def test_health_a_count_drift_reason_carries_numbers_and_a_command_only(drift: _DriftBox) -> None:
    drift.write_counts(_count_entry(_SEMANTIC, drift.semantic + 1, drift.semantic))
    [reason] = drift.health()["reasons"]
    assert reason.startswith("the semantic index holds ")
    assert "wikipedia_semantic_20261001" not in reason


# A pending repair promises no count, so the drift check cannot see the collection; a repair that
# nothing is carrying on (refused, killed) is its own cause, read from when its state was written.


def test_health_a_pending_repair_that_has_written_nothing_for_hours_is_degraded(
    drift: _DriftBox,
) -> None:
    drift.change_semantic_state(repair_phase="sweep")
    drift.written(timedelta(hours=REPAIR_STALLED_HOURS, seconds=1))
    # The drift is there and unseen: no count is promised while the repair is pending.
    drift.write_counts(_count_entry(_SEMANTIC, drift.semantic + 5, drift.semantic))
    report = drift.health()
    assert report["status"] == "degraded"
    assert report["reasons"] == [
        f"a repair of the semantic index was started and has written nothing for "
        f"{REPAIR_STALLED_HOURS} hours, and its point count is not checked until it finishes; "
        "run wiki-mirror embed-now --repair (docs/OPERATIONS.md)"
    ]


def test_health_a_pending_repair_that_wrote_within_the_limit_is_ok(drift: _DriftBox) -> None:
    drift.change_semantic_state(repair_phase="sweep")
    drift.written(timedelta(hours=REPAIR_STALLED_HOURS))
    report = drift.health()
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_state_written_after_the_clock_is_no_evidence_of_a_stalled_repair(
    drift: _DriftBox,
) -> None:
    drift.change_semantic_state(repair_phase="sweep")
    drift.written(timedelta(hours=-5))
    report = drift.health()
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_an_old_state_with_no_repair_pending_is_ok(drift: _DriftBox) -> None:
    drift.written(timedelta(days=30))
    report = drift.health()
    assert (report["status"], report["reasons"]) == ("ok", [])


def test_health_a_stalled_repair_is_logged_once_when_it_starts_and_once_when_it_clears(
    drift: _DriftBox, caplog: pytest.LogCaptureFixture
) -> None:
    drift.change_semantic_state(repair_phase="sweep")
    drift.written(timedelta(hours=REPAIR_STALLED_HOURS + 1))
    with caplog.at_level(logging.INFO, logger="wiki_mirror.api"):
        for _ in range(3):
            assert drift.health()["status"] == "degraded"
        drift.change_semantic_state(repair_phase="")
        for _ in range(2):
            assert drift.health()["status"] == "ok"
    messages = [record.getMessage() for record in caplog.records]
    assert sum("a repair of the semantic index was started" in line for line in messages) == 1
    assert sum("the repair_pending cause of degraded has cleared" in line for line in messages) == 1


# -- how far a long semantic run has got ----------------------------------------------------------
#
# A run publishes a small file (`progress`); health shows it only while the run's state says
# something is still pending, and it never changes the status.


def _publish(
    drift: _DriftBox,
    *,
    ago: timedelta = timedelta(minutes=1),
    done: int = 624,
    total: int = 1000,
    collection: str = _SEMANTIC,
) -> None:
    """Leave a catch-up's progress record written `ago` before the health clock's time."""
    moment = _RAN_AT + timedelta(minutes=5) - ago
    ProgressPublisher(
        drift.config.data_dir,
        collection,
        "catch-up-apply",
        "pages",
        wall_clock=moment.timestamp,
    ).publish(done, total, 90.6)


def test_health_without_a_progress_record_reports_semantic_progress_null(
    drift: _DriftBox,
) -> None:
    drift.change_semantic_state(catchup_target="20261101")
    assert drift.health()["semantic_progress"] is None


@pytest.mark.parametrize(
    "changes",
    [{"catchup_target": "20261101"}, {"repair_phase": "sweep"}, {"complete": False}],
    ids=["catch-up-pending", "repair-pending", "run-unfinished"],
)
def test_health_progress_of_a_pending_run_is_reported(
    drift: _DriftBox, changes: dict[str, object]
) -> None:
    drift.change_semantic_state(**changes)
    drift.written(timedelta(minutes=1))
    _publish(drift)
    assert drift.health()["semantic_progress"] == {
        "collection": _SEMANTIC,
        "activity": "catch-up-apply",
        "done": 624,
        "total": 1000,
        "unit": "pages",
        "percent": 62.4,
        "updated_at": _stamp(_RAN_AT + timedelta(minutes=4)),
        "stalled": False,
        "eta_seconds": 91,
    }


def test_health_progress_left_behind_by_a_completed_run_is_null(drift: _DriftBox) -> None:
    _publish(drift)
    assert drift.health()["semantic_progress"] is None


def test_health_progress_of_a_collection_with_no_readable_state_is_null(
    drift: _DriftBox,
) -> None:
    drift.change_semantic_state(complete=False)
    _publish(drift, collection="wikipedia_semantic_20250101")
    assert drift.health()["semantic_progress"] is None


@pytest.mark.parametrize(
    ("ago", "stalled", "eta"),
    [
        (timedelta(minutes=PROGRESS_STALLED_MINUTES, seconds=1), True, None),
        (timedelta(minutes=PROGRESS_STALLED_MINUTES), False, 91),
        (timedelta(hours=-5), False, 91),
    ],
    ids=["past-the-limit", "at-the-limit", "after-the-clock"],
)
def test_health_progress_is_stalled_only_when_older_than_the_limit(
    drift: _DriftBox, ago: timedelta, stalled: bool, eta: int | None
) -> None:
    drift.change_semantic_state(complete=False)
    _publish(drift, ago=ago)
    progress = drift.health()["semantic_progress"]
    assert (progress["stalled"], progress["eta_seconds"]) == (stalled, eta)


@pytest.mark.parametrize(
    ("done", "total", "percent"),
    [(5, 0, 0.0), (1001, 1000, 100.0), (10**400, 1, 100.0)],
    ids=["nothing-to-do", "over", "far-over"],
)
def test_health_progress_percent_stays_within_its_range(
    drift: _DriftBox, done: int, total: int, percent: float
) -> None:
    drift.change_semantic_state(complete=False)
    _publish(drift, done=done, total=total)
    assert drift.health()["semantic_progress"]["percent"] == percent


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps(
            {
                "collection": _SEMANTIC,
                "activity": "embed",
                "done": 1,
                "total": 2,
                "unit": "articles",
                "eta_seconds": None,
                "updated_at": 1e20,
            }
        ),
    ],
    ids=["not-json", "impossible-time"],
)
def test_health_a_damaged_progress_record_is_null_and_health_still_answers(
    drift: _DriftBox, content: str
) -> None:
    drift.change_semantic_state(complete=False)
    progress_file(drift.config.data_dir).write_text(content, encoding="utf-8")
    report = drift.health()
    assert (report["semantic_progress"], report["status"]) == (None, "ok")


def test_health_progress_record_leaves_status_and_reasons_alone(drift: _DriftBox) -> None:
    drift.change_semantic_state(repair_phase="sweep")
    drift.written(timedelta(hours=REPAIR_STALLED_HOURS + 1))
    before = drift.health()
    _publish(drift, ago=timedelta(hours=1))
    after = drift.health()
    assert after["semantic_progress"]["stalled"] is True
    assert (after["status"], after["reasons"]) == (before["status"], before["reasons"])


# -- the guard and the reader's cookie --------------------------------------------------------

def _add_probe(client: TestClient) -> None:
    """Routes under `/reader/`: one answers with the client the guard set, one always raises."""

    def probe(request: Request) -> dict[str, str]:
        return {"client": request.state.client}

    def crash() -> None:
        raise RuntimeError("the probe failed")

    client.app.add_api_route("/reader/probe", probe, methods=["GET", "HEAD", "POST", "PUT"])  # type: ignore[attr-defined]
    client.app.add_api_route("/reader/crash", crash, methods=["GET"])  # type: ignore[attr-defined]
    # To the front: the reader's own routes end with a catch-all for unknown reader addresses,
    # which would otherwise answer for the two probes.
    routes = client.app.router.routes  # type: ignore[attr-defined]
    routes[:0] = [routes.pop(), routes.pop()]


@dataclass
class _ReaderApp:
    """An app with the probe routes and a listed client, `browser`, that may sign a browser in."""

    client: TestClient
    key: str

    @property
    def cookie(self) -> dict[str, str]:
        """The header a signed-in browser sends."""
        return {"Cookie": f"wm_reader={self.key}"}


@pytest.fixture
def reader_app(app_factory: AppFactory, tmp_path: Path) -> _ReaderApp:
    path = tmp_path / "clients.json"
    key = add_client(path, "browser")
    client, _ = app_factory(clients_file=path)
    _add_probe(client)
    return _ReaderApp(client, key)


def _reader_client(app_factory: AppFactory) -> TestClient:
    """An app over the test articles with the probe route."""
    client, _ = app_factory()
    _add_probe(client)
    return client


def test_api_reader_get_without_a_key_is_redirected_to_sign_in_with_next(
    app_factory: AppFactory,
) -> None:
    response = _reader_client(app_factory).get("/reader/probe", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["Location"] == "/reader/sign-in?next=%2Freader%2Fprobe"
    assert response.headers["Cache-Control"] == "no-store"


def test_api_reader_redirect_next_keeps_the_query_string_percent_encoded(
    app_factory: AppFactory,
) -> None:
    response = _reader_client(app_factory).get(
        "/reader/probe?q=a+b&mode=hybrid", follow_redirects=False
    )
    assert response.headers["Location"] == (
        "/reader/sign-in?next=%2Freader%2Fprobe%3Fq%3Da%2Bb%26mode%3Dhybrid"
    )


def test_api_reader_redirect_next_re_encodes_a_path_the_server_decoded(
    app_factory: AppFactory,
) -> None:
    response = _reader_client(app_factory).get(
        "/reader/wiki/C%23%20%3F%25", follow_redirects=False
    )
    query = parse_qs(urlsplit(response.headers["Location"]).query)
    assert query["next"] == ["/reader/wiki/C%23%20%3F%25"]


@pytest.mark.parametrize("path", ["/reader", "/reader//evil.example", "/reader/a%5Cb/%2e%2e/c"])
def test_api_reader_redirect_leaves_next_out_when_it_is_not_a_safe_location(
    app_factory: AppFactory, path: str
) -> None:
    response = _reader_client(app_factory).get(path, follow_redirects=False)
    assert (response.status_code, response.headers["Location"]) == (303, "/reader/sign-in")


def test_api_reader_head_without_a_key_is_redirected_to_sign_in(app_factory: AppFactory) -> None:
    response = _reader_client(app_factory).head("/reader/probe", follow_redirects=False)
    assert response.status_code == 303


def test_api_reader_redirect_is_logged_without_the_path_or_query(
    app_factory: AppFactory, caplog: pytest.LogCaptureFixture
) -> None:
    client = _reader_client(app_factory)
    with caplog.at_level(logging.DEBUG, logger="wiki_mirror"):
        client.get("/reader/wiki/Zeppelin?q=private-question", follow_redirects=False)
    # The test client's own log line holds the URL, so only the service's records are read.
    records = [record for record in caplog.records if record.name.startswith("wiki_mirror")]
    assert [getattr(record, "event", None) for record in records] == ["reader_sign_in_required"]
    logged = f"{records[0].getMessage()} {vars(records[0])}"
    assert "Zeppelin" not in logged
    assert "private-question" not in logged


@pytest.mark.parametrize("method", ["post", "put"])
def test_api_reader_write_without_a_key_is_the_json_401(
    app_factory: AppFactory, method: str
) -> None:
    response = _reader_client(app_factory).request(method, "/reader/probe", follow_redirects=False)
    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized", "detail": "invalid service token"}
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "Location" not in response.headers


def test_api_valid_cookie_reaches_a_reader_route_as_its_client(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    key = add_client(tmp_path / "clients.json", "browser")
    client, _, served = _keyed_app(tmp_path, frozen_clock)
    _add_probe(client)
    response = client.get("/reader/probe", headers={"Cookie": f"other=1; wm_reader={key}"})
    served.close()
    assert (response.status_code, response.json()) == (200, {"client": "browser"})


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/v1/wiki/search"),
        ("get", "/v1/wiki/article?page_id=3"),
        ("get", "/v1/wiki/health"),
        ("get", "/v1/wiki/nothing-here"),
        ("post", "/mcp"),
        ("get", "/mcp"),
    ],
)
def test_api_valid_cookie_is_refused_outside_the_reader(
    reader_app: _ReaderApp, method: str, path: str
) -> None:
    body = {"query": "zeppelin"} if method == "post" else None
    response = reader_app.client.request(
        method, path, json=body, headers=reader_app.cookie, follow_redirects=False
    )
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_api_primary_key_still_works_as_a_bearer_header_on_a_reader_route(
    app_factory: AppFactory,
) -> None:
    response = _reader_client(app_factory).get("/reader/probe", headers=_AUTH)
    assert (response.status_code, response.json()) == (200, {"client": "primary"})


def test_api_valid_cookie_counts_on_a_reader_route_when_the_bearer_header_is_wrong(
    reader_app: _ReaderApp,
) -> None:
    headers = {**reader_app.cookie, "Authorization": "Bearer " + "x" * 40}
    response = reader_app.client.get("/reader/probe", headers=headers)
    assert (response.status_code, response.json()) == (200, {"client": "browser"})


@pytest.mark.parametrize(
    "path", ["/readerx", "/reader.json", "/reader-x/probe", "/v1/reader/probe", "/Reader/probe"]
)
@pytest.mark.parametrize("signed_in", [False, True], ids=["no-key", "cookie"])
def test_api_path_that_only_looks_like_the_reader_is_401_without_a_redirect(
    reader_app: _ReaderApp, path: str, signed_in: bool
) -> None:
    headers = reader_app.cookie if signed_in else {}
    response = reader_app.client.get(path, headers=headers, follow_redirects=False)
    assert response.status_code == 401
    assert "Location" not in response.headers


def test_api_revoked_key_cookie_is_sent_to_sign_in_without_restarting(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    path = tmp_path / "clients.json"
    key = add_client(path, "browser")
    client, _, served = _keyed_app(tmp_path, frozen_clock)
    _add_probe(client)
    headers = {"Cookie": f"wm_reader={key}"}
    assert client.get("/reader/probe", headers=headers).status_code == 200
    revoke_client(path, "browser")
    frozen_clock.advance(RECHECK_SECONDS + 1)
    after = client.get("/reader/probe", headers=headers, follow_redirects=False)
    served.close()
    assert after.status_code == 303
    assert after.headers["Location"].startswith("/reader/sign-in")


@pytest.mark.parametrize("path", ["/reader/sign-in", "/reader/static/x.css"])
def test_api_sign_in_page_and_static_files_need_no_key(app_factory: AppFactory, path: str) -> None:
    client, _ = app_factory()
    response = client.get(path, follow_redirects=False)
    assert response.status_code not in (303, 401)


@pytest.mark.parametrize(
    "path",
    [
        "/reader/",
        "/reader/nothing-here",
        "/reader/sign-in/more",
        "/reader/static",
    ],
)
def test_api_other_reader_path_without_a_key_is_sent_to_sign_in(
    app_factory: AppFactory, path: str
) -> None:
    response = _reader_client(app_factory).get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["Location"].startswith("/reader/sign-in")


def test_api_keyless_static_prefix_does_not_cover_a_dot_dot_path(app_factory: AppFactory) -> None:
    client, _ = app_factory()
    response = client.get("/reader/static/%2e%2e/probe", follow_redirects=False)
    # No `next`: the `..` reached the guard as sent (a client that resolved it would have one).
    assert (response.status_code, response.headers["Location"]) == (303, "/reader/sign-in")


def test_guard_public_reader_path_without_a_key_is_let_through_as_nobody(tmp_path: Path) -> None:
    async def echo(scope: Scope, receive: Receive, send: Send) -> None:
        await PlainTextResponse(scope["state"]["client"])(scope, receive, send)

    keys = ClientKeys(tmp_path / "clients.json", API_KEY)
    response = TestClient(_Guard(echo, keys)).get("/reader/static/reader.css")
    assert (response.status_code, response.text) == (200, "-")


@pytest.mark.parametrize(("method", "status"), [("get", 303), ("post", 401)])
def test_api_reader_refusal_carries_the_request_id(
    app_factory: AppFactory, method: str, status: int
) -> None:
    response = _reader_client(app_factory).request(
        method, "/reader/probe", headers={"X-Request-ID": "req-reader"}, follow_redirects=False
    )
    assert (response.status_code, response.headers["X-Request-ID"]) == (status, "req-reader")


def test_api_cookie_is_refused_when_a_root_path_could_remap_a_reader_path(
    reader_app: _ReaderApp,
) -> None:
    remapped = TestClient(reader_app.client.app, root_path="/reader")
    path = "/reader/v1/wiki/health"
    # The bearer request shows the remap is real: the router serves the health route there.
    assert remapped.get(path, headers=_AUTH).status_code == 200
    response = remapped.get(path, headers=reader_app.cookie, follow_redirects=False)
    assert response.status_code == 401


def test_api_keyless_path_under_a_root_path_named_for_the_static_files_is_401(
    app_factory: AppFactory,
) -> None:
    client, _ = app_factory()
    remapped = TestClient(client.app, root_path="/reader/static")
    path = "/reader/static/v1/wiki/health"
    assert remapped.get(path, headers=_AUTH).status_code == 200
    assert remapped.get(path, follow_redirects=False).status_code == 401


@pytest.mark.parametrize(
    ("path", "status"),
    [
        # Still reader paths to the router, which resolves no `..`: no route there.
        ("/reader/%2e%2e/v1/wiki/health", 404),
        ("/reader/static/%2e%2e/%2e%2e/v1/wiki/health", 404),
        # Not a reader path at all, so the cookie is not read.
        ("http://testserver//v1/wiki/health", 401),
    ],
)
def test_api_cookie_never_reaches_the_health_route_by_a_reshaped_path(
    reader_app: _ReaderApp, path: str, status: int
) -> None:
    response = reader_app.client.get(path, headers=reader_app.cookie, follow_redirects=False)
    assert response.status_code == status
    # Either the service's JSON error or one of the reader's own 404s; never the health report.
    if response.headers["content-type"].startswith("application/json"):
        assert set(response.json()) == {"error", "detail"}
    else:
        assert response.text == "Not found" or "Page not found" in response.text
    # The path arrived as written: a client that had resolved it would get health here.
    assert reader_app.client.get(path, headers=_AUTH).status_code == 404


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "http://testserver:8001",
        "http://testserver.evil.example",
        "null",
        "http://[",
        "",
    ],
)
@pytest.mark.parametrize("path", ["/reader/sign-in", "/reader/sign-out", "/reader/probe"])
def test_api_cross_site_post_to_the_reader_is_403_and_sets_no_cookie(
    reader_app: _ReaderApp, path: str, origin: str
) -> None:
    headers = {**reader_app.cookie, "Origin": origin}
    response = reader_app.client.post(
        path, data={"key": reader_app.key}, headers=headers, follow_redirects=False
    )
    assert response.status_code == 403
    assert response.json() == {"error": "forbidden", "detail": "cross-site request"}
    assert "Set-Cookie" not in response.headers


@pytest.mark.parametrize("origin", [None, "http://testserver", "http://TestServer"])
@pytest.mark.parametrize(
    ("path", "status"),
    [("/reader/sign-in", 303), ("/reader/sign-out", 303), ("/reader/probe", 200)],
)
def test_api_same_origin_or_originless_post_to_the_reader_passes(
    reader_app: _ReaderApp, path: str, status: int, origin: str | None
) -> None:
    headers = reader_app.cookie if origin is None else {**reader_app.cookie, "Origin": origin}
    response = reader_app.client.post(
        path, data={"key": reader_app.key}, headers=headers, follow_redirects=False
    )
    assert response.status_code == status


@pytest.mark.parametrize("headers", [{}, _AUTH], ids=["no-key", "bearer"])
def test_api_cross_site_write_is_refused_before_any_key_is_looked_at(
    reader_app: _ReaderApp, headers: dict[str, str]
) -> None:
    response = reader_app.client.put(
        "/reader/probe", headers={**headers, "Origin": "http://evil.example"}
    )
    assert response.status_code == 403


def test_api_cross_site_get_of_the_reader_is_unaffected(reader_app: _ReaderApp) -> None:
    headers = {**reader_app.cookie, "Origin": "http://evil.example"}
    assert reader_app.client.get("/reader/probe", headers=headers).status_code == 200


def test_api_origin_is_not_checked_outside_the_reader(reader_app: _ReaderApp) -> None:
    response = reader_app.client.post(
        "/v1/wiki/search",
        json={"query": "zeppelin"},
        headers={**_AUTH, "Origin": "http://evil.example"},
    )
    assert response.status_code == 200


def test_api_cross_site_refusal_is_logged_with_the_request_id_only(
    reader_app: _ReaderApp, caplog: pytest.LogCaptureFixture
) -> None:
    headers = {**reader_app.cookie, "Origin": "http://evil.example", "X-Request-ID": "req-x"}
    with caplog.at_level(logging.DEBUG, logger="wiki_mirror"):
        reader_app.client.post("/reader/probe", headers=headers)
    records = [record for record in caplog.records if record.name.startswith("wiki_mirror")]
    assert [(r.levelno, getattr(r, "event", None), r.getMessage()) for r in records] == [
        (logging.WARNING, "reader_cross_site_refused", "cross-site request refused request=req-x")
    ]
    assert "evil.example" not in str(vars(records[0]))


@pytest.mark.parametrize(
    ("path", "status", "event"),
    [("/reader/probe", 200, None), ("/reader/crash", 500, "error")],
)
def test_api_cookie_values_reach_no_log_record(
    reader_app: _ReaderApp,
    caplog: pytest.LogCaptureFixture,
    path: str,
    status: int,
    event: str | None,
) -> None:
    rejected = "rejected-" + "r" * 40
    both = {"Cookie": f"wm_reader={rejected}; wm_reader={reader_app.key}"}
    with caplog.at_level(logging.DEBUG):
        response = reader_app.client.get(path, headers=both)
        reader_app.client.get(
            path, headers={"Cookie": f"wm_reader={rejected}"}, follow_redirects=False
        )
    assert response.status_code == status
    # The crash really was logged, traceback and all, so there was something to leak into.
    assert event is None or any(getattr(r, "event", None) == event for r in caplog.records)
    logged = caplog.text + "".join(str(vars(record)) for record in caplog.records)
    assert rejected not in logged
    assert reader_app.key not in logged


@pytest.mark.parametrize(("shadowing", "status"), [(1, 200), (3, 200), (4, 303)])
def test_api_shadowing_cookie_does_not_lock_the_reader_up_to_the_cap(
    reader_app: _ReaderApp, shadowing: int, status: int
) -> None:
    pairs = [f"wm_reader=bad{n}" for n in range(shadowing)] + [f"wm_reader={reader_app.key}"]
    response = reader_app.client.get(
        "/reader/probe", headers={"Cookie": "; ".join(pairs)}, follow_redirects=False
    )
    assert response.status_code == status


@pytest.mark.parametrize(("method", "status"), [("get", 303), ("post", 401)])
def test_api_primary_key_in_a_cookie_counts_as_signed_out(
    reader_app: _ReaderApp, method: str, status: int
) -> None:
    response = reader_app.client.request(
        method,
        "/reader/probe",
        headers={"Cookie": f"wm_reader={API_KEY}"},
        follow_redirects=False,
    )
    assert response.status_code == status


def test_api_primary_cookie_does_not_hide_a_reader_cookie_behind_it(
    reader_app: _ReaderApp,
) -> None:
    header = {"Cookie": f"wm_reader={API_KEY}; wm_reader={reader_app.key}"}
    assert reader_app.client.get("/reader/probe", headers=header).json() == {"client": "browser"}


# -- the reader's pages through the whole app --------------------------------------------------


def _sign_in(app: _ReaderApp) -> None:
    """Sign the test client's browser in; its cookie jar keeps the reader's cookie."""
    response = app.client.post(
        "/reader/sign-in", data={"key": app.key, "next": "/reader/"}, follow_redirects=False
    )
    assert (response.status_code, response.headers["location"]) == (303, "/reader/")


def test_api_reader_signed_in_browser_searches_and_reads_through_the_guard(
    reader_app: _ReaderApp,
) -> None:
    _sign_in(reader_app)
    client = reader_app.client
    assert client.get("/reader/").status_code == 200
    go = client.get("/reader/search", params={"q": "Mercury"}, follow_redirects=False)
    assert (go.status_code, go.headers["location"]) == (303, "/reader/wiki/Mercury")
    article = client.get("/reader/wiki/Mercury")
    assert article.status_code == 200
    assert "Mercury is a planet." in article.text
    results = client.get("/reader/search", params={"q": "zeppelins", "fulltext": "1"})
    assert results.status_code == 200
    assert 'href="/reader/wiki/Zeppelin' in results.text
    assert client.get("/reader/settings").status_code == 200
    assert client.get("/reader/lab", params={"q": "zeppelins"}).status_code == 200


def test_api_reader_search_logs_the_signed_in_client_and_never_the_query(
    reader_app: _ReaderApp, caplog: pytest.LogCaptureFixture
) -> None:
    _sign_in(reader_app)
    with caplog.at_level(logging.DEBUG):
        reader_app.client.get("/reader/search", params={"q": "zeppelins", "fulltext": "1"})
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "reader_search"]
    assert record.client == "browser"
    assert "zeppelins" not in "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records
                                        if not r.name.startswith(("httpx", "httpcore")))


@pytest.mark.parametrize(
    "path",
    ["/reader/", "/reader/search?q=Mercury", "/reader/wiki/Mercury", "/reader/lab",
     "/reader/random", "/reader/settings", "/reader/nothing-here"],
)
def test_api_reader_page_without_a_key_is_sent_to_sign_in(
    reader_app: _ReaderApp, path: str
) -> None:
    response = reader_app.client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reader/sign-in")


def test_api_reader_stylesheet_is_served_without_a_key(reader_app: _ReaderApp) -> None:
    page = reader_app.client.get("/reader/sign-in")
    assert 'href="/reader/static/reader.css"' in page.text
    sheet = reader_app.client.get("/reader/static/reader.css")
    assert sheet.status_code == 200
    assert sheet.headers["content-type"] == "text/css; charset=utf-8"


def test_api_reader_unknown_static_name_without_a_key_shows_nothing_of_the_reader(
    reader_app: _ReaderApp,
) -> None:
    response = reader_app.client.get("/reader/static/pages.py")
    assert (response.status_code, response.text) == (404, "Not found")


def test_api_reader_unknown_address_signed_in_is_the_404_page_not_json(
    reader_app: _ReaderApp,
) -> None:
    _sign_in(reader_app)
    response = reader_app.client.get("/reader/nothing-here")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Page not found" in response.text


def test_api_reader_settings_post_saves_same_origin_and_refuses_another_site(
    reader_app: _ReaderApp,
) -> None:
    _sign_in(reader_app)
    form = {"theme": "dark", "text_size": "normal", "mode": "lexical", "results": "20"}
    saved = reader_app.client.post(
        "/reader/settings",
        data=form,
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert "wm_prefs=" in saved.headers["set-cookie"]
    refused = reader_app.client.post(
        "/reader/settings",
        data=form,
        headers={"Origin": "http://evil.example"},
        follow_redirects=False,
    )
    assert (refused.status_code, refused.json()["error"]) == (403, "forbidden")
    assert "set-cookie" not in refused.headers


def test_api_reader_sign_out_ends_the_session(reader_app: _ReaderApp) -> None:
    _sign_in(reader_app)
    reader_app.client.post("/reader/sign-out", follow_redirects=False)
    response = reader_app.client.get("/reader/", follow_redirects=False)
    assert response.status_code == 303


# -- article pages and images through the whole app --------------------------------------------

_IMAGE = "upload/commons/a/a9/Mercury.jpg"


@dataclass
class _WatchedApp:
    """A reader app whose image fetcher socket the test holds, over a snapshot with one page."""

    app: _ReaderApp
    inbox: socket.socket

    def sent(self) -> list[str]:
        """The datagrams the fetcher has received since the last call."""
        messages = []
        while True:
            try:
                messages.append(self.inbox.recv(2000).decode("ascii"))
            except BlockingIOError:
                return messages


@pytest.fixture
def watched_app(
    app_factory: AppFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_WatchedApp]:
    # A relative name: an `AF_UNIX` path is limited to about 107 bytes.
    monkeypatch.chdir(tmp_path)
    keys_path = tmp_path / "clients.json"
    key = add_client(keys_path, "browser")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as inbox:
        inbox.bind("n.sock")
        inbox.setblocking(False)
        client, config = app_factory(clients_file=keys_path, media_socket=Path("n.sock"))
        snapshot = make_snapshot()
        final = pages_path(config.data_dir, snapshot)
        writer = PageStoreWriter.create(
            building_path(final), snapshot, cleaner_version=CLEANER_VERSION
        )
        page = clean_page(
            f'<p><img src="//upload.wikimedia.org/wikipedia/{_IMAGE.removeprefix("upload/")}">'
            "</p>"
        )
        article = _articles()[1]
        row = PageRow(article.page_id, article.revision_id, compress_html(page.html), "[]")
        writer.add_many([row])
        for chunk_id in snapshot.chunk_ids:
            writer.mark_chunk_done(chunk_id)
        writer.finalize(final)
        yield _WatchedApp(_ReaderApp(client, key), inbox)


def test_api_reader_page_view_and_its_image_reach_the_fetcher_through_the_app(
    watched_app: _WatchedApp,
) -> None:
    _sign_in(watched_app.app)
    client = watched_app.app.client
    page = client.get("/reader/wiki/Mercury")
    assert f'<div class="wm-page"><p><img src="/reader/media/{_IMAGE}"' in page.text
    assert "https://upload.wikimedia.org" in page.headers["content-security-policy"]
    image = client.get(
        f"/reader/media/{_IMAGE}", headers={"Accept": "image/*"}, follow_redirects=False
    )
    assert (image.status_code, image.headers["referrer-policy"]) == (302, "origin")
    assert watched_app.sent() == ["A", f"W {_IMAGE}"]


@pytest.mark.parametrize("path", [f"/reader/media/{_IMAGE}", "/reader/wiki/Mercury"])
def test_api_reader_signed_out_image_or_article_request_tells_the_fetcher_nothing(
    watched_app: _WatchedApp, path: str
) -> None:
    response = watched_app.app.client.get(
        path, headers={"Accept": "image/*"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reader/sign-in")
    assert watched_app.sent() == []


@pytest.mark.parametrize("path", ["/reader/tools/recheck-images", "/reader/tools/refresh-images"])
def test_api_reader_image_tools_refuse_another_site_and_tell_the_fetcher_nothing(
    watched_app: _WatchedApp, path: str
) -> None:
    _sign_in(watched_app.app)
    client = watched_app.app.client
    form = {"title": "Mercury"}
    refused = client.post(
        path, data=form, headers={"Origin": "http://evil.example"}, follow_redirects=False
    )
    assert (refused.status_code, refused.json()["error"]) == (403, "forbidden")
    assert watched_app.sent() == []
    done = client.post(
        path, data=form, headers={"Origin": "http://testserver"}, follow_redirects=False
    )
    assert done.status_code == 303
    assert watched_app.sent() == (["C"] if path.endswith("recheck-images") else [f"R {_IMAGE}"])


def test_api_reader_sign_in_page_keeps_the_strict_policy(watched_app: _WatchedApp) -> None:
    response = watched_app.app.client.get("/reader/sign-in")
    assert "img-src 'self';" in response.headers["content-security-policy"]
    assert "wikimedia.org" not in response.headers["content-security-policy"]
