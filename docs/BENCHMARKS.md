# Benchmarks: how fast the mirror answers

**Audience:** someone deciding whether the mirror is fast enough for their agents, or checking a box against the
reference one. It records what a load test measured on the reference box on 2026-12-30, how that compares with the
limits Wikipedia publishes for its own API, and what limits the mirror now. [PERFORMANCE.md](PERFORMANCE.md) says
which resource each stage needs; this file is only about serving.

Every figure here was **measured** on 2026-12-30 with [`tools/wiki_bench.py`](../tools/wiki_bench.py) unless it is
marked **arithmetic** (derived here, working shown) or **estimate**. Counts are given because several samples are
small.

## The short answer

| What | Mirror, reference box | Wikipedia's API, by its published limit | Ratio |
|---|---|---|---|
| Keyword search, new three-word query | 27 to 31 a second; 62 to 81 ms each | 3.33 requests a second | about 9x |
| Keyword search, new sentence-length query | 19 a second; 89 ms each | 3.33 a second | about 6x |
| Semantic search, new question | 23 a second at four in flight; 272 ms each | 3.33 a second, for its keyword search | about 7x |
| Hybrid search, new question | 12 a second at four in flight; 164 ms each | 3.33 a second, for its keyword search | about 3.5x |
| Whole article, plain text | 460 to 540 a second; 5 to 7 ms each | 3.33 a second (one whole-article extract per request) | about 150x |

For one agent that makes a few dozen searches and reads in a task, the mirror is not what it waits for: a search is
answered in well under a third of a second and an article in a few milliseconds, with no quota to stay under.

The ratios are **arithmetic** against 200 requests a minute, the limit Wikimedia publishes for an identified client
without an established account ([below](#the-comparison-with-wikipedias-api)). No request was sent to Wikipedia: its
side of the table is its documented allowance, not a measured speed, and it publishes no latency figure.

## How it was measured

- **The box.** The reference box: an LXC limited to 6 cores, 32 GB of RAM, Qdrant capped at 28 GiB, NVMe
  ([PERFORMANCE.md](PERFORMANCE.md#the-reference-box)). The December 2026 snapshot: 41.8M passages in each index.
- **The client** ran on the box itself and called the API over loopback with the box's own key, so it shared the 6 cores
  with the API and Qdrant, and the figures hold no network time. A client elsewhere on the LAN adds its round trip and
  takes no cores from the box.
- **New queries every time.** A query the index has answered before comes back from cache (a repeated keyword search
  took 33 ms), so every set used queries and articles no earlier set had touched. Keyword queries were words taken
  from random articles: the three longest words of a phrase, or the whole phrase of 8 to 12 words. Semantic and hybrid
  queries were article titles and phrases.
- **Rates are completed requests a second** at a fixed number in flight, failures excluded. Times are medians
  through the HTTP API.
- **Two states of the box were measured.** In the morning: Qdrant with 2 search threads and the previous month's
  keyword index still loaded beside the current one, 1,000 requests per level. In the afternoon: 8 search threads
  and the previous month's index deleted, in four runs of about two minutes each, 200 to 400 requests per keyword
  level and 60 per semantic one. The afternoon state is what the table above shows.

## Results

### Keyword search

| In flight | Morning: rate, median, failed | Afternoon: rate, median, failed |
|---|---|---|
| 1 | 3.2/s, 298 ms, none | 12 to 16/s, 62 to 81 ms, none |
| 8 | 6.7/s, 1.18 s, none | 24.7/s, 322 ms, none |
| 16 | 6.7/s, 2.36 s, none | 27.4 to 30.5/s, 0.50 to 0.58 s, none |
| 32 | 3.0/s, 56% failed | 28.5 to 30.9/s, 0.95 to 1.10 s, none |
| 64 | 0.5/s, 94% failed | 28.4/s, 2.16 s, none |
| 128 | 100% failed | not run |

Three-word queries. A sentence-length query (the whole phrase) took a median 89 ms alone and ran at 19.4 a second at
16 in flight (200 requests, none failed).

The morning's collapse past 16 in flight had two causes, both since addressed: Qdrant answered with two threads while
four cores sat idle, and the API kept handing it queries it had already given up on, which queued inside Qdrant for 17
to 31 seconds. Qdrant now runs 8 search threads (`deploy/qdrant.yaml`), and the API admits at most 16 index queries
at once and refuses the rest as `503 search_busy` after a 2-second wait ([API.md](API.md#limits-and-logging)). The
afternoon runs were made before that limit was deployed; they show that with 8 threads nothing is gained past 16 in
flight, which is why the limit is 16.

### Semantic and hybrid search

| Test | Morning | Afternoon |
|---|---|---|
| Semantic, one at a time | 2.76 s (n=96) | 272 ms (n=19) |
| Semantic, the same question again | 2.35 s (n=96) | 65 ms (n=19) |
| Semantic, four in flight | not measured | 22.8/s, 159 ms (n=60, none failed) |
| Hybrid, one at a time | 2.85 s (n=95) | 164 ms (n=20) |
| Hybrid, four in flight | not measured | 11.7/s, 335 ms (n=200, none failed) |

The morning figures are what an index that does not fit in memory looks like. With two keyword indexes loaded, Qdrant
held 14.0 GiB of its 28 GiB cap as fixed memory and had 13.7 GiB left for cache; the semantic index's working set did
not fit, so each query read its pages from disk again and a repeated question was no faster. Deleting the previous
month's keyword index left 8.0 GiB fixed and a cache that grew to 17.6 GiB, and semantic search became ten times
faster alone. The maintenance job now deletes that copy 48 hours after a new index starts serving
([D23](DECISIONS.md#d23)). Qdrant was restarted right after the deletion that day, to change its search threads, so
whether it gives a deleted collection's memory back without a restart is **not measured**; the first deletion by the
maintenance job will show it.

Right after Qdrant restarts the cache is empty: the first semantic run of the afternoon, started three minutes after
the restart, measured 1.08 s alone and 3.9 a second at four in flight. The figures in the table are from the run
after it.

Semantic search is limited by the embedding of the question, not by the index. At most four questions are embedded at
once and a fifth is refused ([D10](DECISIONS.md#d10)): at eight in flight, 38 of 60 searches were refused that way, as
designed. The embedding server is outside the mirror; it failed to answer within 15 seconds twice during the day
(shared GPU nodes busy or asleep), and each time the search was refused as `semantic_unavailable`, never answered
with keyword results.

### Article reads

| Test | Result |
|---|---|
| First window of an article, one at a time | 4.7 to 5.2 ms, about 190 to 210 a second |
| A page id that does not exist | 4.0 ms |
| Whole article, 4 in flight | 458 to 537 a second, 6 to 7 ms |
| Whole article, 16 to 256 in flight (morning, 1,000 per level) | 425 falling to 319 a second, none of 6,000 failed |

The sampled articles averaged 4,169 characters (median 2,065; 11,000 articles). Reads do not touch Qdrant: they are
bound by the one Python process that serves the API, which is why more in flight does not raise the rate.

### Whole tasks

Three tasks an agent might do, each timed from first call to last. Keyword mode; afternoon figures, 5 to 10 tasks per
set, so read them as rough.

| Task | Calls | Mirror, one at a time | Mirror, four at once | Wikipedia at 3.33 calls/s (arithmetic) |
|---|---|---|---|---|
| Research: one search, then read the top three articles whole | 4 | 10 to 12 tasks/s | 21 to 28 tasks/s | 0.83 tasks/s |
| Multi-hop: three searches in a row, reading about 2.5 articles | about 5.5 | 5 tasks/s | 8 to 9 tasks/s | 0.61 tasks/s |
| Enrich: look up 20 titles and read each one's opening | 20 | 11 tasks/s | 23 to 28 tasks/s | 0.17 tasks/s, or 3.33 with intros batched 20 to a request |

In hybrid mode the research task ran at 3.5 a second alone and 6.0 at four at once, the multi-hop task at 1.5 and 3.7
(3 tasks per set).

## The comparison with Wikipedia's API

Wikimedia's published limits, read on 2026-12-30
([Wikimedia APIs/Rate limits](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits), last edited 2026-11-08; the
page says the limits are new in 2026 and subject to change):

| Client | Requests a minute |
|---|---|
| Unidentified (no compliant User-Agent) | 10 |
| Unauthenticated with a compliant User-Agent, or an account that is new or has few edits | 200 |
| Account of an established editor | 2000 |

- The limits are per user and count Action API and REST API requests together, search and reads alike. The same page
  asks clients to keep to 3 or fewer concurrent requests.
- One Action API request may name 50 titles
  ([API:Query](https://www.mediawiki.org/wiki/API:Query)), and the plain-text extract of an article returns several
  articles per request only for their introductions, at most 20
  ([Extension:TextExtracts](https://www.mediawiki.org/wiki/Extension:TextExtracts)). So introductions batch 20 to a
  request; whole articles as plain text are one per request.
- **Arithmetic:** 200 a minute is 3.33 a second. That is the column used above: the allowance of an agent that
  identifies itself and has no established editor account. An established editor's 2000 a minute is 33 a second,
  about what the mirror's keyword search does on this box.

What the comparison leaves out, in Wikipedia's favour: its search is over the live encyclopedia, not a monthly
snapshot, and its latency was not measured here. In the mirror's favour: no quota at all, search by meaning as well
as by keyword, passages with citations instead of pages, and nothing leaving the network.

## What limits it now

| Path | Limit on the reference box | What would move it |
|---|---|---|
| Keyword search | CPU: 8 search threads used about 4.2 of the 6 cores at 28 a second | More cores; fewer, larger index segments (not measured) |
| Semantic search | The cap of four embeddings at once, then the embedding server | Raising the cap, at the shared GPU server's cost |
| Hybrid search | Its two index queries run one after the other | Running them at once (estimate: about 18 to 20 a second at four in flight) |
| Article reads | One Python process | More API processes, which would take cores from Qdrant |
| Any search, first minutes after a Qdrant restart | An empty page cache | Time: the second run was at full speed |

None of these was pursued further. The mirror's use is a handful of agents on a LAN, one at a time, and the measured
rates are far above that; the one change kept from the list is [D23](DECISIONS.md#d23), because without it semantic
search falls back to the morning's figures for most of every month.

## Running it again

The tool needs a client key in `WIKI_MIRROR_API_KEY` and sends only searches and reads. Its results hold no query
text, title, page id, key or address. One mode per run keeps a run near two minutes:

```bash
python tools/wiki_bench.py --out kw.json --mirror http://127.0.0.1:8300 --modes lexical --seed kw1 \
    --query-words 3 --queries 40 --search-concurrency 8,16,32 --read-concurrency 4 \
    --requests-per-level 300 --tasks 10 --timeout 10
python tools/wiki_bench.py --out sem.json --mirror http://127.0.0.1:8300 --modes semantic --seed sem1 \
    --queries 20 --semantic-concurrency 4 --read-concurrency 4 --requests-per-level 60 --tasks 3 --timeout 20
```

Use a new `--seed` for every run, or the queries repeat and the cache answers them. A set stops after 50 failures in
a row and says so, and failures are counted by the API's error code, so a refused set is not read as a measured one.
Run semantic and hybrid as separate invocations: a pause of semantic search (the embedding breaker, 30 seconds)
would otherwise carry from one into the other.
