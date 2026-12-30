"""Qualifies the API benchmark, ``tools/wiki_bench.py``.

Tested here: the statistics and phrase maths; then whole runs against ``Mirror``, an in-process
``httpx.MockTransport`` answering in the shapes of docs/API.md (health, search, article windows,
the ``error``/``detail`` envelope): preflight failures, skipped modes, the sample's misses and
abort, no retries, the in-flight bound, window following, scenario call counts, what may never
appear in the output, and the results file.

A counting clock stands in for time, so nothing waits and no figure depends on the machine.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tools import wiki_bench
from tools.wiki_bench import Bench, latency_stats, main, phrase_from

KEY = "test-mirror-key-do-not-print"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
MAX_ID = 10**12
#: Holds the first prose line of any article here, so every first window yields a phrase.
WINDOW = 500


def text_of(page_id: int) -> str:
    """An article in the store's form: prose of unique words, a heading and an infobox row."""
    prose = [
        " ".join(f"qxword{page_id}n{line}w{word}" for word in range(16)) for line in range(3)
    ]
    heading = "## " + " ".join(f"qxhead{i}" for i in range(14))
    row = "Born: " + " ".join(f"qxrow{i}" for i in range(14))
    return "\n".join([prose[0], heading, row, *prose[1:]])


class Mirror:
    """A fake of the mirror's three routes; every third page id is an article."""

    def __init__(self) -> None:
        """Start healthy, with all modes usable and nothing failing."""
        self.status = "ok"
        self.modes = ["lexical", "semantic", "hybrid"]
        self.health_status = 200
        self.article_status: int | None = None
        self.busy_modes: set[str] = set()
        self.stall = False
        self.titles: dict[str, int] = {}
        self.searches: list[dict[str, Any]] = []
        self.articles: list[dict[str, str]] = []
        self.request_ids: list[str] = []
        self.in_flight = 0
        self.peak: dict[str, int] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one request, yielding once so that concurrent requests overlap."""
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        self.request_ids.append(request.headers["X-Request-ID"])
        self.in_flight += 1
        path = request.url.path
        self.peak[path] = max(self.peak.get(path, 0), self.in_flight)
        await asyncio.sleep(0)
        self.in_flight -= 1
        if path == "/v1/wiki/health":
            return self.health()
        if path == "/v1/wiki/search":
            return self.search(json.loads(request.content))
        return self.article(dict(request.url.params))

    def health(self) -> httpx.Response:
        """The health reply, or a refused key."""
        if self.health_status != 200:
            return error(self.health_status, "unauthorized", "invalid service token")
        reason = None if "semantic" in self.modes else "the semantic index is not complete"
        return httpx.Response(
            200,
            json={
                "status": self.status,
                "reasons": [],
                "snapshot": "2026-10-01",
                "articles": 100,
                "passages": 500,
                "semantic": {"searchable_reason": reason},
                "search_modes": self.modes,
            },
        )

    def search(self, body: dict[str, Any]) -> httpx.Response:
        """The same four hits for every query, or the busy refusal."""
        self.searches.append(body)
        if body["mode"] in self.busy_modes:
            return error(503, "semantic_unavailable", "busy with other searches; try again")
        results = [
            {"page_id": page_id, "title": f"Zyxtitle-{page_id}", "snippet": "qxsnippet"}
            for page_id in (3, 6, 9, 12)
        ]
        return httpx.Response(
            200, json={"snapshot": "2026-10-01", "mode": body["mode"], "results": results}
        )

    def article(self, params: dict[str, str]) -> httpx.Response:
        """One window of an article, by id or by a title served before."""
        self.articles.append(params)
        if self.article_status is not None:
            return error(self.article_status, "internal", "boom")
        title = params.get("title")
        page_id = int(params["page_id"]) if title is None else self.titles[title]
        if page_id % 3:
            return error(404, "not_found", "no such article")
        title = f"Zyxtitle-{page_id}"
        self.titles[title] = page_id
        text, offset = text_of(page_id), int(params["offset"])
        end = offset + WINDOW
        following: int | None = end if end < len(text) else None
        if self.stall and following is not None:
            following = offset
        return httpx.Response(
            200,
            json={
                "page_id": page_id,
                "revision_id": 1,
                "title": title,
                "offset": offset,
                "next_offset": following,
                "total_chars": len(text),
                "text": text[offset:end],
            },
        )


def error(status: int, code: str, detail: str) -> httpx.Response:
    return httpx.Response(status, json={"error": code, "detail": detail})


def seeded(seed: str | int) -> random.Random:
    """A reproducible generator for the phrase tests."""
    return random.Random(seed)  # noqa: S311 - sampling, not security


def ticking() -> Callable[[], float]:
    """A clock that moves one millisecond each time it is read."""
    ticks = itertools.count()
    return lambda: next(ticks) / 1000


def bench_over(handler: Mirror) -> Bench:
    http = httpx.AsyncClient(
        base_url="http://mirror.test",
        headers={"Authorization": f"Bearer {KEY}"},
        transport=httpx.MockTransport(handler),
    )
    return Bench(http, ticking())


def run(mirror: Mirror, out: Path, *extra: str) -> int:
    """A whole, small run of the tool against the fake."""
    argv = [
        "--out", str(out), "--mirror", "http://127.0.0.1:8300", "--queries", "4",
        "--search-concurrency", "1,3", "--semantic-concurrency", "1,2",
        "--read-concurrency", "1,3", "--requests-per-level", "6", "--tasks", "3",
        "--max-page-id", str(MAX_ID), *extra,
    ]  # fmt: skip
    return main(argv, transport=httpx.MockTransport(mirror), clock=ticking(), now=lambda: NOW)


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WIKI_MIRROR_API_KEY", KEY)


@pytest.fixture
def mirror() -> Mirror:
    return Mirror()


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "bench.json"


@pytest.mark.unit
def test_latency_stats_hundred_values_returns_nearest_rank_percentiles() -> None:
    stats = latency_stats([float(n) for n in range(100, 0, -1)], {"503": 2})

    assert stats == {
        "count": 102,
        "failures": {"503": 2},
        "mean_ms": 50.5,
        "p50_ms": 50.0,
        "p90_ms": 90.0,
        "p95_ms": 95.0,
        "p99_ms": 99.0,
        "max_ms": 100.0,
    }


@pytest.mark.unit
def test_latency_stats_three_values_rounds_rank_up_and_value_to_three_places() -> None:
    stats = latency_stats([1.0, 2.00049, 3.0], {})

    assert (stats["p50_ms"], stats["p90_ms"]) == (2.0, 3.0)


@pytest.mark.unit
def test_latency_stats_no_successes_returns_null_figures() -> None:
    stats = latency_stats([], {"ReadTimeout": 3})

    assert stats["count"] == 3
    assert [stats[k] for k in ("mean_ms", "p50_ms", "p99_ms", "max_ms")] == [None] * 4


@pytest.mark.unit
def test_phrase_from_same_seed_returns_same_run_of_words() -> None:
    text = text_of(3)

    first = phrase_from(text, seeded("s"))

    assert first == phrase_from(text, seeded("s"))
    assert first is not None
    assert first in text
    assert 8 <= len(first.split()) <= 12


@pytest.mark.unit
def test_phrase_from_headings_rows_and_short_lines_returns_none() -> None:
    lines = text_of(3).splitlines()[1:3]
    lines += ["too short to quote", " | ".join(["cell"] * 14)]

    assert all(phrase_from("\n".join(lines), seeded(n)) is None for n in range(5))


@pytest.mark.unit
def test_phrase_from_very_long_words_stays_within_query_limit() -> None:
    phrase = phrase_from(" ".join(["x" * 100] * 20), seeded(1))

    assert phrase is not None
    assert len(phrase) <= 500


@pytest.mark.contract
def test_run_healthy_mirror_writes_documented_results(mirror: Mirror, out: Path) -> None:
    assert run(mirror, out) == 0

    results = json.loads(out.read_text(encoding="utf-8"))
    assert list(results) == [
        "tool", "format", "complete", "started_at", "mirror", "config", "phases",
    ]  # fmt: skip
    assert (results["tool"], results["format"], results["complete"]) == ("wiki_bench", 1, True)
    assert results["config"]["query_words"] is None
    assert results["started_at"] == "2026-01-02T03:04:05+00:00"
    assert results["mirror"]["loopback"] is True
    assert "mirror" not in results["config"]
    assert list(results["phases"]) == [
        "preflight", "sample", "search_serial", "search_load", "read", "scenarios",
    ]  # fmt: skip
    # 12 serial, 4 levels of 6, 3 tasks in 4 searching passes, and a tenth more.
    assert results["phases"]["sample"]["articles_wanted"] == 66
    assert results["phases"]["sample"]["articles"] == 66
    assert results["phases"]["sample"]["pool_phrases"] == 54
    assert results["phases"]["sample"]["misses"] > 0
    assert results["phases"]["sample"]["failures"] == {}
    assert results["phases"]["search_load"]["lexical"]["3"]["completed"] == 6
    assert [p.name for p in out.parent.iterdir()] == ["bench.json"]
    assert len(set(mirror.request_ids)) == len(mirror.request_ids)


@pytest.mark.contract
def test_run_output_never_holds_content_key_or_address(
    mirror: Mirror,
    out: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    assert run(mirror, out) == 0

    captured = capsys.readouterr()
    everything = out.read_text(encoding="utf-8") + captured.out + captured.err + caplog.text
    assert "search_load.lexical.3" in captured.out
    for secret in ("qx", "Zyxtitle", KEY, "127.0.0.1", str(out.parent)):
        assert secret not in everything
    drawn = [a["page_id"] for a in mirror.articles if int(a.get("page_id", 1)) > 100]
    assert drawn
    assert not any(page_id in everything for page_id in drawn)


@pytest.mark.contract
def test_run_refused_key_exits_two_and_writes_nothing(
    mirror: Mirror, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mirror.health_status = 401

    assert run(mirror, out) == 2

    assert not out.exists()
    assert capsys.readouterr().err.count("\n") == 1


@pytest.mark.contract
@pytest.mark.parametrize("status", ["building", "empty"])
def test_run_mirror_serving_nothing_exits_two(mirror: Mirror, out: Path, status: str) -> None:
    mirror.status = status

    assert run(mirror, out) == 2
    assert not out.exists()


@pytest.mark.contract
def test_run_unreachable_mirror_exits_two(out: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    code = main(["--out", str(out)], transport=httpx.MockTransport(refuse))

    assert code == 2
    assert "ConnectError" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.contract
def test_run_unusable_mode_is_skipped_with_reason(mirror: Mirror, out: Path) -> None:
    mirror.modes = ["lexical"]

    assert run(mirror, out) == 0

    phases = json.loads(out.read_text(encoding="utf-8"))["phases"]
    assert phases["preflight"]["modes_skipped"] == {
        "semantic": "the semantic index is not complete",
        "hybrid": "the semantic index is not complete",
    }
    assert list(phases["search_load"]) == ["lexical"]
    assert phases["scenarios"]["mode"] == "lexical"
    assert {s["mode"] for s in mirror.searches} == {"lexical"}


@pytest.mark.contract
def test_run_busy_semantic_counts_503_without_retrying(mirror: Mirror, out: Path) -> None:
    mirror.busy_modes = {"semantic"}

    assert run(mirror, out, "--modes", "semantic") == 0

    phases = json.loads(out.read_text(encoding="utf-8"))["phases"]
    assert phases["search_load"]["semantic"]["2"]["failures"] == {"503": 6}
    assert phases["search_load"]["semantic"]["2"]["per_second"] == 0.0
    assert phases["search_load"]["semantic"]["2"]["p50_ms"] is None
    serial = phases["search_serial"]["semantic"]
    sent = sum(s["count"] for s in serial.values()) + 2 * 6
    assert len([s for s in mirror.searches if s["mode"] == "semantic"]) == sent


@pytest.mark.contract
def test_run_questions_file_adds_a_question_set(mirror: Mirror, out: Path) -> None:
    golden = out.parent / "golden.jsonl"
    golden.write_text('{"question": "qxquestion one?"}\n\n{"question": "two?"}\n', "utf-8")

    assert run(mirror, out, "--questions", str(golden)) == 0

    text = out.read_text(encoding="utf-8")
    assert json.loads(text)["phases"]["search_serial"]["hybrid"]["question"]["count"] == 2
    assert "qxquestion" not in text


@pytest.mark.contract
def test_run_bad_questions_file_exits_two(mirror: Mirror, out: Path) -> None:
    golden = out.parent / "golden.jsonl"
    golden.write_text("not json\n", "utf-8")

    assert run(mirror, out, "--questions", str(golden)) == 2
    assert not mirror.request_ids


@pytest.mark.contract
def test_run_serial_phrases_are_disjoint_between_modes(mirror: Mirror, out: Path) -> None:
    assert run(mirror, out) == 0

    # The serial phase comes first: per mode, 4 phrases, the same 4 again and 4 titles.
    serial = mirror.searches[:36]
    lexical, semantic, hybrid = (
        {s["query"] for s in serial if s["mode"] == mode} for mode in wiki_bench.MODES
    )
    assert [len(lexical), len(semantic), len(hybrid)] == [8, 8, 8]
    assert len(lexical | semantic | hybrid) == 24


SMALL = (
    "--queries", "2", "--search-concurrency", "1,2", "--semantic-concurrency", "1",
    "--read-concurrency", "1", "--requests-per-level", "3", "--tasks", "1",
)  # fmt: skip


@pytest.mark.unit
def test_longest_words_ties_and_punctuation_keep_original_order() -> None:
    phrase = '"alpha," of (gamma) - bravo... delta'

    # Four words of five letters: the earlier ones win, and "of" and "-" never do.
    assert wiki_bench._longest_words(phrase, 3) == "alpha gamma bravo"
    assert wiki_bench._longest_words("\u201cab\u201d longest.", 5) == "ab longest"
    assert wiki_bench._longest_words("- ... !", 3) is None


@pytest.mark.contract
def test_run_query_words_sends_longest_words_of_each_phrase(mirror: Mirror, out: Path) -> None:
    assert run(mirror, out, *SMALL) == 0
    full = [s["query"] for s in mirror.searches]
    cut_mirror = Mirror()

    assert run(cut_mirror, out, *SMALL, "--query-words", "3") == 0

    cut = [s["query"] for s in cut_mirror.searches]
    assert {len(q.split()) for q in cut if "qx" in q} == {3}
    # Same seed, so the first serial phrase is the same one, reduced.
    assert cut[0] == wiki_bench._longest_words(full[0], 3)
    assert json.loads(out.read_text("utf-8"))["config"]["query_words"] == 3


@pytest.mark.contract
def test_run_failures_after_the_sample_still_complete(mirror: Mirror, out: Path) -> None:
    async def breaking(request: httpx.Request) -> httpx.Response:
        if mirror.searches:
            return error(500, "internal", "boom")
        return await mirror(request)

    argv = ["--out", str(out), "--max-page-id", str(MAX_ID), *SMALL]

    assert main(argv, transport=httpx.MockTransport(breaking), clock=ticking()) == 0

    results = json.loads(out.read_text("utf-8"))
    assert results["complete"] is True
    assert results["phases"]["search_load"]["lexical"]["1"]["failures"] == {"500": 3}


@pytest.mark.contract
def test_run_crash_in_a_phase_keeps_finished_phases(
    mirror: Mirror, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("crash")

    monkeypatch.setattr(wiki_bench, "scenarios", crash)

    with pytest.raises(RuntimeError):
        run(mirror, out, *SMALL)

    results = json.loads(out.read_text("utf-8"))
    assert results["complete"] is False
    assert list(results["phases"]) == [
        "preflight", "sample", "search_serial", "search_load", "read",
    ]  # fmt: skip
    assert [p.name for p in out.parent.iterdir()] == ["bench.json"]


def scripted_bench(replies: Callable[[int], httpx.Response]) -> tuple[Bench, list[int]]:
    """A bench whose n-th request (from 0) is answered ``replies(n)``; returns the ids sent."""
    sent: list[int] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        number = len(sent)
        sent.append(number)
        await asyncio.sleep(0)
        return replies(number)

    http = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(answer))
    return Bench(http, ticking()), sent


def found() -> httpx.Response:
    return httpx.Response(200, json={"results": []})


def load(bench: Bench, level: int, requests: int, max_failures: int) -> dict[str, Any]:
    """One lexical load level."""
    pool = wiki_bench.QueryPool(["a phrase"], [])
    levels = {"lexical": [level]}
    report = asyncio.run(
        wiki_bench.search_load(bench, ["lexical"], pool, levels, requests, max_failures)
    )
    return report["lexical"][str(level)]


@pytest.mark.contract
@pytest.mark.parametrize("level", [1, 4])
def test_set_consecutive_failures_stops_and_is_marked(level: int) -> None:
    bench, sent = scripted_bench(lambda n: error(503, "semantic_unavailable", "qxdetail"))

    stats = load(bench, level, requests=40, max_failures=3)

    assert (stats["stopped_early"], stats["stop_reason"]) == (True, "consecutive_failures")
    # Those already in flight when the third failed are still finished and counted.
    assert stats["requested"] == 40
    assert stats["sent"] == stats["count"] == len(sent)
    assert 3 <= len(sent) < 3 + level
    assert stats["failures"] == {"503": len(sent)}
    assert stats["error_codes"] == {"semantic_unavailable": len(sent)}


@pytest.mark.contract
def test_set_success_between_failures_resets_the_count() -> None:
    bench, sent = scripted_bench(lambda n: found() if n % 3 == 2 else error(500, "internal", ""))

    stats = load(bench, 1, requests=30, max_failures=3)

    assert stats["stopped_early"] is False
    assert (len(sent), stats["completed"], stats["failures"]) == (30, 10, {"500": 20})


@pytest.mark.contract
def test_set_scattered_failures_below_limit_runs_to_the_end() -> None:
    refused = {1, 5, 9}
    bench, sent = scripted_bench(lambda n: error(500, "internal", "") if n in refused else found())

    stats = load(bench, 2, requests=12, max_failures=2)

    assert stats["stopped_early"] is False
    assert "stop_reason" not in stats
    assert len(sent) == stats["sent"] == stats["requested"] == 12


@pytest.mark.contract
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(502, text="<html>qxdetail</html>"),
        httpx.Response(502, json=["qxdetail"]),
        httpx.Response(502, json={"error": "Qx Detail"}),
        httpx.Response(502, json={"error": "a" * 41}),
        httpx.Response(502, json={"error": "trailing\n"}),
    ],
)
def test_set_body_without_a_valid_code_counts_as_other(reply: httpx.Response) -> None:
    bench, _ = scripted_bench(lambda n: reply)

    stats = load(bench, 1, requests=1, max_failures=5)

    assert (stats["failures"], stats["error_codes"]) == ({"502": 1}, {"other": 1})


@pytest.mark.contract
def test_search_load_stopped_level_skips_higher_levels_and_runs_next_mode(mirror: Mirror) -> None:
    mirror.busy_modes = {"semantic"}
    pool = wiki_bench.QueryPool(["a phrase"], [])
    levels = {"semantic": [1, 2, 4], "hybrid": [1, 2]}

    report = asyncio.run(
        wiki_bench.search_load(
            bench_over(mirror), ["semantic", "hybrid"], pool, levels, 6, max_failures=2
        )
    )

    skipped = {"skipped": True, "skip_reason": "lower_level_stopped"}
    assert report["semantic"]["1"]["stopped_early"] is True
    assert (report["semantic"]["2"], report["semantic"]["4"]) == (skipped, skipped)
    assert [report["hybrid"][level]["completed"] for level in ("1", "2")] == [6, 6]
    assert len(mirror.searches) == 2 + 12


@pytest.mark.contract
def test_read_stopped_level_skips_higher_levels(mirror: Mirror) -> None:
    mirror.article_status = 500
    articles = [wiki_bench.SampledArticle(3, "Zyxtitle-3", 10, None)]

    report = asyncio.run(
        wiki_bench.read(bench_over(mirror), articles, [1, 2], requests=5, max_failures=1)
    )

    assert report["full_article"]["1"]["sent"] == 1
    assert report["full_article"]["1"]["error_codes"] == {"internal": 1}
    assert report["full_article"]["2"]["skip_reason"] == "lower_level_stopped"
    assert len(mirror.articles) == 3


@pytest.mark.contract
def test_run_refused_sets_are_reported_in_words_without_detail(
    mirror: Mirror, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mirror.busy_modes = {"semantic"}

    assert run(mirror, out, *SMALL, "--max-consecutive-failures", "1") == 0

    printed = capsys.readouterr().out
    saved = out.read_text("utf-8")
    assert "STOPPED EARLY after repeated failures, sent 1 of 3" in printed
    assert "by status: 503=1; by error code: semantic_unavailable=1" in printed
    assert json.loads(saved)["config"]["max_consecutive_failures"] == 1
    assert "busy with other searches" not in saved + printed


@pytest.mark.contract
def test_run_load_and_scenario_queries_are_new(mirror: Mirror, out: Path) -> None:
    assert run(mirror, out, *SMALL) == 0

    # Serial: 3 modes of 2 phrases twice and 2 titles. Load: 2 lexical levels, 1 each other.
    serial = {s["query"] for s in mirror.searches[:18]}
    load = [s["query"] for s in mirror.searches[18:30]]
    research = [s["query"] for s in mirror.searches[30:32]]
    multihop = [mirror.searches[i]["query"] for i in (32, 35)]
    new = load + research + multihop
    assert len(set(new)) == len(new) == 16
    assert not set(new) & serial
    phases = json.loads(out.read_text(encoding="utf-8"))["phases"]
    assert phases["search_load"]["lexical"]["2"]["reused_queries"] == 0
    assert phases["scenarios"]["multihop"]["concurrent_4"]["reused_queries"] == 0


@pytest.mark.contract
def test_run_short_pool_reuses_queries_and_exits_zero(mirror: Mirror, out: Path) -> None:
    # Ten articles exist: six for the serial slices, four for everything after.
    assert run(mirror, out, *SMALL, "--max-page-id", "30") == 0

    phases = json.loads(out.read_text(encoding="utf-8"))["phases"]
    assert phases["sample"]["pool_phrases"] == 4
    lexical = phases["search_load"]["lexical"]
    assert [lexical[level]["reused_queries"] for level in ("1", "2")] == [0, 2]
    assert lexical["2"]["completed"] == 3
    assert phases["scenarios"]["research"]["serial"]["reused_queries"] == 1


@pytest.mark.unit
def test_query_pool_with_nothing_fresh_cycles_over_sent_phrases() -> None:
    pool = wiki_bench.QueryPool([], ["a", "b"])

    assert pool.take(3) == (["a", "b", "a"], 3)


@pytest.mark.contract
@pytest.mark.parametrize(("held", "reused"), [(8, [0, 0]), (4, [0, 2])])
def test_read_full_article_levels_advance_through_sample(
    mirror: Mirror, held: int, reused: list[int]
) -> None:
    articles = [
        wiki_bench.SampledArticle(3 * n, f"Zyxtitle-{3 * n}", 10, None)
        for n in range(1, held + 1)
    ]
    mirror.titles = {a.title: a.page_id for a in articles}

    report = asyncio.run(wiki_bench.read(bench_over(mirror), articles, [1, 2], requests=3))

    # Only a full read asks past the first window.
    second = [a["page_id"] for a in mirror.articles if a["offset"] == str(WINDOW)]
    assert len(second) == 6
    assert len(set(second)) == min(held, 6)
    assert [s["reused_articles"] for s in report["full_article"].values()] == reused


@pytest.mark.contract
def test_sample_404_is_a_miss_not_a_failure(mirror: Mirror) -> None:
    articles, report = asyncio.run(
        wiki_bench.sample(bench_over(mirror), seed="s", wanted=6, max_page_id=MAX_ID)
    )

    assert len(articles) == 6
    assert report["misses"] == report["draws"] - 6
    assert report["failures"] == {}
    assert report["phrase_queries"] == 6
    assert (report["read"]["count"], report["read"]["failures"]) == (6, {})
    assert (report["miss"]["count"], report["miss"]["failures"]) == (report["misses"], {})
    assert report["read"]["p50_ms"] == report["miss"]["p50_ms"] == 1.0


@pytest.mark.contract
def test_run_twenty_failures_in_a_row_abort_with_exit_two(
    mirror: Mirror, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mirror.article_status = 500

    assert run(mirror, out) == 2

    assert len(mirror.articles) == 20
    assert "sample aborted" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.contract
@pytest.mark.parametrize("level", [1, 3, 5])
def test_search_load_in_flight_never_exceeds_level(mirror: Mirror, level: int) -> None:
    pool = wiki_bench.QueryPool(["a phrase"], [])

    asyncio.run(
        wiki_bench.search_load(
            bench_over(mirror), ["lexical"], pool, {"lexical": [level]}, requests=12
        )
    )

    assert mirror.peak["/v1/wiki/search"] == level
    assert len(mirror.searches) == 12


@pytest.mark.contract
def test_read_full_follows_next_offset_to_the_end(mirror: Mirror) -> None:
    article = asyncio.run(bench_over(mirror).read_full(3))

    assert article.failure is None
    assert article.text == text_of(3)
    assert article.windows == len(mirror.articles) > 1


@pytest.mark.contract
def test_read_full_offset_that_does_not_advance_stops(mirror: Mirror) -> None:
    mirror.stall = True

    article = asyncio.run(bench_over(mirror).read_full(3))

    assert article.failure == "offset_stalled"
    assert len(mirror.articles) == 1


@pytest.mark.contract
def test_read_full_endless_article_stops_at_the_window_cap() -> None:
    def endless(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        body = {"page_id": 3, "title": "t", "text": "x", "total_chars": 1}
        return httpx.Response(200, json={**body, "next_offset": offset + 1})

    http = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(endless))

    article = asyncio.run(Bench(http, ticking()).read_full(3))

    assert (article.failure, article.windows) == ("window_cap", 200)


@pytest.mark.contract
def test_window_transport_error_is_counted_by_class_and_sent_once() -> None:
    sent: list[httpx.Request] = []

    def time_out(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    http = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(time_out))

    reply = asyncio.run(Bench(http, ticking()).window(page_id=3))

    assert (reply.failure, len(sent)) == ("ReadTimeout", 1)


@pytest.mark.contract
def test_run_scenarios_report_calls_per_task(mirror: Mirror, out: Path) -> None:
    assert run(mirror, out) == 0

    scenarios = json.loads(out.read_text(encoding="utf-8"))["phases"]["scenarios"]
    windows = {n: -(-len(text_of(n)) // WINDOW) for n in (3, 6, 9)}
    assert scenarios["mode"] == "hybrid"
    for name in ("serial", "concurrent_4"):
        assert scenarios["research"][name]["calls_per_task"] == {
            "searches": 1.0,
            "article_requests": float(sum(windows.values())),
            "articles": 3.0,
        }
        # The fake answers every hop with the same top article, so one distinct article.
        assert scenarios["multihop"][name]["calls_per_task"] == {
            "searches": 3.0,
            "article_requests": float(3 * windows[3]),
            "articles": 1.0,
        }
        assert scenarios["enrich"][name]["calls_per_task"] == {
            "searches": 0.0,
            "article_requests": 20.0,
            "articles": 0.0,
        }


@pytest.mark.contract
@pytest.mark.parametrize(
    "bad",
    [
        ["--queries", "0"],
        ["--query-words", "0"],
        ["--query-words", "13"],
        ["--max-consecutive-failures", "0"],
        ["--tasks", "many"],
        ["--search-concurrency", "1,257"],
        ["--read-concurrency", "0"],
        ["--modes", "lexical,fuzzy"],
        ["--timeout", "nan"],
        ["--mirror", "mirror-host:8300"],
    ],
)
def test_main_bad_value_exits_two(out: Path, bad: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--out", str(out), *bad])

    assert stopped.value.code == 2


@pytest.mark.contract
def test_main_missing_output_directory_exits_two(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--out", str(tmp_path / "absent" / "bench.json")])

    assert stopped.value.code == 2


@pytest.mark.unit
def test_write_atomically_failed_dump_keeps_old_file(out: Path) -> None:
    out.write_text("old", "utf-8")

    with pytest.raises(TypeError):
        wiki_bench._write_atomically(out, {"bad": object()})

    assert out.read_text("utf-8") == "old"
    assert [p.name for p in out.parent.iterdir()] == ["bench.json"]
