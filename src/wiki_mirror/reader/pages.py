"""The reader's pages: home, search, search lab, article, settings, errors and the stylesheet.

How it fits: `api` includes `build_pages_router`'s routes in the app, behind its guard, which
sets `request.state.request_id` and `request.state.client`. The routes lease the served snapshot
as `/v1/wiki/search` and `/v1/wiki/article` do, shape what they read into plain values
(`reader.article` for the body, `reader.prefs` for the browser's preferences) and answer through
`reader.templating.render`. The settings page shows a selection of the health report.

Design pointer: docs/ROADMAP.md "The reader".

Non-obvious constraints:

* **Sync routes**, like the API's: the store and the search are synchronous, and FastAPI runs
  them in its thread pool. Only the settings form is `async`, to read its body.
* **Nothing is written on the box.** Preferences live in the browser's cookie. Nothing here opens
  a connection of its own; a `semantic` or `hybrid` search embeds its query inside `WikiSearch`,
  as the API's does.
* **Automatic search is the reader's own** (`prefs.AUTO_MODE`, the default): it runs `hybrid`,
  and where that cannot be served it shows `lexical` results and says so. A method a person chose
  is never replaced by another.
* **Query text and titles are never logged**, and an invalid search is not echoed back.
* **`/reader/static/` is reachable without signing in** (the sign-in page uses the stylesheet),
  so it serves the files that are directly in `STATIC_DIR` by exact name and nothing else.
* **Every article link is made by `article_url`**, never in a template: a title may hold `/`,
  `?`, `%` or `#`.
* **Every page is made by `_render`**, so none can miss the browser's preferences.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, cast
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from wiki_mirror.reader.article import anchor_for, parse_article
from wiki_mirror.reader.forms import FormError, read_form
from wiki_mirror.reader.prefs import (
    AUTO_MODE,
    READER_MODES,
    RESULT_COUNTS,
    TEXT_SIZES,
    THEMES,
    Prefs,
    prefs_from_form,
    read_prefs,
    set_prefs_cookie,
)
from wiki_mirror.reader.templating import STATIC_DIR, render
from wiki_mirror.records import normalise_title, oldid_url
from wiki_mirror.search import (
    SEARCH_MODES,
    SearchMode,
    SearchReply,
    SearchResult,
    SemanticUnavailableError,
    WikiSearch,
)
from wiki_mirror.serving import ServedSnapshot
from wiki_mirror.text.indexed_text import SECTION_SEPARATOR

__all__ = ["article_url", "build_pages_router"]

logger = logging.getLogger("wiki_mirror.reader")

#: The longest query a search accepts, the limit of the API's `SearchBody.query`.
_MAX_QUERY_CHARS: Final = 500

#: Results in each column of the search lab: three columns of 20 would be too long to compare.
_LAB_RESULTS: Final = 10

#: What the pages call each of `SEARCH_MODES`.
_MODE_LABELS: Final = {"lexical": "Keyword", "semantic": "Semantic", "hybrid": "Hybrid"}

#: What the settings page calls each activity of a semantic run (`progress.ACTIVITIES`).
_ACTIVITY_STATES: Final = {
    "embed": "Embedding the corpus",
    "catch-up-apply": "Catching up to the new snapshot (applying changes)",
    "catch-up-verify": "Catching up to the new snapshot (verifying)",
    "repair": "Repairing",
}

#: What the settings page adds under a run that has stopped publishing its progress.
_STALLED_DETAIL: Final = (
    "The run may have stopped, or be between steps. On the box, wiki-mirror status and "
    "wiki-mirror logs embed say which."
)

#: What the pages say when Qdrant refuses or cannot be reached.
_INDEX_FAILED: Final = "The passage index could not answer"

#: Characters of a title that stay literal in an article's path. `?`, `#` and `%` must not be
#: here: they would end the path or be read as an escape.
_PATH_SAFE: Final = "/:@!$&'()*+,;=-._~"

#: Content types of the static files; anything else is sent as bytes a browser will not run.
_STATIC_TYPES: Final = {".css": "text/css; charset=utf-8"}

#: Sent with a static file. Unlike a page it may be cached: it holds nothing of a session.
_STATIC_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "public, max-age=3600",
}

#: Sent with the plain 404 for a static name that is not one of the files. Not cached, so a file
#: added by an update is found at once.
_STATIC_MISS_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}

#: For redirects that must not be remembered: a new random article, the freshly saved settings.
_NO_STORE: Final = {"Cache-Control": "no-store"}


@dataclass(frozen=True, slots=True)
class _Result:
    """One search result as a page shows it."""

    page_id: int
    title: str
    url: str
    section: str
    snippet: str
    score: float
    disambiguation: bool


@dataclass(frozen=True, slots=True)
class _Column:
    """One mode's answer in the search lab."""

    name: SearchMode
    label: str
    milliseconds: float
    results: tuple[_Result, ...]
    #: Why there are no results to show, or None when the mode answered.
    error: str | None


@dataclass(frozen=True, slots=True)
class _Status:
    """The part of the health report the settings page shows, every value ready to print."""

    status: str
    reasons: tuple[str, ...]
    snapshot: str
    articles: str
    passages: str
    modes: str
    #: Why not every mode is available; None when all are, or when which are is unknown.
    modes_reason: str | None


@dataclass(frozen=True, slots=True)
class _Progress:
    """How far a semantic run has got, every value ready to print."""

    #: The `<progress>` element's value, 0 to 100 with one decimal; None when there is none.
    value: str | None
    text: str
    #: The time left; None for a stalled run, which shows no estimate.
    remaining: str | None
    updated: str


@dataclass(frozen=True, slots=True)
class _Semantic:
    """What the settings page says about the semantic index, every value ready to print."""

    state: str
    #: A sentence about the state; None when it needs none.
    detail: str | None
    progress: _Progress | None
    #: None, as is `indexed`, when the report describes no semantic collection.
    passages: str | None
    indexed: str | None
    #: Whether to say how long Qdrant usually takes to index after a catch-up.
    indexing_note: bool


@dataclass(frozen=True, slots=True)
class _Choice:
    """One preference on the settings form, with its options."""

    name: str
    legend: str
    #: Each option as `(value, label, selected)`.
    options: tuple[tuple[str, str, bool], ...]


def article_url(title: str, section: str = "") -> str:
    """The reader's address for an article, the one place such a URL is made.

    Args:
        title: The article's title, spaces or underscores.
        section: A heading to jump to, as its text; empty for the top of the page.

    Returns:
        A path under `/reader/wiki/`, percent-encoded, with the heading's anchor as fragment.
    """
    url = "/reader/wiki/" + quote(title.replace(" ", "_"), safe=_PATH_SAFE)
    if section:
        url += "#" + quote(anchor_for(section), safe=_PATH_SAFE)
    return url


def _search_url(query: str, mode: str | None = None, *, fulltext: bool = False) -> str:
    """The address of a search.

    Args:
        query: What to search for.
        mode: The mode to name; None leaves it to the browser's preference.
        fulltext: Keep an exact title from going to its article.
    """
    fields = {"q": query}
    if mode is not None:
        fields["mode"] = mode
    if fulltext:
        fields["fulltext"] = "1"
    return "/reader/search?" + urlencode(fields)


def _result(result: SearchResult) -> _Result:
    """Shape a search reply's result, linking to the innermost heading of its section path."""
    heading = result.section.rsplit(SECTION_SEPARATOR, 1)[-1]
    return _Result(
        page_id=result.page_id,
        title=result.title,
        url=article_url(result.title, heading),
        section=result.section,
        snippet=result.snippet,
        score=result.score,
        disambiguation=result.disambiguation,
    )


def _prefs(request: Request) -> Prefs:
    """The preferences the request's cookie carries."""
    return read_prefs(request.headers.get("cookie", ""))


def _render(
    request: Request, name: str, context: Mapping[str, object], *, status: int = 200
) -> Response:
    """Make a page: the route's values plus what every page takes from the request."""
    return render(name, {**context, "prefs": _prefs(request)}, status=status)


def _error_page(
    request: Request,
    status: int,
    heading: str,
    message: str,
    *,
    link: tuple[str, str] | None = None,
) -> Response:
    """An error as a page.

    Args:
        request: The request being answered.
        status: The status the API would give for the same condition.
        heading: A few words naming the problem.
        message: A sentence about it; never the offending input.
        link: A way on, as `(url, text)`.
    """
    context = {"heading": heading, "message": message, "link": link}
    return _render(request, "error.html", context, status=status)


def _not_ready(request: Request) -> Response:
    """The page for a service that has no snapshot yet (the API's `not_ready`)."""
    return _error_page(
        request,
        503,
        "The mirror is not ready",
        "No snapshot is being served yet. Try again once a build has finished.",
    )


def _too_long(request: Request) -> Response:
    """The page for a search the API would refuse as invalid; it echoes nothing."""
    return _error_page(
        request,
        422,
        "That search cannot be run",
        f"A search is at most {_MAX_QUERY_CHARS} characters, "
        "by automatic, keyword, semantic or hybrid search.",
    )


def _log_unavailable(
    unavailable: SemanticUnavailableError, mode: str, request_id: str, client: str
) -> None:
    """Warn that a semantic search could not be served, as the API does; no query text."""
    logger.warning(
        "semantic search unavailable request=%s client=%s mode=%s kind=%s reason=%s",
        request_id,
        client,
        mode,
        unavailable.kind,
        unavailable.reason,
        extra={
            "component": "reader",
            "event": "semantic_unavailable",
            "request_id": request_id,
            "client": client,
            "mode": mode,
            "kind": unavailable.kind,
        },
    )


def _log_fallback(unavailable: SemanticUnavailableError, request_id: str, client: str) -> None:
    """Note that an automatic search fell back to keywords; no query text.

    At INFO and without the reason's sentence, unlike `_log_unavailable`: nobody asked for the
    method that is missing, and it is missing for every search during the monthly catch-up.
    """
    logger.info(
        "automatic search fell back request=%s client=%s kind=%s",
        request_id,
        client,
        unavailable.kind,
        extra={
            "component": "reader",
            "event": "reader_search_fallback",
            "request_id": request_id,
            "client": client,
            "kind": unavailable.kind,
        },
    )


def _search_chosen(
    search: WikiSearch, query: str, limit: int, chosen: str, request_id: str, client: str
) -> tuple[SearchReply, SearchMode, str | None]:
    """Run a search by the method the reader was asked for.

    Args:
        search: The served snapshot's search; the caller holds its lease.
        query: What to search for.
        limit: The most results to return.
        chosen: One of `READER_MODES`.
        request_id: The request's id, carried into the search's log lines.
        client: The signed-in client's name, for the log.

    Returns:
        The reply, the mode that answered, and why an automatic search fell back to keywords
        (None when it did not).

    Raises:
        SemanticUnavailableError: An explicitly chosen mode cannot be served. Never for
            `AUTO_MODE`.
    """
    if chosen != AUTO_MODE:
        # The caller checked `chosen` against `READER_MODES`, which mypy cannot follow.
        mode = cast("SearchMode", chosen)
        return search.search(query, limit, mode, request_id=request_id), mode, None
    try:
        return search.search(query, limit, "hybrid", request_id=request_id), "hybrid", None
    except SemanticUnavailableError as unavailable:
        _log_fallback(unavailable, request_id, client)
        reply = search.search(query, limit, "lexical", request_id=request_id)
        return reply, "lexical", unavailable.reason


def _log_index_error(request_id: str, client: str) -> None:
    """Record, with its traceback, that Qdrant could not answer. Call from an `except` block."""
    logger.exception(
        "the index refused the query request=%s client=%s",
        request_id,
        client,
        extra={
            "component": "reader",
            "event": "index_error",
            "request_id": request_id,
            "client": client,
        },
    )


def _lab_column(
    search: WikiSearch,
    query: str,
    mode: SearchMode,
    clock: Callable[[], float],
    request_id: str,
    client: str,
) -> _Column:
    """Run one mode for the search lab, timed; its failure becomes the column's reason."""
    results: tuple[_Result, ...] = ()
    error = None
    started = clock()
    try:
        reply = search.search(query, _LAB_RESULTS, mode, request_id=request_id)
        results = tuple(_result(result) for result in reply.results)
    except SemanticUnavailableError as unavailable:
        error = unavailable.reason
        _log_unavailable(unavailable, mode, request_id, client)
    except (UnexpectedResponse, ResponseHandlingException):
        # Caught per column, so that one mode's failure does not hide what the others found.
        error = _INDEX_FAILED.lower()
        _log_index_error(request_id, client)
    milliseconds = (clock() - started) * 1000
    return _Column(mode, _MODE_LABELS[mode], milliseconds, results, error)


def _agreement(columns: Sequence[_Column]) -> list[dict[str, object]]:
    """The lab's columns, each result marked with the other modes that found its article."""
    found = {column.label: {r.page_id for r in column.results} for column in columns}
    return [
        {
            "label": column.label,
            "milliseconds": column.milliseconds,
            "error": column.error,
            "results": [
                (
                    result,
                    [
                        label
                        for label, pages in found.items()
                        if label != column.label and result.page_id in pages
                    ],
                )
                for result in column.results
            ],
        }
        for column in columns
    ]


def _count(value: object) -> str:
    """A count from the health report with thousands separators, or `unknown`."""
    # A bool is an int to Python, and "1 article" for True would be a made-up number.
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return "unknown"


def _text(value: object) -> str:
    """A string from the health report, or `unknown`."""
    return value if isinstance(value, str) and value else "unknown"


def _status_view(report: Mapping[str, Any], served_reason: Callable[[], str | None]) -> _Status:
    """Pick the settings page's selection out of a health report, whatever it holds or lacks.

    Args:
        report: The body of `/v1/wiki/health`.
        served_reason: Why the served snapshot has no semantic search; asked only when the
            report gives no reason, which it does not when there is no semantic index at all.
    """
    reasons = report.get("reasons")
    modes = report.get("search_modes")
    names = "unknown"
    reason = None
    if isinstance(modes, list):
        known = [name for name in SEARCH_MODES if name in modes]
        names = ", ".join(_MODE_LABELS[name] for name in known) or "none"
        if len(known) < len(SEARCH_MODES):
            semantic = report.get("semantic")
            given = semantic.get("searchable_reason") if isinstance(semantic, dict) else None
            reason = given if isinstance(given, str) and given else _text(served_reason())
    return _Status(
        status=_text(report.get("status")),
        reasons=tuple(item for item in reasons if isinstance(item, str))
        if isinstance(reasons, list)
        else (),
        snapshot=_text(report.get("snapshot")),
        articles=_count(report.get("articles")),
        passages=_count(report.get("passages")),
        modes=names,
        modes_reason=reason,
    )


def _natural(value: object) -> int | None:
    """A whole number from the health report that is not negative, or None."""
    # As in `_count`, a bool is not a number here.
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _duration(seconds: object) -> str:
    """A time left in seconds as `1d 3h`, `5h 12m`, `7m` or `under a minute`.

    Args:
        seconds: The report's `eta_seconds`; None means the run has no estimate yet.
    """
    if seconds is None:
        return "not known yet"
    if (
        not isinstance(seconds, int | float)
        or isinstance(seconds, bool)
        or not 0 <= seconds < float("inf")
    ):
        return "unknown"
    minutes = int(seconds) // 60
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def _utc_time(value: object) -> str:
    """A report's ISO time as `2026-12-29 14:02 UTC`, or `unknown`."""
    if not isinstance(value, str):
        return "unknown"
    try:
        moment = datetime.fromisoformat(value)
        # The report's times are UTC; one that names no zone is not the box's local time.
        moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    except (ValueError, OverflowError):
        return "unknown"
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def _progress_view(progress: Mapping[str, Any], *, stalled: bool) -> _Progress:
    """Shape the report's `semantic_progress` for printing.

    Args:
        progress: The block, whose activity the caller has recognised.
        stalled: Whether the run has stopped publishing, which leaves out the estimate.
    """
    value = None
    percent = progress.get("percent")
    # The range test also refuses NaN and infinity.
    if (
        isinstance(percent, int | float)
        and not isinstance(percent, bool)
        and 0 <= percent <= 100
    ):
        value = f"{percent:.1f}"
    counts = (
        f"{_count(progress.get('done'))} of {_count(progress.get('total'))} "
        f"{_text(progress.get('unit'))}"
    )
    return _Progress(
        value=value,
        text=f"{'unknown' if value is None else value + '%'} ({counts})",
        remaining=None if stalled else _duration(progress.get("eta_seconds")),
        updated=_utc_time(progress.get("updated_at")),
    )


def _semantic_view(
    report: Mapping[str, Any], served_reason: Callable[[], str | None]
) -> _Semantic:
    """Pick the semantic index's state out of a health report, whatever it holds or lacks.

    A run's progress comes first, then what the collection itself says.

    Args:
        report: The body of `/v1/wiki/health`.
        served_reason: Why the served snapshot has no semantic search; asked only when the
            report gives no reason.
    """
    block = report.get("semantic")
    semantic = block if isinstance(block, dict) else None
    passages = indexed = None
    points = vectors = None
    if semantic is not None:
        points = _natural(semantic.get("points"))
        vectors = _natural(semantic.get("indexed_vectors"))
        passages = _count(points)
        indexed = "unknown"
        if points and vectors is not None:
            # Capped before dividing, as health caps its own percent.
            percent = 100.0 if vectors >= points else 100 * vectors / points
            indexed = f"{percent:.1f}% ({vectors:,} of {points:,})"
    state = "Not available"
    detail = None
    progress = None
    indexing_note = False
    running = report.get("semantic_progress")
    activity = running.get("activity") if isinstance(running, dict) else None
    if isinstance(running, dict) and isinstance(activity, str) and activity in _ACTIVITY_STATES:
        stalled = running.get("stalled") is True
        progress = _progress_view(running, stalled=stalled)
        state = _ACTIVITY_STATES[activity]
        if stalled:
            state = f"No progress since {progress.updated}"
            detail = _STALLED_DETAIL
    elif semantic is not None:
        modes = report.get("search_modes")
        if isinstance(modes, list) and "semantic" in modes:
            state = "Ready"
        else:
            state = "Not searchable now"
            given = semantic.get("searchable_reason")
            detail = given if isinstance(given, str) and given else _text(served_reason())
            indexing_note = points is not None and vectors is not None and vectors < points
    else:
        detail = _text(served_reason())
    return _Semantic(state, detail, progress, passages, indexed, indexing_note)


def _choices(prefs: Prefs) -> list[_Choice]:
    """The settings form's four preferences, with the current values selected."""

    def options(
        current: str, pairs: Sequence[tuple[str, str]]
    ) -> tuple[tuple[str, str, bool], ...]:
        return tuple((value, label, value == current) for value, label in pairs)

    return [
        _Choice(
            "theme",
            "Theme",
            options(prefs.theme, [(value, value.capitalize()) for value in THEMES]),
        ),
        _Choice(
            "text_size",
            "Text size",
            options(prefs.text_size, [(value, value.capitalize()) for value in TEXT_SIZES]),
        ),
        _Choice(
            "mode",
            "Search method",
            options(
                prefs.mode, [(AUTO_MODE, "Automatic (recommended)"), *_MODE_LABELS.items()]
            ),
        ),
        _Choice(
            "results",
            "Results per search",
            options(str(prefs.results), [(str(n), str(n)) for n in RESULT_COUNTS]),
        ),
    ]


def build_pages_router(
    served: ServedSnapshot,
    health_source: Callable[[], dict[str, Any]],
    *,
    clock: Callable[[], float] = time.perf_counter,
    pick: Callable[[], float] = random.random,
) -> APIRouter:
    """The reader's page and stylesheet routes over `served`.

    Args:
        served: The snapshot holder the API's routes use.
        health_source: Produces the `/v1/wiki/health` body, for the settings page.
        clock: Seconds, for the search lab's latencies; tests inject theirs.
        pick: A number in [0, 1) for a random article; tests inject theirs.

    Returns:
        A router with absolute `/reader` paths, to be included without a prefix.
    """
    router = APIRouter()
    # Listed once: a request can then only name a file that was there, never spell a path.
    static_files = frozenset(path.name for path in STATIC_DIR.iterdir() if path.is_file())

    def served_reason() -> str | None:
        """Why the snapshot being served has no semantic search, if it says."""
        with served.lease() as serving:
            return serving.search.semantic_reason if serving is not None else None

    @router.get("/reader")
    def root_route() -> Response:
        """Send the bare prefix to the home page, permanently."""
        return RedirectResponse("/reader/", status_code=308)

    @router.get("/reader/")
    def home_route(request: Request) -> Response:
        """The search box and the snapshot's date."""
        with served.lease() as serving:
            if serving is None:
                return _not_ready(request)
            snapshot = serving.store.snapshot.date
        return _render(request, "home.html", {"snapshot": snapshot})

    @router.get("/reader/search")
    def search_route(
        request: Request, q: str = "", mode: str | None = None, fulltext: str = ""
    ) -> Response:
        """Go to the article an exact title names, else show ranked results."""
        request_id: str = request.state.request_id
        client: str = request.state.client
        prefs = _prefs(request)
        if not q.strip():
            return RedirectResponse("/reader/", status_code=303)
        chosen = prefs.mode if mode is None else mode
        if len(q) > _MAX_QUERY_CHARS or chosen not in READER_MODES:
            return _too_long(request)
        full = fulltext == "1"
        results: list[_Result] = []
        used: SearchMode | None = None
        fallback: str | None = None
        reason: str | None = None
        try:
            with served.lease() as serving:
                if serving is None:
                    return _not_ready(request)
                if not full:
                    exact = serving.store.by_title(q)
                    if exact is not None:
                        return RedirectResponse(article_url(exact.title), status_code=303)
                reply, used, fallback = _search_chosen(
                    serving.search, q, prefs.results, chosen, request_id, client
                )
                results = [_result(result) for result in reply.results]
        except SemanticUnavailableError as unavailable:
            # As the API: the reason, and never keyword results under another mode's name.
            reason = unavailable.reason
            _log_unavailable(unavailable, chosen, request_id, client)
        except (UnexpectedResponse, ResponseHandlingException):
            _log_index_error(request_id, client)
            return _error_page(
                request, 503, "Search is unavailable", f"{_INDEX_FAILED}. Try again shortly."
            )
        else:
            logger.info(
                "search request=%s client=%s mode=%s used=%s query_chars=%d results=%d",
                request_id,
                client,
                chosen,
                used,
                len(q),
                len(results),
                extra={
                    "component": "reader",
                    "event": "reader_search",
                    "request_id": request_id,
                    "client": client,
                    "mode": chosen,
                    "used": used,
                    "query_chars": len(q),
                    "results": len(results),
                },
            )
        return _render(
            request,
            "search.html",
            {
                "query": q,
                "mode": chosen,
                "mode_label": _MODE_LABELS.get(chosen, ""),
                "used": used,
                "fallback": fallback,
                "results": results,
                "unavailable": reason,
                "auto_url": _search_url(q, AUTO_MODE, fulltext=full),
                "lab_url": "/reader/lab?" + urlencode({"q": q}),
            },
            status=200 if reason is None else 503,
        )

    @router.get("/reader/lab")
    def lab_route(request: Request, q: str = "") -> Response:
        """One question through every mode, side by side."""
        request_id: str = request.state.request_id
        client: str = request.state.client
        if not q.strip():
            return _render(request, "lab.html", {"query": "", "columns": []})
        if len(q) > _MAX_QUERY_CHARS:
            return _too_long(request)
        with served.lease() as serving:
            if serving is None:
                return _not_ready(request)
            # One after another: run together they would contend and blur each other's latency.
            columns = [
                _lab_column(
                    serving.search, q, cast("SearchMode", mode), clock, request_id, client
                )
                for mode in SEARCH_MODES
            ]
        counts = {
            f"{column.name}_results": -1 if column.error is not None else len(column.results)
            for column in columns
        }
        logger.info(
            "lab request=%s client=%s query_chars=%d lexical=%d semantic=%d hybrid=%d",
            request_id,
            client,
            len(q),
            *counts.values(),
            extra={
                "component": "reader",
                "event": "reader_lab",
                "request_id": request_id,
                "client": client,
                "query_chars": len(q),
                **counts,
            },
        )
        return _render(request, "lab.html", {"query": q, "columns": _agreement(columns)})

    @router.get("/reader/random")
    def random_route(request: Request) -> Response:
        """On to some article."""
        with served.lease() as serving:
            if serving is None:
                return _not_ready(request)
            title = serving.store.random_title(pick())
        if title is None:
            return _error_page(request, 404, "No articles", "The mirror holds no articles.")
        return RedirectResponse(article_url(title), status_code=303, headers=_NO_STORE)

    @router.get("/reader/settings")
    def settings_route(request: Request) -> Response:
        """Preferences, the mirror's status and the tools."""
        status = None
        semantic = None
        try:
            report = health_source()
            status = _status_view(report, served_reason)
            semantic = _semantic_view(report, served_reason)
        except Exception:
            # Deliberately broad: the preferences and tools must stay usable whatever is wrong
            # with the report, and the page says that it is missing.
            request_id: str = request.state.request_id
            logger.exception(
                "health report failed request=%s",
                request_id,
                extra={
                    "component": "reader",
                    "event": "reader_health_error",
                    "request_id": request_id,
                    "client": request.state.client,
                },
            )
        context = {
            "choices": _choices(_prefs(request)),
            "status": status,
            "semantic": semantic,
        }
        return _render(request, "settings.html", context)

    @router.post("/reader/settings")
    async def save_settings_route(request: Request) -> Response:
        """Save the preferences in the browser's cookie and show the page again."""
        try:
            fields = await read_form(request)
        except FormError:
            return _error_page(
                request, 400, "Settings not saved", "The form that was sent could not be read."
            )
        response = RedirectResponse("/reader/settings", status_code=303, headers=_NO_STORE)
        set_prefs_cookie(response, request, prefs_from_form(fields))
        return response

    @router.get("/reader/wiki/{title:path}")
    def article_route(title: str, request: Request) -> Response:
        """One article, found by title or redirect."""
        request_id: str = request.state.request_id
        client: str = request.state.client
        with served.lease() as serving:
            if serving is None:
                return _not_ready(request)
            article = serving.store.by_title(title)
            snapshot = serving.store.snapshot.date
        requested = normalise_title(title)
        if article is None:
            link = None
            if requested:
                # Cut to what a search accepts, so the link never leads to a 422.
                url = _search_url(requested[:_MAX_QUERY_CHARS], fulltext=True)
                link = (url, f"Search for pages containing “{requested}”")
            return _error_page(
                request,
                404,
                "Article not found",
                "The mirror has no article with this title.",
                link=link,
            )
        logger.info(
            "article request=%s client=%s page_id=%d",
            request_id,
            client,
            article.page_id,
            extra={
                "component": "reader",
                "event": "reader_article",
                "request_id": request_id,
                "client": client,
                "page_id": article.page_id,
            },
        )
        return _render(
            request,
            "article.html",
            {
                "article": article,
                "body": parse_article(article.text),
                "redirected_from": requested if requested != article.title else None,
                "snapshot": snapshot,
                "revision_url": oldid_url(article.title, article.revision_id),
            },
        )

    # `:path`, so that a nested or escaped name is answered here, by the same refusal as any
    # other unknown one.
    @router.get("/reader/static/{name:path}")
    def static_route(name: str) -> Response:
        """One of the reader's fixed files."""
        if name not in static_files:
            # Plain text, not the error page: this path needs no key, and someone who has not
            # signed in is shown nothing of the reader's layout.
            return PlainTextResponse("Not found", status_code=404, headers=_STATIC_MISS_HEADERS)
        path = STATIC_DIR / name
        return Response(
            path.read_bytes(),
            media_type=_STATIC_TYPES.get(path.suffix, "application/octet-stream"),
            headers=_STATIC_HEADERS,
        )

    # Registered last, so every route above wins: a signed-in person who follows a dead reader
    # link gets a page rather than the API's JSON 404. Someone who is not signed in never arrives
    # here; the guard sends them to sign in first.
    @router.get("/reader/{rest:path}")
    def unknown_route(request: Request) -> Response:
        """Any other reader address: the 404 page."""
        return _error_page(request, 404, "Page not found", "The reader has no page here.")

    return router
