"""Qualifies `reader.pages`: every reader page, the header, the redirects and the stylesheet.

The page view, the images, their tools and the settings page's two sections about them are in
`test_page_view.py`.

The router runs in a small app of its own, with a middleware standing in for the API's guard,
over a real finalized store and an in-memory index (with a fake embedding server where the lab
needs all three modes), or a stub search for the index errors. The clock and the random pick
are injected.
Failure paths named: a blank query (redirect, or the lab's empty form), an unknown mode and an
over-long query (422, not echoed), no snapshot (503), a chosen semantic search unavailable (its
reason, never other results), an automatic one unable to search by meaning (keyword results,
saying why), Qdrant refusing or unreachable (503, or one failed lab column), an unknown
article (404), an empty store (404), a settings post that is not a form (400), a health report
that is empty, wrongly typed or raising, an unknown or escaping static name (404), markup in
Wikipedia's text or the health report (escaped), and query or title text reaching a log (never).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from starlette.responses import Response

from tests.fixtures.clock import FrozenClock
from tests.fixtures.wiki_mirror_fakes import (
    FakeEmbeddingServer,
    StubServed,
    make_article,
    served_over,
)
from wiki_mirror.mediacache import MediaNotifier
from wiki_mirror.reader.pages import article_url, build_pages_router
from wiki_mirror.reader.prefs import Prefs, encode
from wiki_mirror.reader.templating import SECURITY_HEADERS
from wiki_mirror.records import Article
from wiki_mirror.search import (
    SearchBusyError,
    SearchReply,
    SearchResult,
    SemanticUnavailableError,
)
from wiki_mirror.serving import ServedSnapshot

pytestmark = pytest.mark.contract

_HOSTILE = '<script>alert(1)</script> "><img src=x>'
_ODD_TITLES = ("Why? 100% sure #1", 'The "Best" of & more', "AC/DC")
#: A data directory with no pages file, cached image or statistics in it.
_NO_DATA = Path("/nonexistent/wiki-mirror-test")

#: Builds a client over a real store holding the given articles.
ReaderFactory = Callable[[list[Article]], TestClient]


def _articles() -> list[Article]:
    """A small encyclopedia: sections, a redirect, a disambiguation page and odd titles."""
    zeppelin = make_article(
        1,
        "Zeppelin airship",
        {
            "": "A zeppelin is a rigid airship.",
            "Infobox": "Type: Rigid airship",
            "Early history": "The first flight used a mooringmast beside the lake.",
        },
    )
    mercury = make_article(
        2, "Mercury", {"": "Mercury is a planet."}, redirects=("Quicksilver",)
    )
    disambiguation = make_article(
        3,
        "Jupiter (disambiguation)",
        {"": "Jupiter may refer to a thunderer or a gasgiant."},
        is_disambiguation=True,
    )
    odd = [
        make_article(10 + number, title, {"": f"Entry {number} of the list."})
        for number, title in enumerate(_ODD_TITLES)
    ]
    return [zeppelin, mercury, disambiguation, *odd]


def _app(
    served: ServedSnapshot | StubServed,
    health_source: Callable[[], dict[str, Any]] = dict,
    *,
    base_url: str = "http://testserver",
    **options: Callable[[], float],
) -> TestClient:
    """The reader's router alone, with the request state the API's guard would set."""
    app = FastAPI()

    @app.middleware("http")
    async def identify(
        request: Request, call_next: Callable[[Request], object]
    ) -> Response:
        request.state.request_id = "req-1"
        request.state.client = "tester"
        return await call_next(request)  # type: ignore[misc]

    router = build_pages_router(
        served,  # type: ignore[arg-type]
        health_source,
        data_dir=_NO_DATA,
        notifier=Mock(spec_set=MediaNotifier),
        **options,
    )
    app.include_router(router)
    return TestClient(app, base_url=base_url, follow_redirects=False)


@pytest.fixture
def reader_over(tmp_path, frozen_clock: FrozenClock) -> Iterator[ReaderFactory]:
    holders: list[ServedSnapshot] = []

    def make(
        articles: list[Article], *, semantic: bool = False, **options: Any
    ) -> TestClient:
        served, _, _ = served_over(
            tmp_path,
            articles,
            clock=frozen_clock.monotonic,
            semantic=FakeEmbeddingServer() if semantic else None,
        )
        holders.append(served)
        return _app(served, **options)

    yield make
    for holder in holders:
        holder.close()


@pytest.fixture
def reader(reader_over: ReaderFactory) -> TestClient:
    return reader_over(_articles())


class _FailingSearch:
    """A search that raises what it is given."""

    modes = ("lexical",)

    def __init__(self, error: Exception) -> None:
        self._error = error

    def search(self, query: str, limit: int, mode: str, *, request_id: str) -> None:
        raise self._error


def test_reader_bare_prefix_redirects_to_home(reader: TestClient) -> None:
    response = reader.get("/reader")
    assert (response.status_code, response.headers["location"]) == (308, "/reader/")


def test_home_page_shows_the_snapshot_date_and_one_button_per_search_box(
    reader: TestClient,
) -> None:
    response = reader.get("/reader/")
    assert response.status_code == 200
    assert "Snapshot of 2026-10-01" in response.text
    # Two search boxes, the header's and the page's own.
    assert response.text.count("<button") == 2
    assert response.text.count('<button type="submit">Search</button>') == 2
    for absent in ('type="radio"', 'name="mode"', 'name="fulltext"'):
        assert absent not in response.text


@pytest.mark.parametrize("url", ["/reader/search", "/reader/search?q=%20%20"])
def test_search_blank_query_redirects_home(reader: TestClient, url: str) -> None:
    response = reader.get(url)
    assert (response.status_code, response.headers["location"]) == (303, "/reader/")


@pytest.mark.parametrize("query", ["Zeppelin airship", "zeppelin AIRSHIP"])
def test_search_exact_title_goes_to_the_article(reader: TestClient, query: str) -> None:
    response = reader.get("/reader/search", params={"q": query})
    assert response.status_code == 303
    assert response.headers["location"] == "/reader/wiki/Zeppelin_airship"


def test_search_fulltext_suppresses_going_to_the_article(reader: TestClient) -> None:
    response = reader.get("/reader/search", params={"q": "Zeppelin airship", "fulltext": "1"})
    assert response.status_code == 200
    assert 'href="/reader/wiki/Zeppelin_airship' in response.text


def test_search_results_link_to_the_article_at_the_section(reader: TestClient) -> None:
    response = reader.get("/reader/search", params={"q": "mooringmast"})
    assert response.status_code == 200
    assert 'href="/reader/wiki/Zeppelin_airship#Early_history"' in response.text
    assert 'value="mooringmast"' in response.text


def test_search_disambiguation_result_is_tagged(reader: TestClient) -> None:
    response = reader.get("/reader/search", params={"q": "gasgiant"})
    assert '<span class="tag">disambiguation</span>' in response.text


def test_search_no_results_says_so_and_offers_the_search_lab(reader: TestClient) -> None:
    response = reader.get("/reader/search", params={"q": "qqqunknownword"})
    assert response.status_code == 200
    assert "No results for" in response.text
    assert 'href="/reader/lab?q=qqqunknownword"' in response.text


@pytest.mark.parametrize(
    "params",
    [{"q": "zzprivate", "mode": "zzmode"}, {"q": "zzprivate" + "x" * 492}],
    ids=["unknown_mode", "query_of_501_characters"],
)
def test_search_invalid_request_is_422_and_does_not_echo_it(
    reader: TestClient, params: dict[str, str]
) -> None:
    response = reader.get("/reader/search", params=params)
    assert response.status_code == 422
    assert "zzprivate" not in response.text
    assert "zzmode" not in response.text


def test_search_query_of_500_characters_is_accepted(reader: TestClient) -> None:
    assert reader.get("/reader/search", params={"q": "x" * 500}).status_code == 200


@pytest.mark.parametrize(
    "url", ["/reader/", "/reader/search?q=planet", "/reader/wiki/Mercury"]
)
def test_reader_without_a_snapshot_is_503(url: str) -> None:
    response = _app(StubServed(None)).get(url)
    assert response.status_code == 503
    assert "not ready" in response.text


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_search_semantic_unavailable_is_503_with_its_reason_and_no_results(
    reader: TestClient, mode: str
) -> None:
    response = reader.get("/reader/search", params={"q": "mercury planet", "mode": mode})
    assert response.status_code == 503
    assert "no semantic index yet" in response.text
    assert 'class="results"' not in response.text
    assert 'href="/reader/search?q=mercury+planet&amp;mode=auto"' in response.text


class _AutoSearch:
    """A stub search that records the modes asked of it and fails the ones it is told to."""

    modes = ("lexical", "semantic", "hybrid")

    def __init__(self, **failures: Exception) -> None:
        self._failures = failures
        self.asked: list[str] = []

    def search(self, query: str, limit: int, mode: str, *, request_id: str) -> SearchReply:
        self.asked.append(mode)
        if mode in self._failures:
            raise self._failures[mode]
        found = SearchResult(1, 11, f"Found by {mode}", "", "text", 1.0, "", False)
        return SearchReply(snapshot="2026-10-01", mode=mode, results=(found,))


def _stub_search(search: _AutoSearch, **params: str) -> httpx.Response:
    """A results page over a stub search, which has no store for the exact-title check."""
    client = _app(StubServed(search))
    return client.get("/reader/search", params={"q": "planet", "fulltext": "1", **params})


@pytest.mark.parametrize("params", [{}, {"mode": "auto"}], ids=["preference", "url"])
def test_search_automatic_with_hybrid_available_searches_by_keyword_and_meaning(
    params: dict[str, str],
) -> None:
    search = _AutoSearch()
    response = _stub_search(search, **params)
    assert response.status_code == 200
    assert search.asked == ["hybrid"]
    assert "Found by hybrid" in response.text
    assert "Searched by keyword and by meaning." in response.text


@pytest.mark.parametrize("kind", ["unpaired", "timeout"])
def test_search_automatic_with_hybrid_unavailable_shows_keyword_results_and_why(
    kind: str,
) -> None:
    search = _AutoSearch(hybrid=SemanticUnavailableError("the meaning index is away", kind))
    response = _stub_search(search)
    assert response.status_code == 200
    assert search.asked == ["hybrid", "lexical"]
    assert "Found by lexical" in response.text
    assert "Keyword results only." in response.text
    assert "unavailable right now: the meaning index is away." in response.text


def test_search_automatic_over_an_unpaired_snapshot_shows_keyword_results(
    reader: TestClient,
) -> None:
    response = reader.get("/reader/search", params={"q": "mooringmast"})
    assert response.status_code == 200
    assert 'class="results"' in response.text
    assert "Keyword results only." in response.text
    assert "no semantic index yet" in response.text


@pytest.mark.parametrize(
    "failures",
    [
        {"hybrid": ResponseHandlingException(OSError("refused"))},
        {
            "hybrid": SemanticUnavailableError("away", "timeout"),
            "lexical": ResponseHandlingException(OSError("refused")),
        },
    ],
    ids=["hybrid_call", "fallback_call"],
)
def test_search_automatic_qdrant_error_is_the_503_page(failures: dict[str, Exception]) -> None:
    response = _stub_search(_AutoSearch(**failures))
    assert response.status_code == 503
    assert "passage index could not answer" in response.text


def test_search_chosen_keyword_mode_is_named_and_links_to_automatic(
    reader: TestClient,
) -> None:
    response = reader.get("/reader/search", params={"q": "mooringmast", "mode": "lexical"})
    assert response.status_code == 200
    assert "Search method: Keyword." in response.text
    assert 'href="/reader/search?q=mooringmast&amp;mode=auto">Use automatic' in response.text
    assert '<input type="hidden" name="mode" value="lexical">' in response.text


def test_search_automatic_results_leave_the_header_form_without_a_mode(
    reader: TestClient,
) -> None:
    response = reader.get("/reader/search", params={"q": "mooringmast", "mode": "auto"})
    assert response.status_code == 200
    assert 'name="mode"' not in response.text


def test_search_logs_an_automatic_fallback_without_the_query(
    reader: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    reader.get("/reader/search", params={"q": "mooringmast"})
    (record,) = [
        r for r in caplog.records if getattr(r, "event", "") == "reader_search_fallback"
    ]
    assert (record.levelname, record.kind) == ("INFO", "unpaired")
    assert (record.request_id, record.client) == ("req-1", "tester")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "mooringmast" not in _logged(caplog)


@pytest.mark.parametrize(
    "error",
    [
        UnexpectedResponse(500, "Internal Server Error", b"", httpx.Headers()),
        ResponseHandlingException(OSError("refused")),
    ],
    ids=["refused", "unreachable"],
)
def test_search_qdrant_error_is_503(error: Exception) -> None:
    client = _app(StubServed(_FailingSearch(error)))
    response = client.get("/reader/search", params={"q": "planet", "fulltext": "1"})
    assert response.status_code == 503
    assert "passage index could not answer" in response.text


@pytest.mark.parametrize("params", [{}, {"mode": "lexical"}], ids=["automatic", "chosen"])
def test_search_refused_as_busy_is_the_503_busy_page_and_asks_no_second_time(
    params: dict[str, str],
) -> None:
    search = _AutoSearch(hybrid=SearchBusyError(), lexical=SearchBusyError())
    response = _stub_search(search, **params)
    assert response.status_code == 503
    assert "Too many searches are running just now; try again shortly." in response.text
    # An automatic search must not answer a refusal with another query.
    assert len(search.asked) == 1


def test_lab_search_refused_as_busy_says_so_in_every_column() -> None:
    client = _app(StubServed(_FailingSearch(SearchBusyError())))
    response = client.get("/reader/lab", params={"q": "planet"})
    assert response.status_code == 200
    assert response.text.count("too many searches are running just now") == 3


def test_article_title_with_underscores_is_found(reader: TestClient) -> None:
    response = reader.get("/reader/wiki/Zeppelin_airship")
    assert response.status_code == 200
    assert "<h1>Zeppelin airship</h1>" in response.text
    assert "From Wikipedia, the free encyclopedia" in response.text
    assert '<h2 id="Early_history">Early history</h2>' in response.text
    assert '<table class="infobox" id="Infobox"' in response.text
    assert "Redirected from" not in response.text


def test_article_title_with_a_slash_is_found(reader: TestClient) -> None:
    response = reader.get("/reader/wiki/AC/DC")
    assert response.status_code == 200
    assert "<h1>AC/DC</h1>" in response.text


@pytest.mark.parametrize("title", _ODD_TITLES)
def test_article_url_with_reserved_characters_round_trips(
    reader: TestClient, title: str
) -> None:
    location = reader.get("/reader/search", params={"q": title}).headers["location"]
    response = reader.get(location)
    assert location == article_url(title)
    assert response.status_code == 200
    assert "Redirected from" not in response.text


def test_article_url_question_mark_percent_and_hash_are_encoded() -> None:
    assert article_url("Why? 100% #1") == "/reader/wiki/Why%3F_100%25_%231"


def test_article_unknown_title_is_404_with_a_search_link(reader: TestClient) -> None:
    response = reader.get("/reader/wiki/No_such_thing")
    assert response.status_code == 404
    assert "/reader/search?q=No+such+thing&amp;fulltext=1" in response.text


def test_article_redirect_alias_says_where_it_came_from(reader: TestClient) -> None:
    response = reader.get("/reader/wiki/Quicksilver")
    assert response.status_code == 200
    assert "<h1>Mercury</h1>" in response.text
    assert "Redirected from Quicksilver" in response.text


def test_article_disambiguation_page_says_so(reader: TestClient) -> None:
    response = reader.get(article_url("Jupiter (disambiguation)"))
    assert "This is a disambiguation page" in response.text


def test_article_footer_has_the_snapshot_revision_link_and_licence(
    reader: TestClient,
) -> None:
    text = reader.get("/reader/wiki/Mercury").text
    assert "snapshot of 2026-10-01" in text
    assert 'href="https://en.wikipedia.org/wiki/Mercury?oldid=21"' in text
    assert 'rel="noreferrer noopener"' in text
    assert "CC BY-SA 4.0" in text


def test_article_markup_in_wikipedia_text_is_escaped(reader_over: ReaderFactory) -> None:
    hostile = make_article(
        7,
        f"Bad {_HOSTILE}",
        {
            "": f"Lead {_HOSTILE} hostileword.",
            "Infobox": f"{_HOSTILE}: {_HOSTILE}",
            f"Part {_HOSTILE}": f"Table: {_HOSTILE}\n{_HOSTILE} | b\n{_HOSTILE} | d",
            "More": f"- {_HOSTILE}\n\nFigure: {_HOSTILE}",
        },
    )
    client = reader_over([hostile])
    for response in (
        client.get(article_url(hostile.title)),
        client.get("/reader/search", params={"q": "hostileword"}),
        client.get(article_url(f"Missing {_HOSTILE}")),
    ):
        assert "<script>alert" not in response.text
        assert "<img" not in response.text
        assert "&lt;script&gt;" in response.text


@pytest.mark.parametrize(
    "url",
    [
        "/reader/",
        "/reader/search?q=mooringmast",
        "/reader/search?q=planet&mode=semantic",
        "/reader/search?q=planet&mode=nope",
        "/reader/wiki/Zeppelin_airship",
        "/reader/wiki/Nothing",
        "/reader/nothing-here",
        "/reader/lab",
        "/reader/lab?q=planet",
        "/reader/settings",
    ],
)
def test_reader_every_page_has_the_security_headers_and_no_script_or_style(
    reader: TestClient, url: str
) -> None:
    response = reader.get(url)
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    for forbidden in ("<script", "<style", " style="):
        assert forbidden not in response.text


@pytest.mark.parametrize(
    "url",
    [
        "/reader/",
        "/reader/search?q=planet",
        "/reader/wiki/Mercury",
        "/reader/wiki/Nothing",
        "/reader/lab",
        "/reader/settings",
    ],
)
def test_header_on_every_page_has_the_navigation_and_one_search_button(
    reader: TestClient, url: str
) -> None:
    text = reader.get(url).text
    header = text[text.index("<header") : text.index("</header>")]
    for href in ("/reader/lab", "/reader/random", "/reader/settings"):
        assert f'<a href="{href}">' in header
    assert header.count("<button") == 1
    assert '<button type="submit">Search</button>' in header
    assert 'name="fulltext"' not in header
    assert 'name="mode"' not in header


def test_search_fulltext_shows_results_for_an_exact_title(reader: TestClient) -> None:
    response = reader.get("/reader/search?q=Mercury&fulltext=1")
    assert response.status_code == 200
    assert 'class="results"' in response.text


def _cookie(prefs: Prefs) -> dict[str, str]:
    """A request header carrying `prefs`."""
    return {"cookie": f"wm_prefs={encode(prefs)}"}


def _checked(text: str) -> list[tuple[str, str]]:
    """The settings form's selected radios, as `(name, value)`."""
    return re.findall(r'name="(\w+)" value="(\w+)" checked', text)


def test_settings_page_shows_the_current_preferences(reader: TestClient) -> None:
    prefs = Prefs("dark", "small", "hybrid", 10, "local")
    response = reader.get("/reader/settings", headers=_cookie(prefs))
    assert response.status_code == 200
    assert _checked(response.text) == [
        ("theme", "dark"),
        ("text_size", "small"),
        ("mode", "hybrid"),
        ("results", "10"),
        ("images", "local"),
    ]
    assert 'action="/reader/sign-out"' in response.text


@pytest.mark.parametrize(
    ("base_url", "secure"), [("http://testserver", False), ("https://testserver", True)]
)
def test_settings_post_sets_the_cookie_and_redirects(base_url: str, secure: bool) -> None:
    client = _app(StubServed(None), base_url=base_url)
    response = client.post("/reader/settings", data={"theme": "dark", "results": "10"})
    assert (response.status_code, response.headers["location"]) == (303, "/reader/settings")
    assert response.headers["cache-control"] == "no-store"
    value, *attributes = response.headers["set-cookie"].split("; ")
    assert value == f"wm_prefs={encode(Prefs(theme='dark', results=10))}"
    expected = {"path=/reader", "max-age=31536000", "httponly", "samesite=lax"}
    assert {a.lower() for a in attributes} == expected | ({"secure"} if secure else set())


def test_settings_page_offers_automatic_search_selected_by_default(reader: TestClient) -> None:
    text = reader.get("/reader/settings").text
    assert "Search method" in text
    assert 'value="auto" checked> Automatic (recommended)' in text
    assert ("mode", "auto") in _checked(text)


def test_settings_post_of_automatic_mode_is_saved(reader: TestClient) -> None:
    response = reader.post("/reader/settings", data={"mode": "auto"})
    assert response.status_code == 303
    assert response.headers["set-cookie"].startswith(f"wm_prefs={encode(Prefs(mode='auto'))};")
    assert ("mode", "auto") in _checked(reader.get("/reader/settings").text)


def test_settings_post_that_is_not_a_form_is_400_and_sets_nothing(reader: TestClient) -> None:
    response = reader.post("/reader/settings", json={"theme": "dark"})
    assert response.status_code == 400
    assert "set-cookie" not in response.headers


def test_settings_saved_theme_and_text_size_appear_on_the_next_page(reader: TestClient) -> None:
    reader.post("/reader/settings", data={"theme": "dark", "text_size": "large"})
    assert '<html lang="en" data-theme="dark" data-text="large">' in reader.get("/reader/").text


def test_settings_auto_theme_and_normal_text_add_no_attribute(reader: TestClient) -> None:
    reader.post("/reader/settings", data={"theme": "auto", "text_size": "normal"})
    assert '<html lang="en">' in reader.get("/reader/").text


def test_search_without_a_mode_uses_the_preferred_one_even_when_unavailable(
    reader: TestClient,
) -> None:
    headers = _cookie(Prefs(mode="semantic"))
    response = reader.get("/reader/search?q=planet", headers=headers)
    assert response.status_code == 503
    assert "no semantic index yet" in response.text


def test_search_mode_in_the_url_wins_over_the_preference(reader: TestClient) -> None:
    headers = _cookie(Prefs(mode="semantic"))
    response = reader.get("/reader/search?q=mooringmast&mode=lexical", headers=headers)
    assert response.status_code == 200


@pytest.mark.parametrize(("results", "shown"), [(10, 10), (20, 12)])
def test_search_shows_as_many_results_as_preferred(
    reader_over: ReaderFactory, results: int, shown: int
) -> None:
    # Long enough to be a passage of its own: the chunker drops a fragment.
    lead = "A quernstone is a hand mill for grinding grain, found at many old settlements. " * 3
    client = reader_over([make_article(n, f"Item {n}", {"": lead}) for n in range(1, 13)])
    response = client.get(
        "/reader/search?q=quernstone", headers=_cookie(Prefs(results=results))
    )
    assert response.text.count('<li class="result">') == shown


def _status_page(health_source: Callable[[], dict[str, Any]]) -> str:
    """The settings page over a health report, with no snapshot served."""
    response = _app(StubServed(None), health_source).get("/reader/settings")
    assert response.status_code == 200
    return response.text


def test_settings_status_shows_a_full_health_report_selection() -> None:
    text = _status_page(
        lambda: {
            "status": "degraded",
            "reasons": ["the snapshot is stale"],
            "snapshot": "2026-10-01",
            "articles": 7123456,
            "passages": 41709533,
            "search_modes": ["lexical"],
            "semantic": {"searchable_reason": "the semantic index is behind"},
            "collection": "wikipedia_lexical_20261001",
        }
    )
    for shown in ("degraded", "the snapshot is stale", "2026-10-01", "7,123,456", "41,709,533"):
        assert shown in text
    assert "<dd>Keyword</dd>" in text
    assert "the semantic index is behind" in text
    assert "wikipedia_lexical" not in text


@pytest.mark.parametrize(
    "report",
    [
        {},
        {
            "status": 3,
            "reasons": "broken",
            "snapshot": None,
            "articles": "many",
            "passages": True,
            "search_modes": "lexical",
            "semantic": [1],
        },
    ],
    ids=["empty", "wrong_types"],
)
def test_settings_status_missing_or_wrong_typed_values_show_unknown(
    report: dict[str, Any],
) -> None:
    text = _status_page(lambda: report)
    assert text.count("<dd>unknown</dd>") == 5
    assert "Reasons" not in text


def test_settings_status_without_a_reason_in_the_report_asks_the_served_snapshot(
    reader_over: ReaderFactory,
) -> None:
    client = reader_over(
        _articles(), health_source=lambda: {"search_modes": ["lexical"], "semantic": None}
    )
    assert "no semantic index yet" in client.get("/reader/settings").text


def test_settings_status_that_raises_says_unavailable_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> dict[str, Any]:
        raise RuntimeError("boom")

    text = _status_page(broken)
    assert "Status unavailable" in text
    assert "Save preferences" in text
    assert [getattr(r, "event", "") for r in caplog.records].count("reader_health_error") == 1


def test_settings_status_markup_is_escaped() -> None:
    text = _status_page(lambda: {"status": _HOSTILE, "reasons": [_HOSTILE]})
    assert "<script>alert" not in text
    assert "<img" not in text
    assert text.count("&lt;script&gt;") == 2


def _progress_block(**changes: object) -> dict[str, Any]:
    """Health's `semantic_progress` for a run part way through."""
    block: dict[str, object] = {
        "collection": "wikipedia_semantic_20261001",
        "activity": "embed",
        "done": 1012345,
        "total": 1622000,
        "unit": "pages",
        "percent": 62.4,
        "updated_at": "2026-12-29T14:02:31Z",
        "stalled": False,
        "eta_seconds": 18720,
    }
    return {**block, **changes}


def _semantic_section(report: dict[str, Any]) -> str:
    """The settings page's "Semantic index" section over a health report."""
    text = _status_page(lambda: report)
    return text.split("<h2>Semantic index</h2>")[1].split("</section>")[0]


@pytest.mark.parametrize(
    ("activity", "state"),
    [
        ("embed", "Embedding the corpus"),
        ("catch-up-apply", "Catching up to the new snapshot (applying changes)"),
        ("catch-up-verify", "Catching up to the new snapshot (verifying)"),
        ("repair", "Repairing"),
    ],
)
def test_settings_semantic_running_shows_the_progress_and_time_left(
    activity: str, state: str
) -> None:
    section = _semantic_section({"semantic_progress": _progress_block(activity=activity)})
    assert state in section
    assert '<progress value="62.4" max="100">62.4%</progress>' in section
    assert "62.4% (1,012,345 of 1,622,000 pages)" in section
    assert "<dd>5h 12m</dd>" in section
    assert "<dd>2026-12-29 14:02 UTC</dd>" in section


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (None, "not known yet"),
        (97200, "1d 3h"),
        (18720, "5h 12m"),
        (420, "7m"),
        (59, "under a minute"),
        (0, "under a minute"),
        (-5, "unknown"),
        (float("inf"), "unknown"),
    ],
)
def test_settings_semantic_time_remaining_is_shown_as_a_duration(
    seconds: float | None, shown: str
) -> None:
    section = _semantic_section({"semantic_progress": _progress_block(eta_seconds=seconds)})
    assert f"<dt>Time remaining</dt>\n      <dd>{shown}</dd>" in section


def test_settings_semantic_stalled_says_since_when_and_gives_no_time_left() -> None:
    section = _semantic_section(
        {"semantic_progress": _progress_block(stalled=True, eta_seconds=None)}
    )
    assert "No progress since 2026-12-29 14:02 UTC" in section
    assert "wiki-mirror logs embed" in section
    assert "62.4% (1,012,345 of 1,622,000 pages)" in section
    assert "Time remaining" not in section


def test_settings_semantic_searchable_says_ready_with_the_index_counts() -> None:
    section = _semantic_section(
        {
            "search_modes": ["lexical", "semantic", "hybrid"],
            "semantic": {"points": 41848746, "indexed_vectors": 41512000},
            "semantic_progress": None,
        }
    )
    assert "Ready" in section
    assert "<dd>41,848,746</dd>" in section
    assert "<dd>99.2% (41,512,000 of 41,848,746)</dd>" in section
    assert "usually needs" not in section


def test_settings_semantic_not_searchable_shows_the_reason_and_the_indexing_time() -> None:
    section = _semantic_section(
        {
            "search_modes": ["lexical"],
            "semantic": {
                "points": 100,
                "indexed_vectors": 40,
                "searchable_reason": "Qdrant is still indexing",
            },
        }
    )
    assert "Not searchable now" in section
    assert "Qdrant is still indexing" in section
    assert "usually needs 1 to 2 hours" in section


def test_settings_semantic_without_an_index_says_why_it_is_not_available(
    reader_over: ReaderFactory,
) -> None:
    client = reader_over(
        _articles(), health_source=lambda: {"search_modes": ["lexical"], "semantic": None}
    )
    section = client.get("/reader/settings").text.split("<h2>Semantic index</h2>")[1]
    assert "Not available" in section
    assert "no semantic index yet" in section
    assert "Indexed by Qdrant" not in section


@pytest.mark.parametrize(
    "progress",
    [
        [1],
        "running",
        _progress_block(activity="dancing"),
        _progress_block(activity=["embed"]),
    ],
    ids=["list", "string", "unknown_activity", "list_activity"],
)
def test_settings_semantic_unusable_progress_falls_through_to_the_collection(
    progress: object,
) -> None:
    section = _semantic_section(
        {"semantic_progress": progress, "semantic": {}, "search_modes": ["semantic"]}
    )
    assert "Ready" in section
    assert "<progress" not in section
    assert section.count("<dd>unknown</dd>") == 2


def test_settings_semantic_wrong_typed_values_show_unknown() -> None:
    section = _semantic_section(
        {
            "semantic_progress": _progress_block(
                done="many",
                total=True,
                unit=3,
                percent="62.4",
                updated_at="yesterday",
                stalled="yes",
                eta_seconds="soon",
            ),
            "semantic": {"points": True, "indexed_vectors": "all"},
            "search_modes": "semantic",
        }
    )
    assert "<progress" not in section
    assert "unknown (unknown of unknown unknown)" in section
    assert section.count("<dd>unknown</dd>") == 4


def test_settings_semantic_markup_is_escaped() -> None:
    running = _semantic_section({"semantic_progress": _progress_block(unit=_HOSTILE)})
    idle = _semantic_section({"semantic": {"searchable_reason": _HOSTILE}})
    for section in (running, idle):
        assert "<script>alert" not in section
        assert "<img" not in section
        assert "&lt;script&gt;" in section


def test_settings_semantic_without_a_health_report_says_unavailable() -> None:
    def broken() -> dict[str, Any]:
        raise RuntimeError("boom")

    section = _status_page(broken).split("<h2>Semantic index</h2>")[1].split("</section>")[0]
    assert "Status unavailable." in section


class _LabSearch:
    """A stub search: one shared article in every mode, or an index error in the failing one."""

    modes = ("lexical", "semantic", "hybrid")

    def __init__(self, failing: str | None = None) -> None:
        self._failing = failing

    def search(self, query: str, limit: int, mode: str, *, request_id: str) -> SearchReply:
        if mode == self._failing:
            raise ResponseHandlingException(OSError("refused"))
        shared = SearchResult(1, 11, "Shared", "", "both", 1.0, "", False)
        own = SearchResult(len(mode), 1, f"Only {mode}", "", "one", 0.5, "", False)
        return SearchReply(snapshot="2026-10-01", mode=mode, results=(shared, own))


def _ticks(*seconds: float) -> Callable[[], float]:
    """A clock that reads each of `seconds` in turn."""
    return iter(seconds).__next__


def _columns(text: str) -> list[str]:
    """The lab page's columns, as their markup."""
    return text.split('<section class="lab-column">')[1:]


@pytest.mark.parametrize("url", ["/reader/lab", "/reader/lab?q=%20"])
def test_lab_blank_query_shows_the_form(reader: TestClient, url: str) -> None:
    response = reader.get(url)
    assert response.status_code == 200
    assert 'action="/reader/lab"' in response.text
    assert _columns(response.text) == []


def test_lab_shows_three_columns_with_latencies_from_the_clock() -> None:
    clock = _ticks(0.0, 0.012, 1.0, 1.034, 2.0, 2.005)
    text = _app(StubServed(_LabSearch()), clock=clock).get("/reader/lab?q=anything").text
    columns = _columns(text)
    for column, label, latency in zip(
        columns, ("Keyword", "Semantic", "Hybrid"), ("12 ms", "34 ms", "5 ms"), strict=True
    ):
        assert f"<h2>{label}</h2>" in column
        assert latency in column


def test_lab_marks_the_other_modes_that_found_the_same_article() -> None:
    text = _app(StubServed(_LabSearch())).get("/reader/lab?q=anything").text
    shared, own = _columns(text)[0].split('<li class="result">')[1:]
    assert re.findall(r'<span class="tag">(\w+)</span>', shared) == ["Semantic", "Hybrid"]
    assert "also in" not in own


def test_lab_real_results_link_to_the_article_in_every_mode(reader_over: ReaderFactory) -> None:
    client = reader_over(_articles(), semantic=True)
    response = client.get("/reader/lab?q=mooringmast+airship")
    assert response.status_code == 200
    for column in _columns(response.text):
        assert 'href="/reader/wiki/Zeppelin_airship#Early_history"' in column


def test_lab_semantic_unavailable_shows_its_reason_beside_keyword_results(
    reader: TestClient,
) -> None:
    response = reader.get("/reader/lab?q=mooringmast")
    lexical, semantic, hybrid = _columns(response.text)
    assert response.status_code == 200
    assert "/reader/wiki/Zeppelin_airship" in lexical
    for column in (semantic, hybrid):
        assert "no semantic index yet" in column
        assert "/reader/wiki/" not in column


def test_lab_index_error_in_one_column_does_not_hide_the_others() -> None:
    response = _app(StubServed(_LabSearch("semantic"))).get("/reader/lab?q=anything")
    lexical, semantic, hybrid = _columns(response.text)
    assert response.status_code == 200
    assert "passage index could not answer" in semantic
    assert "Only lexical" in lexical
    assert "Only hybrid" in hybrid


def test_lab_over_long_query_is_422_and_does_not_echo_it(reader: TestClient) -> None:
    response = reader.get("/reader/lab", params={"q": "zzprivate" + "x" * 492})
    assert response.status_code == 422
    assert "zzprivate" not in response.text


def test_lab_without_a_snapshot_is_503() -> None:
    assert _app(StubServed(None)).get("/reader/lab?q=planet").status_code == 503


def test_lab_logs_the_query_length_and_counts_and_never_the_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _app(StubServed(_LabSearch("hybrid"))).get("/reader/lab?q=zzprivate")
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "reader_lab"]
    assert (record.query_chars, record.request_id, record.client) == (9, "req-1", "tester")
    assert (record.lexical_results, record.semantic_results, record.hybrid_results) == (2, 2, -1)
    assert "zzprivate" not in _logged(caplog)


@pytest.mark.parametrize(
    ("pick", "title"), [(0.0, "Zeppelin airship"), (0.999999, "AC/DC")], ids=["low", "high"]
)
def test_random_redirects_to_the_picked_article(
    reader_over: ReaderFactory, pick: float, title: str
) -> None:
    client = reader_over(_articles(), pick=lambda: pick)
    response = client.get("/reader/random")
    assert (response.status_code, response.headers["location"]) == (303, article_url(title))
    assert response.headers["cache-control"] == "no-store"


def test_random_without_a_snapshot_is_503() -> None:
    assert _app(StubServed(None)).get("/reader/random").status_code == 503


def test_random_on_an_empty_store_is_404() -> None:
    served = StubServed(None)
    store = SimpleNamespace(random_title=lambda pick: None)
    served.lease = lambda: nullcontext(SimpleNamespace(store=store))  # type: ignore[method-assign]
    assert _app(served).get("/reader/random").status_code == 404


def test_static_stylesheet_is_served_as_css_with_nosniff(reader: TestClient) -> None:
    response = reader.get("/reader/static/reader.css")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/css; charset=utf-8"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "public, max-age=3600"


@pytest.mark.parametrize(
    "name", ["nothing.css", "..%2Fpages.py", "%2E%2E%2Fpages.py", "sub/reader.css", ""]
)
def test_static_any_other_name_is_404(reader: TestClient, name: str) -> None:
    response = reader.get(f"/reader/static/{name}")
    assert response.status_code == 404
    assert "def build_pages_router" not in response.text


def test_static_unknown_name_is_plain_text_that_shows_nothing_of_the_reader(
    reader: TestClient,
) -> None:
    response = reader.get("/reader/static/nothing.css")
    assert response.text == "Not found"
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["/reader/nothing-here", "/reader/wiki", "/reader/a/b/c"])
def test_reader_unknown_address_is_the_404_page(reader: TestClient, path: str) -> None:
    response = reader.get(path)
    assert response.status_code == 404
    assert "Page not found" in response.text
    assert response.headers["content-type"].startswith("text/html")


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    """Everything the service logged, extras included, without the test client's own lines."""
    return "\n".join(
        f"{record.getMessage()} {record.__dict__}"
        for record in caplog.records
        if not record.name.startswith(("httpx", "httpcore"))
    )


def test_search_logs_the_query_length_and_never_the_query(
    reader: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    reader.get("/reader/search", params={"q": "mooringmast"})
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "reader_search"]
    assert (record.levelname, record.name) == ("INFO", "wiki_mirror.reader")
    assert (record.query_chars, record.results) == (11, 1)
    assert (record.mode, record.used) == ("auto", "lexical")
    assert (record.request_id, record.client) == ("req-1", "tester")
    assert "mooringmast" not in _logged(caplog)


def test_article_view_logs_the_page_id_and_never_the_title(
    reader: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    reader.get("/reader/wiki/Zeppelin_airship")
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "reader_article"]
    assert (record.page_id, record.request_id, record.client) == (1, "req-1", "tester")
    assert "page_id=1" in record.getMessage()
    assert "Zeppelin" not in _logged(caplog)
