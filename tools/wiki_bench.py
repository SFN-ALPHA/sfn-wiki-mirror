r"""Benchmark a running mirror's HTTP API: search and read latency, throughput and calls per task.

A client only. The operator runs it against a mirror to get the figures the docs list as never
measured (search under concurrent load, the API's throughput). It calls ``GET /v1/wiki/health``,
``POST /v1/wiki/search`` and ``GET /v1/wiki/article``, and imports only constants and the id
sampler from ``tools/wiki_common.py``.

Usage::

    WIKI_MIRROR_API_KEY=... python tools/wiki_bench.py --out bench.json --mirror http://host:8300

The phases run in order: ``preflight`` (health), ``sample`` (random articles and queries made from
their text), ``search_serial``, ``search_load``, ``read`` and ``scenarios`` (multi-call tasks, with
the number of calls of each type, so they can be compared by arithmetic with a rate-limited public
API).

Design pointer: docs/PERFORMANCE.md "Search serving" and docs/API.md "Performance and capacity".

Non-obvious constraints:

* **Not ``MirrorClient``.** That opens a connection per call and retries; both would distort a
  timing. Here one pooled client is used, each request is sent and timed exactly once, and a
  failure is data, counted by HTTP status or exception class name.
* **Privacy.** Query text, titles, page ids, article text, the key and the mirror's address never
  reach the results file, stdout, stderr, a log or an exception: only counts, lengths, statuses and
  timings do. The key comes from the environment only, and the HTTP libraries' loggers are capped
  at WARNING because their lower levels print URLs (which carry titles) and headers.
* Semantic and hybrid search have their own, lower, load levels: the API embeds at most four
  questions at once and answers a fifth with ``503 semantic_unavailable``.
* A query the mirror has just answered is its best case, so load levels and scenarios take phrases
  this run has not sent, from a pool sampled for them; ``reused_queries`` says how many of a set's
  were not new. Not new by design: ``repeat``, the title lookups of ``enrich``, and the first window
  of every article read after ``sample``, whose own ``read`` and ``miss`` sets are the cold reads.
* A set (one serial test, one load level, one task pass) stops after
  ``--max-consecutive-failures`` failures in a row and is marked ``stopped_early``; the higher
  levels of that load ladder are then skipped. Without this an API that refuses everything, as
  during its 30 s semantic pause, yields "completed" sets that measured nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import math
import os
import random
import re
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final

import httpx

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))
# The checkout root, so a sibling script is imported as ``tools.<name>``.
sys.path.insert(0, str(_REPO_ROOT))

from tools.wiki_common import (  # noqa: E402
    DEFAULT_MAX_PAGE_ID,
    DEFAULT_MIRROR,
    MIRROR_KEY_ENV,
    new_request_id,
    page_id_stream,
)

__all__ = ["latency_stats", "main", "phrase_from"]

Clock = Callable[[], float]
Now = Callable[[], datetime]

#: The modes the search route accepts (docs/API.md). The order also fixes which third of the
#: sample each mode gets, whichever modes were asked for.
MODES: Final = ("lexical", "semantic", "hybrid")
_SEARCH_PATH: Final = "/v1/wiki/search"
_ARTICLE_PATH: Final = "/v1/wiki/article"
_HEALTH_PATH: Final = "/v1/wiki/health"
#: Health statuses under which search and reads work (docs/API.md "status values").
_SERVING: Final = ("ok", "degraded")
#: The API's default ``limit``, so the figures are those of an ordinary call.
_SEARCH_LIMIT: Final = 8
#: The API refuses a longer ``query``, and a longer ``title``.
_MAX_QUERY_CHARS: Final = 500
_MAX_TITLE_CHARS: Final = 300
#: A phrase query is this many consecutive words: enough to be distinctive under BM25 and to read
#: as a statement to the embedding model, short of a whole paragraph.
_PHRASE_WORDS: Final = (8, 12)
#: A line needs this many words to be prose worth quoting, and to leave room to pick a run.
_MIN_LINE_WORDS: Final = 12
#: An infobox row is ``label: value`` (at most a short label before the colon).
_KEY_VALUE: Final = re.compile(r"^[^:.!?]{1,60}:(\s|$)")
#: About 8.6% of ids are articles, so 3 articles take about 35 draws; 400 is ten times that and
#: still ends a run against a mirror that holds nothing.
_DRAWS_PER_THREE_ARTICLES: Final = 400
#: As in ``wiki_common.ReadGuard``: this many failed reads in a row is a mirror that is down.
_MAX_CONSECUTIVE_FAILURES: Final = 20
#: 200 windows are at least 200,000 characters at the smallest window and 2.4 million at the
#: default, past the longest articles; it stops a mirror that always says there is more.
_MAX_WINDOWS: Final = 200
#: Highest concurrency level accepted: far beyond one box, and bounds the connection pool.
_MAX_LEVEL: Final = 256
#: The second pass of each scenario runs this many tasks at once: a few agents working together,
#: and no more than the four questions the API embeds at once.
_SCENARIO_CONCURRENCY: Final = 4
_RESEARCH_READS: Final = 3
_HOPS: Final = 3
_ENRICH_LOOKUPS: Final = 20
_FORMAT: Final = 1
_NOT_FOUND: Final = "404"
#: Failures in a row that stop one set, by default: well past a scattered few, and small beside
#: the hundreds of requests an open breaker would otherwise refuse.
_MAX_SET_FAILURES: Final = 50
#: What an error code must look like to be published (the API's are such tokens).
_ERROR_CODE: Final = re.compile(r"[a-z_]{1,40}")
_SKIP_REASONS: Final = {
    "lower_level_stopped": "a lower concurrency level stopped early",
    "no_phrase_query": "the sample yielded no phrase query",
}


class BenchError(RuntimeError):
    """The run cannot produce results; the message is safe to print (no content, no address)."""


@dataclass(frozen=True)
class Reply:
    """One request as measured.

    Attributes:
        ms: Time from sending to the body being read, in milliseconds.
        failure: None on success, else the HTTP status as a string, the exception's class name, or
            ``bad_body`` for a 200 that is not the documented shape.
        body: The decoded reply on success, else empty.
        code: The API's error code of a non-200 reply (``other`` when it sent none), else None.
    """

    ms: float
    failure: str | None
    body: dict[str, Any] = field(default_factory=dict)
    code: str | None = None


@dataclass(frozen=True)
class FullRead:
    """One article read whole: its total time, what it cost and the text."""

    ms: float
    failure: str | None
    windows: int
    chars: int
    text: str
    code: str | None = None


@dataclass(frozen=True)
class SampledArticle:
    """What is kept of one sampled article. Held in memory only, never written out."""

    page_id: int
    title: str
    total_chars: int
    phrase: str | None


@dataclass
class QueryPool:
    """Phrase queries handed out in order, each new once. Held in memory only.

    Attributes:
        fresh: Phrases not yet sent in this run, without duplicates.
        sent: Phrases sent before the pool was made; reused only if ``fresh`` was empty from the
            start.
    """

    fresh: list[str]
    sent: list[str]
    handed: list[str] = field(default_factory=list)
    taken: int = 0
    repeats: int = 0

    def take(self, count: int) -> tuple[list[str], int]:
        """The next ``count`` queries.

        A short pool never fails a run: the rest cycle over phrases already handed out.

        Returns:
            The queries (none only when there is no phrase at all), and how many are not new.
        """
        new = self.fresh[self.taken : self.taken + count]
        self.taken += len(new)
        self.handed += new
        source = self.handed or self.sent
        missing = count - len(new) if source else 0
        again = [source[(self.repeats + i) % len(source)] for i in range(missing)]
        self.repeats += missing
        return new + again, missing


@dataclass
class Calls:
    """The calls one scenario task made, and how it ended."""

    ms: float = 0.0
    failure: str | None = None
    searches: int = 0
    article_requests: int = 0
    read_ids: set[int] = field(default_factory=set)
    ended_early: bool = False
    code: str | None = None


@dataclass
class Bench:
    """The pooled client, the clock and the calls every phase makes."""

    http: httpx.AsyncClient
    clock: Clock

    async def call(
        self,
        method: str,
        path: str,
        expected: tuple[str, ...],
        *,
        params: Mapping[str, str | int] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Reply:
        """Send one request once and time it; a failure is returned, never raised or retried.

        Args:
            method: HTTP verb.
            path: API path.
            expected: Keys a successful reply must have; without them it is ``bad_body``.
            params: Query parameters.
            body: JSON body.
        """
        headers = {"X-Request-ID": new_request_id("bench")}
        started = self.clock()
        try:
            response = await self.http.request(
                method, path, params=params, json=body, headers=headers
            )
        except httpx.HTTPError as exc:
            return Reply(self._since(started), type(exc).__name__)
        ms = self._since(started)
        if response.status_code != 200:
            return Reply(ms, str(response.status_code), code=_error_code(response))
        try:
            decoded = response.json()
        except ValueError:
            return Reply(ms, "bad_body")
        if not isinstance(decoded, dict) or any(key not in decoded for key in expected):
            return Reply(ms, "bad_body")
        return Reply(ms, None, decoded)

    async def search(self, query: str, mode: str) -> Reply:
        """One search."""
        body = {"query": query, "limit": _SEARCH_LIMIT, "mode": mode}
        return await self.call("POST", _SEARCH_PATH, ("results",), body=body)

    async def window(
        self, *, page_id: int | None = None, title: str | None = None, offset: int = 0
    ) -> Reply:
        """One article window, by exactly one of ``page_id`` and ``title``."""
        params: dict[str, str | int] = {"offset": offset}
        if page_id is not None:
            params["page_id"] = page_id
        if title is not None:
            params["title"] = title[:_MAX_TITLE_CHARS]
        expected = ("page_id", "title", "text", "next_offset", "total_chars")
        return await self.call("GET", _ARTICLE_PATH, expected, params=params)

    async def read_full(self, page_id: int) -> FullRead:
        """Read a whole article by following ``next_offset``.

        An offset that does not advance fails the read as ``offset_stalled``, and one past the
        window cap as ``window_cap``. ``windows`` counts the requests made, failed ones included.
        """
        started = self.clock()
        parts: list[str] = []
        offset = 0
        failure: str | None = "window_cap"
        code: str | None = None
        windows = 0
        while windows < _MAX_WINDOWS:
            reply = await self.window(page_id=page_id, offset=offset)
            windows += 1
            if reply.failure is not None:
                failure, code = reply.failure, reply.code
                break
            parts.append(str(reply.body["text"]))
            following = reply.body["next_offset"]
            if following is None:
                failure = None
                break
            if not isinstance(following, int) or following <= offset:
                failure = "offset_stalled"
                break
            offset = following
        text = "".join(parts)
        return FullRead(self._since(started), failure, windows, len(text), text, code)

    def _since(self, started: float) -> float:
        """Milliseconds since a clock reading."""
        return (self.clock() - started) * 1000.0


def _error_code(response: httpx.Response) -> str:
    """The ``error`` code of the API's error envelope, or ``other``.

    Only a short lower-case token is taken: ``detail`` and any other body may quote the request.
    """
    try:
        body = response.json()
    except ValueError:
        return "other"
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else "other"


def _error_codes(results: Iterable[Reply | FullRead | Calls]) -> dict[str, int]:
    """How many results carry each API error code; transport failures have none."""
    return dict(sorted(Counter(r.code for r in results if r.code is not None).items()))


def latency_stats(latencies: Sequence[float], failures: Mapping[str, int]) -> dict[str, Any]:
    """Summarise one measured set.

    Args:
        latencies: Milliseconds of the successful requests only.
        failures: Failed requests by status code or exception class name.

    Returns:
        ``count`` (successes plus failures), ``failures``, and the mean, nearest-rank percentiles
        and maximum of the successes, each None when there were none.
    """
    ordered = sorted(latencies)

    def rank(percent: int) -> float | None:
        if not ordered:
            return None
        return round(ordered[math.ceil(percent * len(ordered) / 100) - 1], 3)

    return {
        "count": len(ordered) + sum(failures.values()),
        "failures": dict(sorted(failures.items())),
        "mean_ms": round(sum(ordered) / len(ordered), 3) if ordered else None,
        "p50_ms": rank(50),
        "p90_ms": rank(90),
        "p95_ms": rank(95),
        "p99_ms": rank(99),
        "max_ms": rank(100),
    }


def _measured(results: Sequence[Reply | FullRead | Calls], wall: float) -> dict[str, Any]:
    """``latency_stats`` of timed results, plus wall time, successes and successes per second.

    Failures are left out of the rate: an immediate refusal would otherwise raise throughput.
    """
    good = [r.ms for r in results if r.failure is None]
    stats = latency_stats(good, Counter(r.failure for r in results if r.failure is not None))
    stats["error_codes"] = _error_codes(results)
    stats["wall_seconds"] = round(wall, 3)
    stats["completed"] = len(good)
    stats["per_second"] = _rate(len(good), wall)
    return stats


def _rate(amount: int, wall: float) -> float | None:
    """``amount`` per second, or None for a set that took no measurable time."""
    return round(amount / wall, 3) if wall > 0 else None


async def _run_set[T: Reply | FullRead | Calls](
    jobs: Sequence[Callable[[], Awaitable[T]]], level: int, clock: Clock, max_failures: int
) -> tuple[list[T], float, dict[str, Any]]:
    """Run one measured set with at most ``level`` in flight, giving up on a broken mirror.

    After ``max_failures`` failures in a row (in order of completion) nothing more is started.
    A mirror that refuses everything, for instance while its breaker is open, would otherwise
    "complete" a set that measured nothing. Requests already in flight finish and are counted;
    their own timeout bounds the wait.

    Args:
        jobs: Callables that start one job each; a job not called creates no coroutine.
        level: Worker tasks pulling from the one shared iterator.
        clock: Times the whole set.
        max_failures: Failures in a row that stop the set.

    Returns:
        The results of the jobs run, the wall seconds, and the set's report: ``_measured`` of
        what was sent, ``requested``, ``sent``, ``stopped_early`` and, if so, ``stop_reason``.
    """
    pending = iter(jobs)
    results: list[T] = []
    in_a_row = 0
    stopped = False

    async def worker() -> None:
        nonlocal in_a_row, stopped
        while not stopped and (job := next(pending, None)) is not None:
            result = await job()
            results.append(result)
            in_a_row = 0 if result.failure is None else in_a_row + 1
            # Only ever set: a late success from a request in flight does not restart the set.
            if in_a_row >= max_failures:
                stopped = True

    started = clock()
    await asyncio.gather(*(worker() for _ in range(level)))
    wall = clock() - started
    stats = _measured(results, wall)
    stats["requested"] = len(jobs)
    stats["sent"] = len(results)
    stats["stopped_early"] = stopped
    if stopped:
        stats["stop_reason"] = "consecutive_failures"
    return results, wall, stats


def _skipped(reason: str) -> dict[str, Any]:
    """The report of a set that was not run."""
    return {"skipped": True, "skip_reason": reason}


async def _serial(
    jobs: Iterable[Callable[[], Awaitable[Reply]]], clock: Clock, max_failures: int
) -> dict[str, Any]:
    """Run jobs one at a time and summarise them."""
    _, _, stats = await _run_set(list(jobs), 1, clock, max_failures)
    return stats


def _strip_punctuation(word: str) -> str:
    """``word`` without its leading and trailing punctuation (any Unicode ``P`` category)."""
    start, end = 0, len(word)
    while start < end and unicodedata.category(word[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(word[end - 1]).startswith("P"):
        end -= 1
    return word[start:end]


def _longest_words(phrase: str, count: int) -> str | None:
    """The ``count`` longest words of a phrase, stripped of punctuation, in their original order.

    A stand-in for a keyword query: long words tend to be the distinctive ones. Ties go to the
    earlier word.

    Returns:
        The words (fewer when the phrase has fewer), or None when it has none.
    """
    words = [word for word in map(_strip_punctuation, phrase.split()) if word]
    # The sort is stable, so equal lengths keep their order of appearance.
    kept = sorted(sorted(range(len(words)), key=lambda i: -len(words[i]))[:count])
    return " ".join(words[i] for i in kept) or None


def phrase_from(text: str, rng: random.Random, query_words: int | None = None) -> str | None:
    """A run of consecutive words from one line of prose, to use as a query.

    Args:
        text: Article text in the store's form: ``##`` headings, ``label: value`` infobox rows.
        rng: Chooses the line, the run's length and its start.
        query_words: Keep only this many of the run's longest words; None keeps the whole run.

    Returns:
        8 to 12 words (or ``query_words`` of them) cut to the API's query limit, or None when no
        line has 12 words that are not a heading, a ``key: value`` row or a table row.
    """
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("#", "=")) or " | " in line or _KEY_VALUE.match(line):
            continue
        words = line.split()
        if len(words) >= _MIN_LINE_WORDS:
            lines.append(words)
    if not lines:
        return None
    words = rng.choice(lines)
    length = rng.randint(*_PHRASE_WORDS)
    start = rng.randint(0, len(words) - length)
    phrase = " ".join(words[start : start + length])[:_MAX_QUERY_CHARS].rstrip()
    return phrase if query_words is None else _longest_words(phrase, query_words)


async def preflight(bench: Bench, modes: Sequence[str], loopback: bool) -> dict[str, Any]:
    """Ask health whether the mirror is serving and which requested modes it can answer.

    Args:
        bench: The client.
        modes: Modes asked for.
        loopback: Whether the mirror's address is loopback; recorded in place of the address.

    Returns:
        The ``mirror`` block of the results.

    Raises:
        BenchError: The key was refused, the mirror did not answer, or it serves nothing.
    """
    reply = await bench.call("GET", _HEALTH_PATH, ("status", "search_modes"))
    if reply.failure == "401":
        raise BenchError(f"the mirror refused the key in {MIRROR_KEY_ENV} (401)")
    if reply.failure is not None:
        raise BenchError(f"health check failed: {reply.failure}")
    health = reply.body
    if health["status"] not in _SERVING:
        raise BenchError(f"the mirror is not serving: status {str(health['status'])[:20]}")
    usable = [mode for mode in MODES if mode in health["search_modes"]]
    semantic = health.get("semantic") or {}
    why = semantic.get("searchable_reason") or "health does not list it in search_modes"
    return {
        "status": health["status"],
        "snapshot": health.get("snapshot"),
        "articles": health.get("articles"),
        "passages": health.get("passages"),
        "usable_modes": usable,
        "skipped_modes": {mode: str(why)[:300] for mode in modes if mode not in usable},
        "loopback": loopback,
    }


def _articles_wanted(
    queries: int, levels: Sequence[Sequence[int]], requests: int, tasks: int
) -> int:
    """Articles to sample so that no load or scenario query has to be sent twice.

    Args:
        queries: Serial queries per mode.
        levels: The concurrency levels of each mode that will be load-tested.
        requests: Searches per level.
        tasks: Tasks per scenario pass.
    """
    load = sum(len(mode_levels) for mode_levels in levels) * requests
    # ``research`` and ``multihop``, two passes each, start every task with a query.
    total = 3 * queries + load + 4 * tasks
    # A tenth more, rounded up, for the articles that yield no phrase.
    return (total * 11 + 9) // 10


async def sample(
    bench: Bench, *, seed: str, wanted: int, max_page_id: int, query_words: int | None = None
) -> tuple[list[SampledArticle], dict[str, Any]]:
    """Draw articles uniformly by random page id and build a phrase query from each.

    Args:
        bench: The client.
        seed: Fixes the ids drawn and the phrases.
        wanted: Articles to hold.
        max_page_id: Largest id to draw.
        query_words: As for ``phrase_from``.

    Returns:
        The articles, and the ``sample`` report. Its ``read`` (hits, with the failures) and
        ``miss`` (404s) statistics are of ids not asked for before in this run.

    Raises:
        BenchError: Too many reads failed in a row, or no article was found at all.
    """
    articles: list[SampledArticle] = []
    held: set[int] = set()
    failures: Counter[str] = Counter()
    codes: Counter[str] = Counter()
    hit_ms: list[float] = []
    miss_ms: list[float] = []
    draws = consecutive = 0
    budget = math.ceil(_DRAWS_PER_THREE_ARTICLES * wanted / 3)
    for page_id in page_id_stream(seed, max_page_id):
        if len(articles) >= wanted or draws >= budget:
            break
        draws += 1
        # A repeated id would put one article in two modes' slices.
        if page_id in held:
            continue
        reply = await bench.window(page_id=page_id)
        if reply.failure is None:
            consecutive = 0
            hit_ms.append(reply.ms)
            held.add(page_id)
            rng = random.Random(f"{seed}:{page_id}")  # noqa: S311 - sampling, not security
            phrase = phrase_from(str(reply.body["text"]), rng, query_words)
            articles.append(
                SampledArticle(
                    page_id, str(reply.body["title"]), int(reply.body["total_chars"]), phrase
                )
            )
        elif reply.failure == _NOT_FOUND:
            # The expected answer for an id that is no article: the mirror is working.
            consecutive = 0
            miss_ms.append(reply.ms)
        else:
            failures[reply.failure] += 1
            if reply.code is not None:
                codes[reply.code] += 1
            consecutive += 1
            if consecutive >= _MAX_CONSECUTIVE_FAILURES:
                raise BenchError(
                    f"sample aborted: {consecutive} reads failed in a row, last {reply.failure}"
                )
    if not articles:
        raise BenchError(f"sample found no article in {draws} draws")
    sizes = [a.total_chars for a in articles]
    stats = latency_stats(sizes, {})
    phrases = sum(a.phrase is not None for a in articles)
    report = {
        "draws": draws,
        "misses": len(miss_ms),
        "failures": dict(sorted(failures.items())),
        "articles_wanted": wanted,
        "articles": len(articles),
        "phrase_queries": phrases,
        "title_only": len(articles) - phrases,
        # Percentile maths is shared with the latencies; the unit here is characters.
        "total_chars": {
            "mean": stats["mean_ms"],
            "p50": stats["p50_ms"],
            "p90": stats["p90_ms"],
            "max": stats["max_ms"],
        },
        "read": {
            **latency_stats(hit_ms, failures),
            "error_codes": dict(sorted(codes.items())),
        },
        "miss": latency_stats(miss_ms, {}),
    }
    return articles, report


def _phrases(articles: Sequence[SampledArticle]) -> list[str]:
    """The phrase queries of the articles that have one."""
    return [a.phrase for a in articles if a.phrase is not None]


def _search_jobs(
    bench: Bench, mode: str, queries: Iterable[str]
) -> Iterator[Callable[[], Awaitable[Reply]]]:
    """One search job per query."""
    for query in queries:
        yield partial(bench.search, query, mode)


async def search_serial(
    bench: Bench,
    modes: Sequence[str],
    slices: Mapping[str, Sequence[SampledArticle]],
    questions: Sequence[str],
    max_failures: int = _MAX_SET_FAILURES,
) -> dict[str, Any]:
    """One search at a time: new phrases, the same again, titles and (optionally) questions."""
    report: dict[str, Any] = {}
    for mode in modes:
        phrases = _phrases(slices[mode])
        sets = {
            "first": phrases,
            "repeat": phrases,
            "title": [a.title[:_MAX_QUERY_CHARS] for a in slices[mode]],
        }
        if questions:
            sets["question"] = list(questions)
        report[mode] = {
            name: await _serial(_search_jobs(bench, mode, queries), bench.clock, max_failures)
            for name, queries in sets.items()
        }
    return report


async def search_load(
    bench: Bench,
    modes: Sequence[str],
    pool: QueryPool,
    levels: Mapping[str, Sequence[int]],
    requests: int,
    max_failures: int = _MAX_SET_FAILURES,
) -> dict[str, Any]:
    """Each mode at each of its concurrency levels, ``requests`` new searches per level.

    Once a level of a mode stops early, that mode's higher levels are skipped.
    """
    report: dict[str, Any] = {}
    for mode in modes:
        report[mode] = {}
        broke_at: int | None = None
        for level in levels[mode]:
            if broke_at is not None and level > broke_at:
                report[mode][str(level)] = _skipped("lower_level_stopped")
                continue
            queries, reused = pool.take(requests)
            if not queries:
                report[mode] = _skipped("no_phrase_query")
                break
            jobs = list(_search_jobs(bench, mode, queries))
            _, _, stats = await _run_set(jobs, level, bench.clock, max_failures)
            # Jobs start in order and the repeats come last, so the unsent ones are repeats first.
            stats["reused_queries"] = max(0, stats["sent"] - (len(queries) - reused))
            report[mode][str(level)] = stats
            if stats["stopped_early"]:
                broke_at = level
    return report


async def read(
    bench: Bench,
    articles: Sequence[SampledArticle],
    levels: Sequence[int],
    requests: int,
    max_failures: int = _MAX_SET_FAILURES,
) -> dict[str, Any]:
    """Article reads: first window by id, by title, and whole articles under concurrency."""
    report: dict[str, Any] = {
        "first_window": await _serial(
            (partial(bench.window, page_id=a.page_id) for a in articles),
            bench.clock,
            max_failures,
        ),
        "by_title": await _serial(
            (partial(bench.window, title=a.title) for a in articles), bench.clock, max_failures
        ),
        "full_article": {},
    }
    # Each level reads on from where the last stopped, so it is not handed articles the mirror has
    # just served. Their first windows were all read by ``sample``; the later windows are new.
    broke_at: int | None = None
    for index, level in enumerate(levels):
        if broke_at is not None and level > broke_at:
            report["full_article"][str(level)] = _skipped("lower_level_stopped")
            continue
        picked = range(index * requests, (index + 1) * requests)
        jobs = [partial(bench.read_full, articles[i % len(articles)].page_id) for i in picked]
        reads, wall, stats = await _run_set(jobs, level, bench.clock, max_failures)
        if stats["stopped_early"]:
            broke_at = level
        stats["reused_articles"] = sum(i >= len(articles) for i in picked[: len(reads)])
        # A failed article's earlier windows were still served, so they count towards the rates.
        windows = sum(r.windows for r in reads)
        chars = sum(r.chars for r in reads)
        stats["windows"] = windows
        stats["chars"] = chars
        stats["windows_per_second"] = _rate(windows, wall)
        stats["chars_per_second"] = _rate(chars, wall)
        report["full_article"][str(level)] = stats
    return report


async def _search_and_read(
    bench: Bench, calls: Calls, query: str, mode: str, top: int
) -> list[str]:
    """One search, then the top results read whole, tallied into ``calls``.

    Returns:
        The texts read. Empty when there was no result, or when a call failed (``calls.failure``).
    """
    reply = await bench.search(query, mode)
    calls.searches += 1
    if reply.failure is not None:
        calls.failure, calls.code = reply.failure, reply.code
        return []
    texts: list[str] = []
    for hit in reply.body["results"][:top]:
        page_id = int(hit["page_id"])
        article = await bench.read_full(page_id)
        calls.article_requests += article.windows
        if article.failure is not None:
            calls.failure, calls.code = article.failure, article.code
            return []
        calls.read_ids.add(page_id)
        texts.append(article.text)
    return texts


async def _research(bench: Bench, query: str, mode: str) -> Calls:
    """One search and the top three results read whole."""
    calls = Calls()
    started = bench.clock()
    await _search_and_read(bench, calls, query, mode, _RESEARCH_READS)
    calls.ms = (bench.clock() - started) * 1000.0
    return calls


async def _multihop(
    bench: Bench, query: str, mode: str, seed: str, query_words: int | None
) -> Calls:
    """Three hops, each query a phrase from the article the previous hop read."""
    calls = Calls()
    started = bench.clock()
    next_query: str | None = query
    for hop in range(_HOPS):
        if next_query is None:
            calls.ended_early = True
            break
        texts = await _search_and_read(bench, calls, next_query, mode, 1)
        if not texts:
            calls.ended_early = calls.failure is None
            break
        rng = random.Random(f"{seed}:{hop}")  # noqa: S311 - sampling, not security
        next_query = phrase_from(texts[0], rng, query_words)
    calls.ms = (bench.clock() - started) * 1000.0
    return calls


async def _enrich(bench: Bench, titles: Sequence[str]) -> Calls:
    """Title lookups, first window only, as a program filling in facts about a list would."""
    calls = Calls()
    started = bench.clock()
    for title in titles:
        reply = await bench.window(title=title)
        calls.article_requests += 1
        if reply.failure is not None:
            calls.failure, calls.code = reply.failure, reply.code
            break
    calls.ms = (bench.clock() - started) * 1000.0
    return calls


async def _scenario(
    tasks: int,
    make: Callable[[int, str], Awaitable[Calls]],
    clock: Clock,
    pool: QueryPool | None,
    max_failures: int,
) -> dict[str, Any]:
    """Run a scenario's tasks serially and then four at a time.

    Args:
        tasks: Tasks per pass.
        make: Starts task ``n`` with its query. The second pass takes the next ``tasks`` numbers.
        clock: Times each pass.
        pool: Where each task's query comes from; None for tasks that send no search, which get
            an empty one.
        max_failures: Failed tasks in a row that stop a pass.

    Returns:
        Per pass: task latency statistics, ``reused_queries`` and the mean calls per successful
        task (a failed task stops short, so its calls would understate what the task costs).
    """
    report: dict[str, Any] = {}
    passes = (("serial", 1), (f"concurrent_{_SCENARIO_CONCURRENCY}", _SCENARIO_CONCURRENCY))
    for index, (name, level) in enumerate(passes):
        queries, reused = pool.take(tasks) if pool else ([""] * tasks, 0)
        jobs = [partial(make, index * tasks + n, query) for n, query in enumerate(queries)]
        done, _, stats = await _run_set(jobs, level, clock, max_failures)
        stats["reused_queries"] = max(0, len(done) - (len(queries) - reused))
        good = [c for c in done if c.failure is None]
        counts = {
            "searches": sum(c.searches for c in good),
            "article_requests": sum(c.article_requests for c in good),
            "articles": sum(len(c.read_ids) for c in good),
        }
        stats["calls_per_task"] = {
            key: round(value / len(good), 3) if good else None for key, value in counts.items()
        }
        stats["ended_early"] = sum(c.ended_early for c in done)
        report[name] = stats
    return report


async def scenarios(
    bench: Bench,
    articles: Sequence[SampledArticle],
    pool: QueryPool,
    *,
    mode: str,
    tasks: int,
    seed: str,
    query_words: int | None = None,
    max_failures: int = _MAX_SET_FAILURES,
) -> dict[str, Any]:
    """The three multi-call tasks: research, multihop and enrich."""
    titles = [a.title for a in articles]

    def research(_n: int, query: str) -> Awaitable[Calls]:
        return _research(bench, query, mode)

    def multihop(n: int, query: str) -> Awaitable[Calls]:
        return _multihop(bench, query, mode, f"{seed}:hop:{n}", query_words)

    def enrich(n: int, _query: str) -> Awaitable[Calls]:
        first = n * _ENRICH_LOOKUPS
        batch = [titles[(first + j) % len(titles)] for j in range(_ENRICH_LOOKUPS)]
        return _enrich(bench, batch)

    report: dict[str, Any] = {"mode": mode, "tasks": tasks}
    for name, make in (("research", research), ("multihop", multihop), ("enrich", enrich)):
        searching = name != "enrich"
        if searching and not (pool.fresh or pool.sent):
            report[name] = _skipped("no_phrase_query")
            continue
        report[name] = await _scenario(
            tasks, make, bench.clock, pool if searching else None, max_failures
        )
    return report


def _summary(node: Mapping[str, Any], path: str = "") -> Iterator[str]:
    """One fixed-width line per measured set (any block with a p50), named by its path.

    A set with failures gets a second line with their counts, which says so when the set stopped
    early; a skipped set gets a line saying why. A refused set must not read as a measured one.
    """
    for key, value in node.items():
        if not isinstance(value, dict):
            continue
        name = f"{path}.{key}" if path else key
        if value.get("skipped"):
            yield f"{name:<46}SKIPPED: {_SKIP_REASONS[value['skip_reason']]}"
            continue
        if "p50_ms" not in value:
            yield from _summary(value, name)
            continue
        # The sample's sets have no rate: hits and misses were interleaved.
        cells = [value.get(k) for k in ("p50_ms", "p90_ms", "p99_ms", "per_second")]
        shown = "".join(f"{'-' if c is None else f'{c:.1f}':>10}" for c in cells)
        failed = sum(value["failures"].values())
        yield f"{name:<46}{value['count']:>7}{failed:>7}{shown}"
        if not failed:
            continue
        counts = f"by status: {_tally(value['failures'])}"
        if value.get("error_codes"):
            counts += f"; by error code: {_tally(value['error_codes'])}"
        if value.get("stopped_early"):
            counts = (
                f"STOPPED EARLY after repeated failures, sent {value['sent']} of "
                f"{value['requested']}; {counts}"
            )
        yield f"    {counts}"


def _tally(counts: Mapping[str, int]) -> str:
    """``name=count`` pairs for one summary line."""
    return ", ".join(f"{name}={count}" for name, count in counts.items())


def _write_atomically(out: Path, results: Mapping[str, Any]) -> None:
    """Write the results beside ``out`` and rename over it, so a reader never sees half a file."""
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=out.parent, prefix=".wiki-bench-", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(results, handle, indent=2)
            handle.write("\n")
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    temporary.replace(out)


async def _run(
    args: argparse.Namespace,
    key: str,
    questions: Sequence[str],
    *,
    transport: httpx.AsyncBaseTransport | None,
    clock: Clock,
    save: Callable[[Mapping[str, Any], Mapping[str, Any]], None],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """All phases in order over one pooled client.

    Args:
        args: The command line.
        key: The mirror's bearer key.
        questions: From ``--questions``, or empty.
        transport: Test seam.
        clock: Times everything.
        save: Called with the ``mirror`` block and the phases so far after each phase, so that a
            run that dies keeps what it measured. Not before ``sample`` has succeeded: an aborted
            sample leaves no file.

    Returns:
        The ``mirror`` block and the ``phases`` block of the results.
    """
    levels = {
        "lexical": args.search_concurrency,
        "semantic": args.semantic_concurrency,
        "hybrid": args.semantic_concurrency,
    }
    pool = max(
        *args.search_concurrency,
        *args.semantic_concurrency,
        *args.read_concurrency,
        _SCENARIO_CONCURRENCY,
    )
    async with httpx.AsyncClient(
        base_url=args.mirror,
        headers={"Authorization": f"Bearer {key}"},
        timeout=args.timeout,
        limits=httpx.Limits(max_connections=pool, max_keepalive_connections=pool),
        transport=transport,
        # A proxy from the environment would be timed too, and would be handed the key.
        trust_env=False,
    ) as http:
        bench = Bench(http, clock)
        host = httpx.URL(args.mirror).host
        mirror = await preflight(bench, args.modes, _is_loopback(host))
        modes = [mode for mode in args.modes if mode in mirror["usable_modes"]]
        _progress("sample")
        wanted = _articles_wanted(
            args.queries, [levels[m] for m in modes], args.requests_per_level, args.tasks
        )
        articles, sampled = await sample(
            bench,
            seed=args.seed,
            wanted=wanted,
            max_page_id=args.max_page_id,
            query_words=args.query_words,
        )
        serial = articles[: 3 * args.queries]
        slices = {mode: serial[i::3] for i, mode in enumerate(MODES)}
        sent = _phrases(serial)
        # Two articles can hold the same words; the pool must not repeat them.
        unsent = dict.fromkeys(_phrases(articles[3 * args.queries :]))
        already = set(sent)
        pool_of_queries = QueryPool([q for q in unsent if q not in already], sent)
        sampled["pool_phrases"] = len(pool_of_queries.fresh)
        phases: dict[str, Any] = {
            "preflight": {"modes_run": modes, "modes_skipped": mirror["skipped_modes"]},
            "sample": sampled,
        }
        save(mirror, phases)
        _progress("search_serial")
        limit = args.max_consecutive_failures
        phases["search_serial"] = await search_serial(bench, modes, slices, questions, limit)
        save(mirror, phases)
        _progress("search_load")
        phases["search_load"] = await search_load(
            bench, modes, pool_of_queries, levels, args.requests_per_level, limit
        )
        save(mirror, phases)
        _progress("read")
        phases["read"] = await read(
            bench, articles, args.read_concurrency, args.requests_per_level, limit
        )
        save(mirror, phases)
        _progress("scenarios")
        phases["scenarios"] = await scenarios(
            bench,
            articles,
            pool_of_queries,
            mode="hybrid" if "hybrid" in modes else "lexical",
            tasks=args.tasks,
            seed=args.seed,
            query_words=args.query_words,
            max_failures=limit,
        )
    return mirror, phases


def _progress(phase: str) -> None:
    """Say on stderr which phase has started; a full run takes long enough to wonder."""
    print(f"wiki_bench: {phase}", file=sys.stderr)


def _is_loopback(host: str) -> bool:
    """Whether a URL's host is this machine."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _positive(value: str) -> int:
    """An argparse type: a whole number above zero."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _seconds(value: str) -> float:
    """An argparse type: a finite number of seconds above zero."""
    number = float(value)
    if not (math.isfinite(number) and number > 0):
        raise argparse.ArgumentTypeError("must be a positive number")
    return number


def _query_words(value: str) -> int:
    """An argparse type: 1 to 12 words, the longest phrase there is to reduce."""
    number = int(value)
    if not 1 <= number <= _PHRASE_WORDS[1]:
        raise argparse.ArgumentTypeError(f"must be from 1 to {_PHRASE_WORDS[1]}")
    return number


def _levels(value: str) -> list[int]:
    """An argparse type: comma-separated concurrency levels, each 1 to 256, duplicates dropped."""
    levels = [int(part) for part in value.split(",")]
    if any(not 1 <= level <= _MAX_LEVEL for level in levels):
        raise argparse.ArgumentTypeError(f"levels must be from 1 to {_MAX_LEVEL}")
    return list(dict.fromkeys(levels))


def _modes(value: str) -> list[str]:
    """An argparse type: comma-separated search modes, returned in ``MODES`` order."""
    asked = value.split(",")
    if any(mode not in MODES for mode in asked):
        raise argparse.ArgumentTypeError(f"modes are {', '.join(MODES)}")
    return [mode for mode in MODES if mode in asked]


def _mirror_url(value: str) -> str:
    """An argparse type: an http(s) origin."""
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise argparse.ArgumentTypeError("not a URL") from exc
    if url.scheme not in ("http", "https") or not url.host:
        raise argparse.ArgumentTypeError("must be an http or https URL")
    return value


def _parser() -> argparse.ArgumentParser:
    """The command line."""
    parser = argparse.ArgumentParser(
        prog="wiki_bench", description="Benchmark a running mirror's HTTP API."
    )
    parser.add_argument("--out", type=Path, required=True, help="results JSON")
    parser.add_argument("--mirror", type=_mirror_url, default=DEFAULT_MIRROR)
    parser.add_argument("--seed", default="bench")
    parser.add_argument("--queries", type=_positive, default=200, help="queries per mode")
    parser.add_argument("--questions", type=Path, help="JSONL with a 'question' per line")
    parser.add_argument(
        "--query-words", type=_query_words, help="cut each phrase query to its N longest words"
    )
    parser.add_argument("--modes", type=_modes, default=",".join(MODES))
    parser.add_argument("--search-concurrency", type=_levels, default="1,2,4,8,16,32")
    parser.add_argument("--semantic-concurrency", type=_levels, default="1,2,4")
    parser.add_argument("--read-concurrency", type=_levels, default="1,4,16,32")
    parser.add_argument("--requests-per-level", type=_positive, default=200)
    parser.add_argument("--tasks", type=_positive, default=50, help="tasks per scenario")
    parser.add_argument("--max-page-id", type=_positive, default=DEFAULT_MAX_PAGE_ID)
    parser.add_argument("--timeout", type=_seconds, default=30.0, help="seconds per request")
    parser.add_argument(
        "--max-consecutive-failures",
        type=_positive,
        default=_MAX_SET_FAILURES,
        help="failures in a row that stop one set",
    )
    return parser


def _load_questions(path: Path, limit: int) -> list[str]:
    """The first ``limit`` questions of a golden-set file, cut to the API's query limit.

    Raises:
        BenchError: The file cannot be read, or a line is not an object with a question string.
    """
    questions: list[str] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if len(questions) >= limit:
                    break
                if not line.strip():
                    continue
                question = json.loads(line)["question"]
                if not isinstance(question, str) or not question.strip():
                    raise ValueError("empty question")
                questions.append(question[:_MAX_QUERY_CHARS])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # The class only: a decode error's text can quote the line.
        raise BenchError(f"cannot read --questions: {type(exc).__name__}") from exc
    return questions


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock = time.perf_counter,
    now: Now = lambda: datetime.now(UTC),
) -> int:
    """Run the benchmark.

    Args:
        argv: Command line, without the program name.
        transport: Test seam. Never set in production.
        clock: Seconds, monotonic; every duration comes from it.
        now: Timezone-aware wall time, for ``started_at``.

    Returns:
        0 when results were written (failed requests included: they are data), 2 for a failed
        preflight, an aborted sample or an unusable input. Bad arguments exit 2 from argparse.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    # Checked now so a long run cannot end with nowhere to put its results.
    if not args.out.parent.is_dir() or args.out.is_dir():
        parser.error("--out must be a file in an existing directory")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    started_at = now().astimezone(UTC).isoformat()
    # The address may be private and a directory can name a person, so neither is published.
    config = {name: value for name, value in vars(args).items() if name != "mirror"}
    config["out"] = args.out.name
    config["questions"] = args.questions.name if args.questions else None

    def save(
        mirror: Mapping[str, Any], phases: Mapping[str, Any], *, complete: bool = False
    ) -> None:
        results = {
            "tool": "wiki_bench",
            "format": _FORMAT,
            "complete": complete,
            "started_at": started_at,
            "mirror": mirror,
            "config": config,
            "phases": phases,
        }
        _write_atomically(args.out, results)

    try:
        key = os.environ.get(MIRROR_KEY_ENV, "").strip()
        # A header must be ASCII; the library's own error would quote the key.
        if not key or not key.isascii() or not key.isprintable():
            raise BenchError(f"{MIRROR_KEY_ENV} is not set to a usable key")
        questions = _load_questions(args.questions, args.queries) if args.questions else []
        mirror, phases = asyncio.run(
            _run(args, key, questions, transport=transport, clock=clock, save=save)
        )
    except BenchError as exc:
        print(f"wiki_bench: {exc}", file=sys.stderr)
        return 2
    save(mirror, phases, complete=True)
    header = "".join(f"{h:>10}" for h in ("p50 ms", "p90 ms", "p99 ms", "per s"))
    print(f"{'set':<46}{'count':>7}{'failed':>7}{header}")
    for line in _summary(phases):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
