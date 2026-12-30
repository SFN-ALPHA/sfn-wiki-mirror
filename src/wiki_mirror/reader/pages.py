"""The reader's pages and images, from the home page to `/reader/media/` and the stylesheet.

That is: home, search, search lab, article, settings, errors, the two image tools, the images and
the static files.

How it fits: `api` includes `build_pages_router`'s routes in the app, behind its guard, which
sets `request.state.request_id` and `request.state.client`. The routes lease the served snapshot
as `/v1/wiki/search` and `/v1/wiki/article` do, shape what they read into plain values
(`reader.article` for the text view's body, `reader.prefs` for the browser's preferences) and
answer through `reader.templating.render`. An article's page view comes from the snapshot's pages
file (`pagestore`), its images from the image cache (`mediacache`, filled by another process that
is told what was viewed) or from Wikimedia by redirect. The settings page shows a selection of
the health report, of the pages pass's state (`pagebuild`) and of the fetcher's statistics.

Design pointer: docs/ROADMAP.md "The reader", "Phase 2: real pages" and "Phase 3: images".

Non-obvious constraints:

* **Sync routes**, like the API's: the store and the search are synchronous, and FastAPI runs
  them in its thread pool. Only the routes that read a form are `async`.
* **Nothing is written on the box.** Preferences live in the browser's cookie. Nothing here opens
  a connection of its own (the notifier sends datagrams to a local socket); a `semantic` or
  `hybrid` search embeds its query inside `WikiSearch`, as the API's does.
* **A `GET` another site can trigger must do nothing on its own account** (D19): see
  `_is_image_fetch` for what an image request tells the fetcher, and why.
* **One value reaches a template as markup**, an article's stored page, wrapped in `_page_view`
  and nowhere else.
* **No image name, path or address is logged**, and none of a page's images one by one.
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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from markupsafe import Markup
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from selectolax.lexbor import LexborHTMLParser
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from wiki_mirror.mediacache import MediaNotifier, read_cached, read_media_stats
from wiki_mirror.mediaurl import (
    MEDIA_PREFIX,
    MediaRef,
    content_type,
    from_local,
    upstream_url,
)
from wiki_mirror.pagebuild import read_pages_state
from wiki_mirror.pagehtml import MIN_SERVED_CLEANER_VERSION
from wiki_mirror.pagestore import (
    PageStoreError,
    StoredPage,
    pages_info,
    pages_path,
    read_page,
)

# `_contents` is the one rule that nests headings, shared so that both views list them alike.
from wiki_mirror.reader.article import Heading, _contents, anchor_for, parse_article
from wiki_mirror.reader.forms import FormError, read_form
from wiki_mirror.reader.prefs import (
    AUTO_MODE,
    IMAGE_CHOICES,
    READER_MODES,
    RESULT_COUNTS,
    TEXT_SIZES,
    THEMES,
    Prefs,
    prefs_from_form,
    read_prefs,
    set_prefs_cookie,
)
from wiki_mirror.reader.templating import STATIC_DIR, Policy, render
from wiki_mirror.records import Article, SnapshotMeta, normalise_title, oldid_url
from wiki_mirror.search import (
    SEARCH_MODES,
    SearchBusyError,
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

#: Sent with the plain 404 for a static name that is not one of the files, or an image that is not
#: shown. Not cached, so a file added by an update, or an image once allowed, is found at once.
_PLAIN_MISS_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}

#: For redirects that must not be remembered: a new random article, the freshly saved settings.
_NO_STORE: Final = {"Cache-Control": "no-store"}

#: Sent with a cached image. `private`: it was fetched for a signed-in browser. `no-cache`: every
#: view comes back to the route, so a refreshed copy shows at once and the fetcher hears of each
#: view, which orders eviction and the monthly re-check; the box is on the LAN and the files are
#: small. The policy leaves a file that is opened as a document unable to do anything.
_MEDIA_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-cache",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}

#: Sent with the redirect to Wikimedia. `no-store`: the next view must ask again, so that a copy
#: made meanwhile is used. `origin`: Wikimedia sees this site's origin and never the article's
#: address; a request with no referrer at all is reported to draw throttling.
_REDIRECT_HEADERS: Final = {"Cache-Control": "no-store", "Referrer-Policy": "origin"}

#: What the text view says under the title about why it is not the page view.
_NOT_BUILT: Final = (
    "Shown as text: this snapshot's article pages have not been built yet. Images and links "
    "come with them."
)
_UNUSABLE: Final = (
    "Shown as text: this snapshot's article pages cannot be used and have to be built again."
)
_NO_PAGE: Final = "Shown as text: there is no stored page for this article."

#: What the page view calls its link to the text view.
_TEXT_VIEW: Final = "Text view (what agents read)"

#: What the settings page says about a snapshot whose pages are not there to be shown.
_BUILD_HINT: Final = "Text view only. Run wiki-mirror pages-now on the box to build them."

#: A running pages pass that has not written its state for this long is reported as stopped: it
#: writes after every chunk, a few minutes apart at most with five workers (measured 2026-12-30:
#: 449 chunks in 4 h 41 min, about 190 s of CPU a chunk, the workers finishing in groups), and a
#: stopped unit leaves the state saying "running".
_PAGES_STALL: Final = timedelta(minutes=30)

#: The most images one "refresh" asks the fetcher for, far above an article's (about six on
#: average, docs/ROADMAP.md "Phase 3: images"). What bounds it is the sender's own socket buffer
#: (212,992 bytes), which fills before the fetcher's queue of 512 datagrams: with the fetcher
#: busy, 278 of 500 got through, and 93 of 500 with long names.
_MAX_REFRESH: Final = 90

#: What the settings form calls each of `IMAGE_CHOICES`.
_IMAGE_LABELS: Final = {
    "on": "Local copies, and Wikimedia for the rest",
    "local": "Local copies only",
    "off": "No images",
}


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


@dataclass(frozen=True, slots=True)
class _Pages:
    """What the settings page says about article pages, every value ready to print."""

    #: Whether the served snapshot has its pages, as a sentence.
    pages: str
    #: What a pass is doing or how it ended; None, as are the four after it, when there is
    #: nothing to say about one.
    pass_state: str | None = None
    #: The `<progress>` element's value, 0 to 100 with one decimal.
    value: str | None = None
    progress: str | None = None
    error: str | None = None
    updated: str | None = None


@dataclass(frozen=True, slots=True)
class _Images:
    """What the settings page says about the image fetcher, every value ready to print."""

    state: str
    #: Why the fetcher is off; None otherwise.
    detail: str | None = None
    #: The counts as `(label, value)`; empty without statistics.
    counts: tuple[tuple[str, str], ...] = ()
    #: The `<progress>` element's value, 0 to 100 with one decimal.
    cache_value: str | None = None
    #: The cache's size against its cap; None without statistics.
    cache: str | None = None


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
    request: Request,
    name: str,
    context: Mapping[str, object],
    *,
    status: int = 200,
    policy: Policy = Policy.STRICT,
) -> Response:
    """Make a page: the route's values plus what every page takes from the request."""
    return render(name, {**context, "prefs": _prefs(request)}, status=status, policy=policy)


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


def _log_busy(mode: str, request_id: str, client: str) -> None:
    """Warn that a search was refused as busy, as the API does; no query text."""
    logger.warning(
        "search refused as busy request=%s client=%s mode=%s",
        request_id,
        client,
        mode,
        extra={
            "component": "reader",
            "event": "search_busy",
            "request_id": request_id,
            "client": client,
            "mode": mode,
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
    except SearchBusyError as busy:
        error = busy.reason
        _log_busy(mode, request_id, client)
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


def _silent_too_long(updated_at: object, now: datetime) -> bool:
    """Whether a pass's last write is older than `_PAGES_STALL`; a time that cannot be read is."""
    if not isinstance(updated_at, str):
        return True
    try:
        moment = datetime.fromisoformat(updated_at)
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return now - moment > _PAGES_STALL


def _pages_view(served: ServedSnapshot, data_dir: Path, now: datetime) -> _Pages:
    """Whether the served snapshot has its article pages, and what a pages pass is doing.

    Args:
        served: The snapshot holder.
        data_dir: The service's local data directory.
        now: The time, to tell a running pass from one that has stopped.
    """
    with served.lease() as serving:
        snapshot = serving.store.snapshot if serving is not None else None
    info = None
    broken = False
    if snapshot is not None:
        try:
            info = pages_info(pages_path(data_dir, snapshot))
        except PageStoreError:
            broken = True
    built = info is not None and info.cleaner_version >= MIN_SERVED_CLEANER_VERSION
    state = read_pages_state(data_dir)
    running = state.phase == "running"
    stalled = running and _silent_too_long(state.updated_at, now)
    if snapshot is None:
        pages = "No snapshot is being served yet."
    elif broken:
        pages = (
            "The pages file of this snapshot cannot be used. Run wiki-mirror pages-now on the box "
            "to build it again."
        )
    elif built and info is not None:
        pages = f"Built for the snapshot of {snapshot.date} (articles: {info.pages:,})."
    elif running and not stalled:
        pages = "Text view only until the pass that is running finishes."
    else:
        pages = _BUILD_HINT
    error = None
    if state.phase == "failed":
        pass_state = f"The last pass failed (snapshot of {_text(state.snapshot_date)})"
        error = _text(state.error)
    elif stalled:
        pass_state = f"No progress since {_utc_time(state.updated_at)}"
    elif running:
        pass_state = f"Being built for the snapshot of {_text(state.snapshot_date)}"
    elif state.error:
        # The state file is there but cannot be read; `read_pages_state` says so.
        pass_state, error = "Unknown", _text(state.error)
    else:
        return _Pages(pages)
    value = progress = None
    done, total = _natural(state.chunks_done), _natural(state.chunks_total)
    if running:
        progress = f"{_count(done)} of {_count(total)} chunks"
        if done is not None and total and done <= total:
            value = f"{100 * done / total:.1f}"
    return _Pages(pages, pass_state, value, progress, error, _utc_time(state.updated_at))


def _size(number: int) -> str:
    """A number of bytes as `512 bytes`, `1.5 KB`, `3.2 MB` or `20.0 GB` (1024 each)."""
    # The statistics are written by the fetcher's user, and nothing bounds a JSON integer there:
    # one past a float's range must not turn the settings page into an error.
    number = min(number, 2**63)
    if number < 1024:
        return f"{number} bytes"
    size = number / 1024
    for unit in ("KB", "MB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:,.1f} GB"


def _images_view(stats: Mapping[str, Any] | None) -> _Images:
    """Shape the fetcher's statistics for printing.

    Args:
        stats: What `mediacache.read_media_stats` returned, which has checked every type.
    """
    if stats is None:
        return _Images("Not running")
    state, detail = "Running", None
    if stats["state"] == "paused":
        state = f"Paused until {_utc_time(stats['paused_until'])}"
    elif stats["state"] == "off":
        state, detail = "Off", _text(stats["reason"])
    throttled = stats["last_throttle_at"]
    downloaded = f"{_count(stats['downloaded_files'])} files, {_size(stats['downloaded_bytes'])}"
    counts = (
        ("Articles viewed", _count(stats["articles_viewed"])),
        ("Images shown from this box", _count(stats["images_local"])),
        ("Images shown from Wikimedia", _count(stats["images_remote"])),
        ("Downloaded", downloaded),
        ("Re-checked", _count(stats["rechecked"])),
        ("Updated", _count(stats["updated"])),
        ("Removed upstream", _count(stats["removed_upstream"])),
        ("Removed to stay under the cap", _count(stats["evicted"])),
        ("Failures", _count(stats["failures"])),
        ("Waiting to be fetched", _count(stats["queue_length"])),
        ("Last throttled by Wikimedia", "never" if throttled is None else _utc_time(throttled)),
        ("Last report", _utc_time(stats["updated_at"])),
    )
    used, cap = stats["cache_bytes"], stats["cap_bytes"]
    # Whole-number arithmetic until the share is at most 1000, for the reason given in `_size`.
    value = f"{min(1000, 1000 * used // cap) / 10:.1f}" if cap else None
    files = _count(stats["cache_files"])
    cache = f"{_size(used)} of {_size(cap)} ({files} files)"
    return _Images(state, detail, counts, value, cache)


def _stored_page(
    data_dir: Path, snapshot: SnapshotMeta, article: Article, request_id: str
) -> tuple[StoredPage | None, str | None]:
    """The article's stored page when it may be shown, else the line saying why it may not.

    A page is shown only when it is of the revision the text is, so that both views say the same,
    and when the cleaner that wrote it is still served (`pagehtml.MIN_SERVED_CLEANER_VERSION`):
    the page is sent as markup.

    Args:
        data_dir: The service's local data directory.
        snapshot: The served snapshot's description.
        article: The article the store holds.
        request_id: The request's id, for the log.

    Returns:
        The page and None, or None and one of `_NOT_BUILT`, `_UNUSABLE` and `_NO_PAGE`.
    """
    path = pages_path(data_dir, snapshot)
    try:
        page = read_page(path, article.page_id)
    except PageStoreError as exc:
        # The class of what went wrong underneath; no message, no title.
        kind = type(exc.__context__ or exc).__name__
        logger.warning(
            "pages file unusable request=%s error=%s",
            request_id,
            kind,
            extra={
                "component": "reader",
                "event": "reader_pages_unusable",
                "request_id": request_id,
                "kind": kind,
            },
        )
        return None, _UNUSABLE
    if page is None:
        return None, _NO_PAGE if path.is_file() else _NOT_BUILT
    if page.cleaner_version < MIN_SERVED_CLEANER_VERSION:
        return None, _UNUSABLE
    if page.revision_id != article.revision_id:
        return None, _NO_PAGE
    return page, None


def _page_view(page: StoredPage) -> dict[str, object]:
    """What `page.html` takes from a stored page that `_stored_page` allowed to be shown."""
    return {
        "contents": _contents([Heading(s.level, s.text, s.anchor) for s in page.contents]),
        # The one value any template is given as markup. It is safe to send as it is: `pagehtml`
        # wrote every byte of it from an allow-list, and `_stored_page` has checked that the
        # cleaner that wrote the file is still served. Nothing else may ever be wrapped here.
        "html": Markup(page.html),  # noqa: S704 - the reason is given just above
    }


def _page_images(html: str) -> list[MediaRef]:
    """The images a cleaned page shows, each once, in page order, at most `_MAX_REFRESH`.

    `pagehtml` writes their addresses only as the `src` and `srcset` of an `img`. The page is
    parsed rather than searched: an article's text can spell such an attribute, and only an
    element's is one.
    """
    found: dict[MediaRef, None] = {}
    for image in LexborHTMLParser(html).css("img"):
        attributes = image.attributes
        # A `srcset` is `address density, ...`; no address holds a space or a comma (`mediaurl`).
        candidates = (attributes.get("srcset") or "").split(", ")
        for candidate in (attributes.get("src") or "", *candidates):
            address = candidate.partition(" ")[0]
            if address.startswith(MEDIA_PREFIX):
                ref = from_local(address.removeprefix(MEDIA_PREFIX))
                if ref is not None:
                    found[ref] = None
    return list(found)[:_MAX_REFRESH]


def _sent_media_path(request: Request, decoded: str) -> str:
    """What follows `/reader/media/` in the path as the client sent it, without the query.

    `from_local` reads a `?` as part of a file name, so the query must not be passed to it. In a
    path a file name's `?` arrives as `%3F`, so a literal one can only begin a query.

    Args:
        request: The request; its `raw_path` is what was sent.
        decoded: The route's parameter, used only when the server gives no raw path.

    Returns:
        The path; empty, which names no image, when the raw path is not ASCII or does not hold
        the prefix as it is written.
    """
    raw = request.scope.get("raw_path")
    if not raw:
        return decoded
    try:
        path = raw.split(b"?", 1)[0].decode("ascii")
    except UnicodeDecodeError:
        return ""
    return str(path.partition(MEDIA_PREFIX)[2])


def _is_image_fetch(request: Request) -> bool:
    """Whether an image request may be reported to the fetcher: an image load, not a navigation.

    A reader `GET` must have no side effect another site can trigger (D19). The sign-in cookie is
    `SameSite=Lax`, so another site's `<img>`, `fetch` or form `POST` arrives without it and never
    reaches this route. The one cross-site request that carries the cookie is a top-level
    navigation (a link), and a browser sends `Accept: text/html,...` with every navigation and
    gives a page no way to change that. So nothing another site can make a signed-in browser do
    to an image address tells the fetcher anything. (`Sec-Fetch-Dest` would say it more directly,
    but browsers omit it on plain-http LAN origins, which is how this service is deployed.)

    Three things are outside that. A link can still open an article, whose own images this site's
    page then loads: that is a view, and is counted as one. Chrome's `<link rel=prerender>` is a
    second cross-site request that carries the cookie, with no click: it sends `text/html`, so
    images are safe from it, but an article it prerenders counts in "Articles viewed". And any
    page of the same *site* (another port of this host, or a sibling host under the same domain)
    does send the cookie with its images; the most it achieves is a copy in the bounded cache.

    A missing `Accept` counts as a navigation. `*/*` alone does not: no browser navigates with
    only that, and an image load may send no more.
    """
    accept = request.headers.get("accept", "")
    return bool(accept) and "text/html" not in accept.lower()


def _plain_not_found() -> Response:
    """The plain 404 of the static files and the images.

    Not the error page: a static name needs no key, and an image request draws no page.
    """
    return PlainTextResponse("Not found", status_code=404, headers=_PLAIN_MISS_HEADERS)


def _article_not_found(request: Request, requested: str) -> Response:
    """The 404 page for a title the mirror does not hold, with a search for it.

    Args:
        request: The request being answered.
        requested: The title, normalised; empty when the address named none.
    """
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


def _choices(prefs: Prefs) -> list[_Choice]:
    """The settings form's five preferences, with the current values selected."""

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
        _Choice(
            "images",
            "Images",
            options(prefs.images, [(value, _IMAGE_LABELS[value]) for value in IMAGE_CHOICES]),
        ),
    ]


def build_pages_router(
    served: ServedSnapshot,
    health_source: Callable[[], dict[str, Any]],
    *,
    data_dir: Path,
    notifier: MediaNotifier,
    clock: Callable[[], float] = time.perf_counter,
    pick: Callable[[], float] = random.random,
    utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> APIRouter:
    """The reader's page, image, tool and stylesheet routes over `served`.

    Args:
        served: The snapshot holder the API's routes use.
        health_source: Produces the `/v1/wiki/health` body, for the settings page.
        data_dir: The service's local data directory: pages files, cached images, statistics.
            It is only read.
        notifier: Tells the image fetcher what was viewed; the caller owns and closes it.
        clock: Seconds, for the search lab's latencies; tests inject theirs.
        pick: A number in [0, 1) for a random article; tests inject theirs.
        utc_now: The time, to tell whether a pages pass has stopped; tests inject theirs.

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
        except SearchBusyError as busy:
            # An automatic search does not fall back here: a second query would add to the load.
            _log_busy(chosen, request_id, client)
            return _error_page(request, 503, "Search is busy", f"{busy.reason.capitalize()}.")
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
            "pages": _pages_view(served, data_dir, utc_now()),
            "images": _images_view(read_media_stats(data_dir)),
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
    def article_route(title: str, request: Request, view: str = "") -> Response:
        """One article, found by title or redirect: its page, or its text with `?view=text`."""
        request_id: str = request.state.request_id
        client: str = request.state.client
        with served.lease() as serving:
            if serving is None:
                return _not_ready(request)
            article = serving.store.by_title(title)
            snapshot = serving.store.snapshot
        requested = normalise_title(title)
        if article is None:
            return _article_not_found(request, requested)
        stored, why = _stored_page(data_dir, snapshot, article, request_id)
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
        url = article_url(article.title)
        context: dict[str, object] = {
            "article": article,
            "redirected_from": requested if requested != article.title else None,
            "snapshot": snapshot.date,
            "revision_url": oldid_url(article.title, article.revision_id),
        }
        if stored is not None and view != "text":
            context |= _page_view(stored)
            context |= {"view_note": None, "view_link": (f"{url}?view=text", _TEXT_VIEW)}
            # Only this view, and only when asked for, may load images from Wikimedia.
            remote = _prefs(request).images == "on"
            policy = Policy.WIKIMEDIA_IMAGES if remote else Policy.STRICT
            response = _render(request, "page.html", context, policy=policy)
        else:
            body = parse_article(article.text)
            context |= {
                "body": body,
                "contents": body.contents,
                "view_note": why,
                # A link to the page view only where there is a page to show.
                "view_link": None if stored is None else (url, "Page view"),
            }
            response = _render(request, "article.html", context)
        notifier.article()
        return response

    @router.get("/reader/media/{rest:path}")
    def media_route(rest: str, request: Request) -> Response:
        """One image of a page: the box's copy, else a redirect to Wikimedia, else nothing."""
        ref = from_local(_sent_media_path(request, rest))
        images = _prefs(request).images
        if ref is None or images == "off":
            return _plain_not_found()
        # Opened by `read_cached` and nowhere else: the cache is the fetcher's user's to write.
        data = read_cached(data_dir, ref)
        media_type = content_type(ref)
        if data is not None and media_type is not None:
            if _is_image_fetch(request):
                notifier.served(ref)
            return Response(data, media_type=media_type, headers=_MEDIA_HEADERS)
        if images != "on":
            return _plain_not_found()
        if _is_image_fetch(request):
            notifier.wanted(ref)
        return RedirectResponse(upstream_url(ref), status_code=302, headers=_REDIRECT_HEADERS)

    @router.post("/reader/tools/recheck-images")
    def recheck_images_route(request: Request) -> Response:
        """Ask the fetcher to check every cached image again, at its usual pace."""
        notifier.recheck_all()
        request_id: str = request.state.request_id
        logger.info(
            "images recheck asked request=%s",
            request_id,
            extra={"component": "reader", "event": "reader_recheck", "request_id": request_id},
        )
        return RedirectResponse("/reader/settings", status_code=303, headers=_NO_STORE)

    def refresh_images(request: Request, title: str) -> Response:
        """Ask the fetcher to check the images of one article's page now, then show the article."""
        request_id: str = request.state.request_id
        with served.lease() as serving:
            if serving is None:
                return _not_ready(request)
            article = serving.store.by_title(title)
            snapshot = serving.store.snapshot
        if article is None:
            return _article_not_found(request, normalise_title(title))
        stored, _ = _stored_page(data_dir, snapshot, article, request_id)
        refs = [] if stored is None else _page_images(stored.html)
        dropped = sum(not notifier.refresh(ref) for ref in refs)
        logger.info(
            "images refresh asked request=%s images=%d dropped=%d",
            request_id,
            len(refs),
            dropped,
            extra={
                "component": "reader",
                "event": "reader_refresh",
                "request_id": request_id,
                "images": len(refs),
                "dropped": dropped,
            },
        )
        return RedirectResponse(article_url(article.title), status_code=303, headers=_NO_STORE)

    @router.post("/reader/tools/refresh-images")
    async def refresh_images_route(request: Request) -> Response:
        """Read which article's images to refresh, and do it off the event loop."""
        try:
            fields = await read_form(request)
        except FormError:
            return _error_page(
                request, 400, "Images not refreshed", "The form that was sent could not be read."
            )
        return await run_in_threadpool(refresh_images, request, fields.get("title", ""))

    # `:path`, so that a nested or escaped name is answered here, by the same refusal as any
    # other unknown one.
    @router.get("/reader/static/{name:path}")
    def static_route(name: str) -> Response:
        """One of the reader's fixed files."""
        if name not in static_files:
            # Plain text, not the error page: this path needs no key, and someone who has not
            # signed in is shown nothing of the reader's layout.
            return _plain_not_found()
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
