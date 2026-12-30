# Performance and hardware selection

**Audience:** someone sizing hardware for the mirror, or tuning a box that is slower than it should be. It says, for
each stage of the pipeline, what limits it, which resource matters (CPU cores, single-core speed, GPU, RAM, disk, network),
what was measured on the reference box and which setting moves it. [SIZING.md](SIZING.md) holds the data and memory
arithmetic; [OPERATIONS.md](OPERATIONS.md) holds the procedures; [DECISIONS.md](DECISIONS.md) holds the reasoning
behind each setting. This file ties them together by stage.

Every figure carries one of these labels, and a figure with neither is a bug in this file:

* **Measured**: observed on the reference box (below) on the date given, with the source section.
* **Arithmetic**: derived here from measured figures; the working is shown.
* **Estimate**: reasoned, not observed. Nothing here is a tested minimum or a benchmark of throughput.

Status of this file: 2026-12-04. The next re-measurement is the 2027-01-02 build, which is the first to run with the
December changes ([D16](DECISIONS.md#d16), [D17](DECISIONS.md#d17)) from the start.

## Where the time goes

A month's work, and what limits each part. "Reference" is the box described in the next section.

| Stage | Reference box, measured | What limits it | Resource that matters | Main setting |
|---|---|---|---|---|
| [Download](#download) | about 40 min for 151 GB (2026-12-02) | Network and the NAS's write speed; Enterprise serves the chunks quickly | WAN bandwidth, NAS write | `download_concurrency` (4) |
| [Parse](#parse) | about 1 h 46 min (2026-12-02) | CPU, one chunk per worker process | Cores, single-core speed | `parse_workers` (5) |
| [Keyword index](#keyword-index-build) | about 7 h 16 min (2026-12-02) | Encoder CPU, then Qdrant's upserts and one-at-a-time merges | Cores, single-core speed, NVMe | `parse_workers`, `optimizer_cpu_budget` |
| [First embedding run](#embedding) | about 2 days (220 passages/s, 2026-10-22); about 3 with Qdrant's graph build ([OPERATIONS.md](OPERATIONS.md#the-semantic-index-w2-the-first-embedding-run)) | The embedding server's GPUs | GPU compute | `embedding_concurrency`, `embedding_batch` |
| [Monthly catch-up](#the-monthly-semantic-catch-up) | about 2 hours to apply, then hours of Qdrant indexing and vacuum (2026-12-04) | The embedding cluster, then Qdrant's optimizer | GPU compute, then cores and NVMe | `embedding_concurrency`, `optimizer_cpu_budget` |
| [Search](#search-serving) | 62-89 ms keyword, 272 ms semantic, 164 ms hybrid for a new question; about 30 keyword searches a second (2026-12-30, [BENCHMARKS.md](BENCHMARKS.md)) | Page cache for Qdrant's hot set, then CPU for keyword search and the embedding cap for semantic | RAM, cores, NVMe | Qdrant's `MemoryMax` and `max_search_threads`, ZFS `recordsize` |

The three build stages run one after another, so the 2026-12-02 build's stages add up to about 9 h 42 min
(arithmetic: 40 min + 1 h 46 min + 7 h 16 min). Those three stage times come from the build log of that run and are not
recorded elsewhere in these docs. The first build, on six cores, took about 13.5 hours end to end, with the stage
timings not recorded separately ([SIZING.md](SIZING.md#minimum-hardware-by-stage)).

## The reference box

All measured figures in this file come from the maintainer's deployment unless a line says "local benchmark".

| Part | What it is |
|---|---|
| Container | A Proxmox LXC, Debian 12, on a host that other containers share, 32 GB RAM (8 GB until 2026-10-17, 16 GB until 2026-11-27). **CPU: 6 cores, enforced since 2026-12-17** (`cores: 6`, `cpulimit: 6`). It had 6 vCPU until 2026-11-27; from then until 2026-12-17 it ran with no CPU limit across the 36 threads of one NUMA node, which these docs recorded as "24 vCPU". So a figure measured between those dates was not held to 6 cores, and one measured since is. Inside the container `nproc` still says 36, because the limit is on CPU time and hides no CPU |
| Local disk | A ZFS pool on two NVMe drives in a mirror, shared with other guests. The article stores and Qdrant each have a dataset of their own with `recordsize=16K` and `primarycache=all` since 2026-11-28/29 |
| Snapshot storage | An NFS dataset on a NAS, mounted on the Proxmox host and bind-mounted at `/mnt/wikipedia` |
| Embedding server | The maintainer's own router in front of Ollama nodes running bge-m3 on consumer GPUs: four nodes in October, five by the 2026-12-01 load test ([DESIGN.md §12.5](DESIGN.md#125-first-semantic-build-w2)). The docs record no GPU models, and none is assumed here |
| Qdrant | 1.12.6, the pin since 2026-12-04 ([D18](DECISIONS.md#d18)); every measurement below dated before that was taken on 1.12.4 |
| Corpus | 7.3 million articles, 41.8 million passages ([SIZING.md](SIZING.md#stores-on-local-disk)) |

Most of the settings the box runs with are the code's defaults. Three differ, and each is a deliberate departure:
`embedding_concurrency` 32 and `embedding_batch` 16 (the defaults are 16 and 8, sized for a four-node cluster), and the
Qdrant optimizer budget of 8 (it was 3 until 2026-12-04, and it was measured before the 6-core limit; under the limit
it has not been measured again). `parse_workers` is 5, the value chosen for six cores, which is what the box has
([`deploy/mirror.yaml`](../deploy/mirror.yaml)).

## Download

**What it does.** Four chunks at a time (`download_concurrency`, 1 to 8) of 236-372 MB each, 435 chunks, 151 GB, written
to the NAS with resume, from presigned S3 URLs
([DESIGN.md §11](DESIGN.md#11-w0-what-the-box-and-the-account-turned-out-to-be-2026-10-16)).

**Measured.** One chunk downloaded in 6 s, which put the whole download at about 45 minutes (2026-10-16,
[SIZING.md](SIZING.md#raw-data)). The 2026-12-02 build downloaded in about 40 minutes: 151 GB in 2,400 s is
about 63 MB/s, or 0.5 Gbit/s (arithmetic).

**What matters.**

* **WAN bandwidth.** The only stage where the internet link matters. A link at or above about 0.5 Gbit/s sustained
  gives the figure above; a 100 Mbit/s link would need about 3.4 hours (arithmetic: 151 GB / 12.5 MB/s), which a
  monthly job tolerates. The design judges the download not worth optimising ([DESIGN.md §12.1](DESIGN.md#121-what-constrains-it)).
* **The NAS's sustained write.** The download needs the NAS to take about 63 MB/s for 40 minutes (arithmetic). Parse then
  reads the same files back at about 24 MB/s on average (arithmetic: 151 GB over 1 h 46 min), so the NAS is not a
  read bottleneck at today's parse speed. Snapshots are read sequentially, once per build, which is why NFS is fine
  for them and nothing else ([ARCHITECTURE.md](ARCHITECTURE.md#data-layout)).
* **The download budget.** A failed or corrupt chunk is deleted and fetched again, and counts against the monthly
  budget of 1,200 chunk downloads (a full pull is 435; Enterprise's free tier allows 1,500), so a flaky NAS or link
  costs budget as well as time.

**Knobs.** `download_concurrency` (default 4, up to 8). Not measured beyond the default, and not worth tuning unless the
download is the longest stage on your link. Raise it only with the NAS's write speed in view.

## Parse

**What it does.** Each worker process takes one chunk, unpacks about 2.1 GB of NDJSON, parses each article's HTML with
lexbor (a C parser) and streams plain text to a zstd spool; the parent process is the single SQLite writer. At most
`parse_workers + 1` chunks are in flight, so the spool stays bounded ([ARCHITECTURE.md](ARCHITECTURE.md#components)).

**Measured.** About 1 h 46 min on 2026-12-02 with `parse_workers` at 5, on the reference box while it had no CPU limit. That is 4.1 chunks a minute
overall, or about 73 s per chunk per worker (arithmetic: 5 workers x 106 min / 435 chunks), about 29 MB/s of
uncompressed NDJSON per worker. The standard library's HTML parser was projected at most of a day on six cores
(SIZING.md), which is why the parser is lexbor.

**What matters.**

* **Core count, through the worker count.** Parse is CPU-bound and the workers do not share work except through the
  one writer. On the reference box `parse_workers` is 5 and the container has 6 cores, so there is no idle core to
  give it. (This paragraph used to say parse left 18 cores unused; that was true only between 2026-11-27 and
  2026-12-17, when the container had no CPU limit, [the reference box](#the-reference-box).)
* **Single-core speed.** Each chunk is one worker's job, so a faster core shortens the 73 s directly.
* **Not the disk or the NAS**, at this speed (above).

**Knobs.** `parse_workers` (default 5, allowed 1 to 32). It also sets the number of encoder processes of the index stage
([Keyword index build](#keyword-index-build)), so raising it changes both stages.

**Estimate, not measured.** Parse time should fall close to in proportion to workers until the single SQLite writer
in the parent, the NAS's read speed (about 24 MB/s per 5 workers today, so about 5 MB/s per worker) or the build unit's
memory cap (`MemoryMax=5G`, [Memory budget](#memory-budget)) binds. The cap is the one to watch: the docs record no
peak for the build unit, so raise the count in steps and watch the unit's memory. An unmeasured step on a box that
ships to production belongs on a branch first ([CLAUDE.md](../CLAUDE.md), constraint 2).

## Keyword index build

**What it does.** Each article is cut into passages by the vendored chunker, encoded to a hashed-BM25 sparse vector by
`parse_workers` encoder processes, and upserted into a new Qdrant collection beside the serving one. Qdrant merges the
small segments as the load goes, capped at 400,000 KB per segment and one optimization at a time. At the end the alias
moves ([ARCHITECTURE.md](ARCHITECTURE.md#the-build-stage-by-stage)).

**Measured.**

| Run | Passages | Time | Rate | Source |
|---|---|---|---|---|
| First build, 6 cores | 41,590,915 | about 7.7 to 10 h (of 13.5 h in all; arithmetic) | 1,150-1,500 passages/s | 2026-10-17/18, [DESIGN.md §12.8](DESIGN.md#128-phases-and-measurements) |
| 2026-12-02 build, no CPU limit at the time, `parse_workers` 5 | about 41.8 million | 7 h 16 min | about 1,600 passages/s (arithmetic) | the run's build log |

The first row's time is arithmetic from the rate (41.6M / 1,500 to 41.6M / 1,150 per second). Indexing used CPU only.

**What matters.**

* **Encoder CPU.** Five processes encode in parallel; the Dec rate is about the six-core rate plus a little, which
  fits a stage still paced by five workers. Which of the encoders and Qdrant limits it on the reference box has not been
  measured.
* **Qdrant's single-threaded work.** In Qdrant 1.12.4 the point copy of a merge runs on one thread, and the sparse
  inverted-index builds of the keyword collection are not given the optimizer's thread permit, so those phases hold the
  CPU budget without using it ([`deploy/qdrant.yaml`](../deploy/qdrant.yaml)). More cores do not speed them; a faster
  core does. Merges run
  **one at a time** across the node on purpose: the 2026-10-17 out-of-memory kills were concurrent lexical merges, each
  building an inverted index on the heap ([D8](DECISIONS.md#d8)).
* **Memory, as a limit and not a speed-up.** Qdrant's anonymous memory peaked at 5.1 GB in the last merges of the first
  build and rests at 4.3 GB. With two keyword indexes side by side during a monthly build it measured 13.7 GB
  (2026-11-27, [D11](DECISIONS.md#d11)). The unit cap is not meant to be a throttle: `MemoryHigh` was tried at 3G and
  throttled the build into timeouts (a single upsert waited 144 s, 2026-10-17), so there is none.
* **Disk.** The build writes a 25 GB store and a 37 GB collection while the previous ones still serve, so about 100 GB
  more than a serving box holds, and refuses to start below `min_free_disk_gb` (20). It runs at `Nice=10` with idle I/O
  priority, so a busy box (many searches, a catch-up) lengthens it.

**Knobs.** `parse_workers` for the encoders; `optimizer_cpu_budget` in `qdrant.yaml` for the merges (8 now, which
admits one job at a time; do not set 12 or more without also setting `max_indexing_threads` on every collection, a rule
a test holds, [D17](DECISIONS.md#d17)). The segment cap and one-at-a-time rule are the memory guard, not a tuning
knob.

## Embedding

The semantic index needs every passage embedded once, and then only what changed each month. This is the one stage
that needs a GPU.

**What the work is.** bge-m3 has about 568M parameters, of which about 305M are in the transformer layers and do the
matrix work. A forward pass costs about 0.63 GFLOP per token; the corpus is about 7.4 billion tokens; the whole job is
about 4.7 exaFLOPs ([SIZING.md](SIZING.md#compute-to-embed-the-corpus-estimates)). The average real passage is 209
tokens (measured 2026-12-01, [OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up)).

**Measured on the reference cluster.**

| Date | Test | Result | Source |
|---|---|---|---|
| 2026-10-16 | About 2,000-character passages, 1 / 8 / 32 requests in flight | 14.5 / 49.5 / 65.7 passages/s; "busy" at 64 and above | [EVALUATION.md](EVALUATION.md#embedding-rates) |
| 2026-10-18 | About 720-character passages, four nodes | 277 passages/s (0.20M characters/s), levelling off at 16 in flight | EVALUATION.md |
| 2026-10-18 | The same, batch of 1, 16, 32 texts per request | 268, 267, 264 passages/s: batch size does not change speed | EVALUATION.md |
| 2026-10-22 | The first full run, 41,590,915 passages | 220 passages/s overall, about two days | [D8](DECISIONS.md#d8) |
| 2026-12-01 | Load test, five bge-m3 nodes | 45-50k tokens/s, about 210-240 real passages/s | [OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up) |

The tokens-per-second and passages-per-second figures agree: 45,000 to 50,000 tokens/s over 209 tokens a passage is
215 to 239 passages/s (arithmetic). The effective compute works out to about 29 TFLOPS across four nodes, about 7 per
node, against the GPUs' much higher peak ratings: small-batch serving reaches 20-40% of peak, so size from a measured
rate and not from a data sheet ([SIZING.md](SIZING.md#compute-to-embed-the-corpus-estimates)).

**What matters.**

* **GPU compute, almost entirely.** On the cluster, batch size adds nothing and concurrency stops helping at the
  nodes' slot count, so the GPUs are the limit. Throughput scales with the number of nodes and with each GPU's
  effective TFLOPS: hours for the whole corpus are about 1,300 divided by effective TFLOPS (SIZING.md rule of thumb,
  an estimate from one calibration).
* **VRAM, as a threshold.** bge-m3's weights are about 1.1 GB at FP16 (arithmetic: 568M x 2 bytes), and the
  smallest cards in the reference cluster hold it. More VRAM buys room for more parallel sequences or for other models on the same node,
  not a faster sequence (estimate; no VRAM-scaling test was run).
* **The node count and its slot count.** On the reference cluster each node's bge-m3 runner takes one sequence at a time
  and the router admits four per node; that structural limit is why 16 requests in flight was the knee for four nodes
  (2026-10-18). That is the router's behaviour, not the mirror's; a plain Ollama node takes `OLLAMA_NUM_PARALLEL`
  requests at once.
* **Passage length.** The rate is per passage, so longer passages are slower: 277/s at 720 characters against 132/s at
  2,000 characters, though the characters per second rise (0.20M against 0.26M).
* **The mirror's own CPU and disk were not the limit** of the runs above: the cluster paced them (the catch-up's busy
  seconds, below). The embed unit holds `MemoryMax=2G` and uses a few hundred MB.
* **Model residency.** Ollama unloads a model after five idle minutes (`OLLAMA_KEEP_ALIVE`). A continuous run keeps it
  loaded; the first search after an idle gap pays a load, about 1.5 s on the reference box
  ([API.md](API.md#performance-and-capacity)). On a node that also serves other models, a model evicted between
  searches costs every semantic query the same load.

**Without a GPU.** [OPERATIONS.md](OPERATIONS.md#the-embedding-server) says that on a CPU the 41.6M passages take
weeks. The arithmetic: at the 1,300-hours-per-TFLOPS rule, a machine that sustains 1 effective TFLOPS on bge-m3 would
need about 1,300 hours (54 days), and one that sustains 3 would need about 18 days. These are illustrations of the
scaling, not claims about any CPU; the effective rate of your own machine is measured by embedding 10,000 real passages
and dividing 0.63 GFLOP times their token count by the wall time. Whether a CPU answers the one short question of a
search acceptably is not measured (25-70 ms warm is the reference GPU server's figure).

**Time by passage rate (arithmetic).** What a given sustained rate means for the mirror's two jobs. The first run
embeds 41,848,746 passages once; a monthly catch-up embeds about 1.64 million (December 2026: 1,643,756).

| Sustained passages/s | First full run | One month's catch-up embeddings |
|---|---|---|
| 10 | 48 days | 46 hours |
| 25 | 19 days | 18 hours |
| 50 | 9.7 days | 9.1 hours |
| 100 | 4.8 days | 4.6 hours |
| 220 (measured, first run) | 2.2 days | 2.1 hours |
| 240 (measured ceiling, five nodes) | 2.0 days | 1.9 hours |
| 500 | 23 hours | 55 minutes |
| 1,000 | 12 hours | 27 minutes |

The first run also needs about a further day for Qdrant's graph build ([OPERATIONS.md](OPERATIONS.md#the-semantic-index-w2-the-first-embedding-run)).
A box that only needs the keyword index has no use for any of this.

**Estimating your own run.** One number decides it: the passages a second your embedding server sustains on real
passages.

> days for the whole of English Wikipedia = about **480 / passages per second**

(41,848,746 passages / 86,400 seconds a day = 484; arithmetic.) Three ways to get that number, cheapest first:

1. **Start the run and read it.** `wiki-mirror embed-now`, then `wiki-mirror logs embed`: every minute the run logs
   its passages a second over the last minute and overall, and its own estimate of the time left. The reader's
   settings page shows the same percent complete and time remaining ([OPERATIONS.md](OPERATIONS.md#the-reader)).
   The run is checkpointed, so stopping it after a few minutes loses nothing
   ([interruptions and resuming](OPERATIONS.md#interruptions-and-resuming)). Read it after a few minutes, not the
   first: the reference run began at about 175 passages/s and averaged 220 over the whole corpus, because the rate
   depends on passage length.
2. **From tokens a second**, if your server reports them: passages/s = tokens/s / 209 (the average real passage,
   measured above). The reference cluster's 45,000 to 50,000 tokens/s is 215 to 239 passages/s.
3. **From effective TFLOPS**, if you have calibrated them: hours = about 1,300 / effective TFLOPS
   ([SIZING.md](SIZING.md#compute-to-embed-the-corpus-estimates)). Do not use a GPU's rated peak: small-batch
   embedding serving reached 20-40% of it here.

The only hardware this was measured on is the reference cluster: four nodes with consumer GPUs gave 220 passages/s
(about 55 a node), and a fifth node took the ceiling to about 240. No figure for a particular GPU model is given
because none was measured in isolation; measure yours with the first method.

**Knobs.**

| Setting | Default | Reference box | Guidance |
|---|---|---|---|
| `embedding_concurrency` | 16 | 32 | Requests in flight. Set it above the cluster's slots so the GPUs never wait. One Ollama node: `OLLAMA_NUM_PARALLEL` plus 2 (6 for 4); a smaller cluster about four per node. More only queues; on a router with a shared queue, too many requests refuse other clients' live queries |
| `embedding_batch` | 8 | 16 | Texts per request. Chosen for the server's bookkeeping and query latency, not speed (measured above) |
| `embedding_headers` | none | the maintainer's router's priority header | Lets the bulk run yield to interactive traffic, where the server supports it |

([`deploy/mirror.yaml`](../deploy/mirror.yaml), [OPERATIONS.md](OPERATIONS.md#the-embedding-server).) Server-side:
`OLLAMA_NUM_PARALLEL`, and `OLLAMA_KEEP_ALIVE` for keeping the model loaded between searches (raising it is
reasoning, not a measured fix).

## The monthly semantic catch-up

After each build, `embed --catch-up-only` brings the semantic collection to the new snapshot in place. It plans from the
two article stores, reconciles each changed page against what Qdrant holds, embeds only the new text, writes the rest
(keep, move, delete), verifies, and exits. Qdrant then indexes and vacuums what was rewritten
([ARCHITECTURE.md](ARCHITECTURE.md#the-embedding-run), [D14](DECISIONS.md#d14), [D16](DECISIONS.md#d16)).

The stages and the resource each one needs:

| Phase | Measured | Resource that matters |
|---|---|---|
| Plan | 6 min 15 s (2026-11-29); about 30 min before the scan read on four threads | Disk read pattern: the stores' signature scan |
| Apply | 2026-11-29: about 3.5 h, 420-650 passages/s written. 2026-12-03: 900-980, then 500-700 passages/s with the optimizer building alongside. Resumed on D16's code (2026-12-03 23:11 to 2026-12-04 01:18): 1,470-1,660 passages/s written, about 240 passages/s embedded | The embedding cluster; Qdrant's per-operation cost; one core of Qdrant |
| Verify | About 5 min for 918,564 listed pages (2026-11-29), plus a 60 s settle | Disk reads |
| Qdrant indexing | About 2 h after the first catch-up (2026-11-29); at most 50,000 unindexed points is enough to serve ([D17](DECISIONS.md#d17)) | Cores (the optimizer's 8 threads), NVMe |
| Qdrant vacuum | About 5 h after the second (2026-12-04), 34-77 min per segment, one at a time | Cores, NVMe, free disk |

**Plan.** The scan reads every article's signature, not its text, so it is bound by the page-read pattern. Measured on
the reference box on 2026-11-29 (the stores on the 16K dataset): four reader threads per store reached 451-456 MB/s
against 122-131 MB/s for one thread, the same as eight and slower beyond that, because the readers contend on Python's
GIL ([CHANGELOG.md](../CHANGELOG.md)). One store's signature pass took about 11 minutes on a 16K dataset against about
45 minutes on a 128K one; a join of the two stores on the 128K dataset read 1.67 TB for 53 GB of files
([ROADMAP.md](ROADMAP.md#the-semantic-catch-up)). A box whose stores are not on a small-record dataset will be slower.

**Apply: what paces it.** The run's progress line reports, per minute, the busy seconds of three overlapping stages:
`build` (waiting for the next window to be assembled), `embed wait` and `write`. The largest paces the run.

* **Qdrant's cost is the number of operations, not their size.** About 1 ms per operation: a local benchmark on Qdrant
  1.12.4 with 5 million points measured 256 single-point payload operations at 242 ms, and one operation on the same
  256 points at 4-5 ms ([D16](DECISIONS.md#d16)). Qdrant applies a collection's operations serially, and four concurrent
  writers measured no gain. Seventy-six percent of the points written are "kept" passages that change only a hash, so
  D16 writes them by the keys that differ, one operation per group of points that need the same keys, and the write rate
  rose from 500-980 to 1,470-1,660 passages/s (2.5 times, measured 2026-12-03/04). Here Qdrant's speed on one core
  matters; extra cores do not.
* **Preparing pages is GIL-bound.** `reconcile` costs about 1 ms a page, and four builder threads overlap the waits on
  Qdrant and the stores (local simulation: 1.10 s, 0.64 s, 0.39 s for 1, 2 and 4 builders, D16). The builders are
  threads, so more cores do not help; a faster core does. D16 notes that a process pool is not built and would be
  revisited if a run shows the build stage CPU-bound.
* **After D16 the cluster paces the run.** Busy seconds per minute were build 10-18, write 37-40, embed wait 20-29, with
  about 240 passages/s embedded: the cluster's measured ceiling (the 2026-12-01 load test). To go faster from here, add
  embedding capacity (more nodes or faster GPUs). A different Qdrant version was tried for the write side and did not help:
  a rehearsal of the nine-hop upgrade to 1.20.3 measured no speed-up for this write pattern and warm scrolls up to
  75% slower ([D16](DECISIONS.md#d16)).
* **Windows.** A window now closes at 1,024 vectors (it was 32), which keeps more embedding requests in flight; before
  that the first catch-up kept at most about 16 open while the cluster could take 20 (2026-12-01,
  [CHANGELOG.md](../CHANGELOG.md)).

**After the apply: the optimizer.** Rewritten points sit in new or rewritten segments that Qdrant then indexes (HNSW) and
merges, and vacuums when more than 20% of a segment's points are deleted.

* **Threads.** An optimization job asks for `min(8, cores)` threads and the budget admits one job at a time across the
  node. One HNSW build now has 8 threads where it had 3. Local benchmark (2026-12-04, Qdrant 1.12.4, 800,000 random
  1,024-dimension float16 points in one segment, 24 cores): 375 s on a budget of 3, 210 s on 8; the graph phase fell
  from about 325 s to about 155 s, and a single-threaded copy phase of about 50 s is fixed
  ([D17](DECISIONS.md#d17), [`deploy/qdrant.yaml`](../deploy/qdrant.yaml)). Poor scaling past 8 threads was measured
  (D17), though Qdrant's own guidance is 8 to 16. The optimizer's threads run at `nice 10`, so searches and the
  catch-up's builders win the cores when contended.
* **Why the vacuum was five hours.** In Qdrant 1.12.4 a set-payload that touches an indexed field copies the whole point
  to a new segment and deletes the old one. The catch-up's old full-payload updates included the indexed `page_id`, so
  about 6 million kept points were copied in November and the vacuum then rewrote the segments with more than 20%
  deleted, 34 to 77 minutes each. Serving no longer waits for that ([D17](DECISIONS.md#d17)): semantic search comes back
  when at most 50,000 points are in unindexed segments.
* **What should change next.** D16's updates send only changed keys and are applied in place, so the vacuum work should
  fall from about 19% to about 5% of the collection a month. **That is a prediction from Qdrant's source, not a
  measurement**; the 2027-01-02 run is the first that can show it ([D17](DECISIONS.md#d17)).
* **Disk.** A catch-up checks the free-disk floor plus 25 GB of room before it writes, because a rewritten segment is
  written whole (up to 12.1 GB for a 10 GB-cap segment) before the old one is removed
  ([SIZING.md](SIZING.md#stores-on-local-disk)).
* **Memory.** Qdrant's anonymous memory sits near 16-17 GB for hours after a catch-up, against 7.5 GB at rest. Under a
  24G cap that left about 7 GB of cache and every search, keyword included, timed out at the API's 5 s on 2026-11-29. The
  28G cap outside builds (D17) is the fix, and the reason a box with less RAM struggles here ([Memory budget](#memory-budget)).

**The repair, and the exact counts.** `wiki-mirror embed-now --repair` ([D18](DECISIONS.md#d18)) reads every article of
the applied snapshot's store and every point of the collection once, so it takes hours even when nothing is wrong;
its writes are only the damaged points. **Measured on 2026-12-09, the whole collection took about 2 hours** (22:17 to
00:18, about 1,000 pages/s), deleting 3,771 points and re-embedding 2,345, after which the count equalled the expected
41,848,746 and health returned to `ok`. That fits the estimate made before the run: about an hour for Qdrant's
unfiltered scroll of about 49 million points at 15,000 points a second (the rate the catch-up's verify read a filtered
payload at), and about two hours for chunking and hashing 7.27 million articles in Python at about a millisecond each,
held to one core by the GIL; the two overlap. The dry run's own duration tells the repair's. The maintenance job's exact count of a collection took about 7 s for the semantic one
(measured), and it takes the counts every 12 hours and after a Qdrant restart.

## Search serving

A search is one query encoding (and, for `semantic` and `hybrid`, one embedding of the question), one or two loopback
queries to Qdrant, one store read per hit for the snippet, and the API's own work. No GPU is needed on the mirror.

**Measured.**

| Case | Latency | Date, source |
|---|---|---|
| Keyword search, first touch (segments read from disk) | p50 241 ms, p90 483 ms | 2026-10-18, [API.md](API.md#performance-and-capacity) |
| Keyword search, cached (a repeated query) | p50 27 ms, p90 35 ms | 2026-10-18, API.md |
| Article read | 1-2 ms | 2026-10-18, API.md |
| Keyword search through the API, a new three-word query | p50 62-81 ms alone; 27-31 a second at 16 to 64 in flight, none failed | 2026-12-30, [BENCHMARKS.md](BENCHMARKS.md#keyword-search) |
| Keyword search through the API, a new sentence | p50 89 ms alone; 19 a second at 16 in flight | 2026-12-30, BENCHMARKS.md |
| Semantic through the API, a new question, one keyword index loaded | p50 272 ms alone; 23 a second at 4 in flight | 2026-12-30, [BENCHMARKS.md](BENCHMARKS.md#semantic-and-hybrid-search) |
| Semantic through the API, a new question, two keyword indexes loaded | p50 2.76 s; the same question again 2.35 s | 2026-12-30, BENCHMARKS.md |
| Hybrid through the API, a new question, one keyword index loaded | p50 164 ms alone; 12 a second at 4 in flight | 2026-12-30, BENCHMARKS.md |
| Whole article through the API | p50 6-7 ms; 460-540 a second at 4 in flight | 2026-12-30, [BENCHMARKS.md](BENCHMARKS.md#article-reads) |
| Semantic, direct to Qdrant, cached | about 45 ms median | 2026-10-23, [D8](DECISIONS.md#d8) |
| Semantic, direct, first time a query touches the files, 85 segments | about 0.5-0.9 s; 290 MB read from disk a query | 2026-10-23, D8 |
| Semantic, direct, right after the rebuild (cold) | 6 s median, 37 s worst | 2026-10-23, D8 |
| Semantic through the API, a new question, after a catch-up (10 segments) | 0.43-0.54 s | 2026-11-29, [OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up) |
| Hybrid through the API, a new question | 0.63-0.71 s | 2026-11-29, OPERATIONS.md |
| The same question again | about 0.2 s | 2026-11-29, OPERATIONS.md |
| The first about 100 new questions after a catch-up | 2.4-3.2 s, warming to a 0.42 s median after about 90 | 2026-11-29, OPERATIONS.md |

Embedding the question adds 25-70 ms warm and about 1.5 s when the model has to load first (reference box, API.md). The
effect of the merge from 85 to 10 segments ([D9](DECISIONS.md#d9)) was expected to cut graph walks and rescoring reads
about eight-fold; **the controlled before-and-after measurement is not recorded**, and the figures after 2026-11-29 are
the only post-merge numbers.

**What matters.**

* **RAM, as page cache for Qdrant's hot set.** The semantic index lives on disk, memory-mapped. A search walks the
  binary-quantized copy (5.7 GB) and the HNSW graph (12 GB), the sizes
[OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up) records after the November catch-up, and rescores from the float16
  originals (about 85 GB, never all cached). Under cgroup v2 the page cache of Qdrant's files is charged to its
  cgroup, so `MemoryMax` is also its cache budget. Measured under a 26G runtime cap: the cgroup sat at the cap, with
  7.52 GB anonymous and 19.93 GB of file cache, reclaiming cache 13,693 times without a kill (2026-10-23, D8). A 14G cap
  would leave about 6.5 GB of cache against the 17.7 GB hot set, so a search would read from disk each time
  (arithmetic). The cap is 28G outside builds since 2026-12-04, about 4 GB more cache than before.
* **NVMe random-read latency.** A first-touch semantic query reads small pieces from many places: about 1,370 major
  page faults at 85 segments (2026-10-23, D9), of which rescoring caused about 1,230. This is why the cold cases cost
  hundreds of milliseconds to seconds and the cached case 45 ms. Tail latency of the drive, and what else shares it, decide
  the cold figures. No SATA SSD or HDD measurement exists; the docs call for SSD or NVMe and treat NVMe as the tested path.
* **Filesystem read amplification.** Qdrant reads in 4 KB pages at random. On ZFS a 128K record fetches 32 times what
  was asked. Measured on the same catch-up job, 2026-11-29: Qdrant read 12.4 GB a minute from a 128K dataset and 3.5-4.3
  GB a minute from a 16K one, and its CPU fell from about 350% to about 160%
  ([OPERATIONS.md](OPERATIONS.md#memory-and-disk-guidance)). See [Disk layout](#disk-layout-and-filesystem).
* **CPU.** A cached search is CPU-bound ([API.md](API.md#performance-and-capacity)), so single-core speed sets the
  27 ms of a repeated query. Under load, cores set the rate. **Measured 2026-12-30:** with `max_search_threads: 2`
  keyword search levelled off at 6.7 a second with four of the six cores idle, and past 16 in flight most searches
  failed; with 8 threads it reached 27 to 31 a second and nothing failed up to 64 in flight. A search thread waits for
  the disk about half the time, so the 8 threads used about 4.2 cores ([BENCHMARKS.md](BENCHMARKS.md)). The API runs
  one process with a thread pool of 40 and admits at most 16 index queries at once
  ([API.md](API.md#limits-and-logging)); article reads, which never reach Qdrant, are bound by that one process at
  about 500 a second.
* **How many keyword indexes are loaded.** Each loaded keyword collection holds several GiB of Qdrant's memory that
  cannot be reclaimed (4.7 GB for 31M points, [D11](DECISIONS.md#d11)), which comes out of the cache the semantic
  index needs. **Measured 2026-12-30:** with the
  previous month's collection still loaded, 14.0 GiB fixed and 13.7 GiB of cache, and a semantic search at 2.76 s;
  with it deleted, 8.0 GiB fixed, a cache that grew to 17.6 GiB, and 272 ms. The maintenance job deletes it 48 hours
  after a swap ([D23](DECISIONS.md#d23)).
* **The embedding server, for `semantic` and `hybrid`.** A question waits on the server (3 s to connect, 15 s to read, no
  retries). At most four are embedded at once; three failures in a row pause semantic search for 30 s
  ([ARCHITECTURE.md](ARCHITECTURE.md#components)). A server that is slow or busy with bulk work or other models is
  the usual cause of a slow `semantic` that Qdrant itself answers in 45 ms.
* **Timeouts.** The API allows a Qdrant call 5 s. A search that exceeds it is a `503`, which is what happened to every
  search on 2026-11-29 when the cap left no cache (and, for semantic and hybrid, while 3.3 million points were still
  unindexed). It is a symptom of memory or indexing, not of the API.

**Levers not yet pulled** ([D8](DECISIONS.md#d8), levers 3 to 6), each to be measured before use: lower rescoring or
oversampling (rescoring costs about half of a cold query, 460 ms against 200 ms in the D9 test, and its recall cost on
the golden set is unmeasured); pre-warming the graph and binary files after Qdrant starts (not built); pinning the binary
copy in RAM (+5.3 GB, about 12.8 GB pinned, which misses the project's 10 GB goal); and a newer Qdrant (1.16 or later)
with `hnsw_config.inline_storage`, estimated at about 150 GB more disk and needing a staged upgrade from 1.12.

## Memory budget

The caps are chosen so that they add up on a 32 GB box, not so that each is generous.

| Unit | `MemoryMax` | Use, measured |
|---|---|---|
| Qdrant | 28G; 24G while a build runs | Anonymous memory 7.4-7.5 GB at rest (4.3 keyword, about 2.7 per-point bookkeeping); 13.7 GB with two keyword indexes in a build (2026-11-27); 16-17 GB for hours after a catch-up. The rest of the cap is page cache |
| API | 1.5G | About 0.14-0.2 GB |
| Build | 5G | No peak recorded in the docs |
| Embed run | 2G | A few hundred MB: a few windows of vectors |
| Maintenance job | 256M | About 100 MB, for seconds |
| System | none | About 1.25 GB is reserved in the budget |

Sum of caps while a build runs: 24 + 5 + 1.5 + 0.25 + about 1.25 = 32 GB (arithmetic). Sum during an embed run, whose
share is small in practice: 28 + 2 + 1.5 + 0.25 + about 1.25 = 33 GB, an over-commit accepted in
[D15](DECISIONS.md#d15) and [D17](DECISIONS.md#d17). The build unit lowers Qdrant's cap to 24G for its own run and
puts 28G back on every stop ([OPERATIONS.md](OPERATIONS.md#the-qdrant-memory-cap)). Health turns `degraded` when
Qdrant's anonymous memory passes 90% of its cap ([D8](DECISIONS.md#d8)).

**Other sizes of box.**

| RAM | What the docs support |
|---|---|
| 8 GB | Keyword search alone; the first deployment served it on 8 GB until the first build ([SIZING.md](SIZING.md#minimum-hardware-by-stage)). No semantic index |
| 16 GB | **Not enough with the semantic index.** The 2026-11-02 build was killed for memory at 16 GB with the serving keyword index, the semantic index and the new keyword index loaded ([OPERATIONS.md](OPERATIONS.md#the-monthly-build)). Arithmetic: 16 GB less the other caps (5 + 1.5 + 0.25 + 1.25) leaves about 8 GB for Qdrant, under the 13.7 GB it held in a build |
| 32 GB | The reference box. The caps above |
| 64 GB | Estimate, untested: the extra RAM goes to Qdrant's cache. The 17.7 GB hot set plus 17 GB of post-catch-up anonymous memory is about 35 GB, so a cap near 40G would hold both. **There is no supported setting for this**: `MemoryMax` is in the Qdrant unit, and the build unit hard-codes the 28G and 24G values it puts back on every stop (by systemd's precedence rules a persistent drop-in on the Qdrant unit would lose to that runtime `set-property`; reasoning, not tested), so a larger cap needs a drop-in on both units, and `update.sh` syncs units from the repository. The mirror's tests tie the two files' values together. Treat this as a change to make deliberately, on a branch |

A box with less RAM than 32 GB lowers Qdrant's cap by the difference and pays in cache, so semantic search is slower
(D8).

## Disk layout and filesystem

| Data | Size | Put it on | Why |
|---|---|---|---|
| Article store (SQLite) | 25 GB per snapshot; up to three on disk | Local NVMe, a dataset of its own | Random 4 KB page reads; SQLite's locking misbehaves on NFS |
| Qdrant storage | 37 GB keyword, about 100 GB semantic | Local NVMe, a dataset of its own | Memory-mapped files read as random 4 KB pages; NFS makes every search a network round trip |
| State, parse spool | small | Local | Checkpoints and the spool must survive a restart |
| Snapshot chunks | about 150 GB each, two kept | Bulk storage (a NAS over NFS is fine) | Written once, read once, sequentially |

Plan on 250 GB of local disk and about 300 GB of bulk storage ([SIZING.md](SIZING.md#stores-on-local-disk)). The local
figure includes room for two article stores and two keyword indexes side by side during a build (about 100 GB peak)
and about 25 GB for the optimizer's rewrites.

**Why NVMe, and what was measured about it.** The docs name SSD or NVMe and the reference box is NVMe on ZFS; no SATA
SSD or spinning-disk run was made. The cold semantic search needs random-read latency (above), the build and the
optimizer need sustained writes of whole segments, and the first rebuild on disk (85 segments, 100 GB) was limited by
the disk, with Qdrant using about 38% of one core (D8). First-touch keyword search measured 241 ms at p50 right after
the container's disk moved to NVMe (2026-10-18); no earlier disk was measured for comparison.

**On ZFS, three settings were measured on the reference box (2026-11-28 and 29).**

| Setting | Effect |
|---|---|
| `primarycache=all` on the container's dataset | With it inherited as `none`, reading 20,000 articles' signatures cost 1.8 GB of disk reads for 62 MB of rows (28 times); a scroll of 50,000 points read 2.2 GB (keyword) and 5.7 GB (semantic); the container read 5.5 TB in 48 hours, more than every other guest together. With `all`, the same scrolls read 76 MB and 379 MB (15 to 29 times less) |
| `recordsize=16K` for the article stores | The same 20,000 rows read 234-279 MB in 1.7-1.9 s (4 times the logical size, against 19 times with the cache alone); a full signature pass of a store fell from about 45 to about 11 minutes |
| `recordsize=16K` for Qdrant's storage | Qdrant read 12.4 GB a minute on the 128K dataset and 3.5-4.3 GB a minute on the 16K one; its CPU fell from about 350% to about 160% |

A `recordsize` applies only to files written after it is set, so move a store by copying it there and let each
month's build write the new one directly. The procedure and the ownership of the mapped ids are in
[OPERATIONS.md](OPERATIONS.md#memory-and-disk-guidance).

**The shared-pool lesson.** The mirror shares its NVMe pool with other guests, and a read pattern that is cheap on a
dedicated disk is expensive when it amplifies. A join of the two article stores read 1.67 TB to cover 53 GB of files
on the 128K dataset (2026-11-28) ([ROADMAP.md](ROADMAP.md#the-semantic-catch-up)). The catch-up therefore never
joins stores: it merges the two stores' signatures in one ordered pass, and the diff reads Qdrant only per changed
page ([D14](DECISIONS.md#d14)). Anything new that reads both stores should do the same.

**Host settings.** `vm.max_map_count` may need raising on the Proxmox host before the semantic index is loaded
(`sysctl -w vm.max_map_count=1048576`, [OPERATIONS.md](OPERATIONS.md#memory-and-disk-guidance)). Qdrant needs a high
open-file limit, which its unit sets.

## Hardware selection summary

Which component buys what. "Minimum" is the least the docs say works for the stated job; "reference" is the box the
figures above come from; "comfortable" is an **estimate** of where the next step in headroom is, and has not been
tested.

| Component | Speeds up | Minimum | Reference | Comfortable (estimate) |
|---|---|---|---|---|
| CPU cores | Parse and index (with `parse_workers`), Qdrant's HNSW builds and vacuum (8 threads), the catch-up's helpers | 6, for keyword search and a first build; the parse stage runs 5 workers | 6 cores since 2026-12-17 (no limit for the three weeks before), with 5 parse workers and an 8-thread optimizer budget | About 16: 8 for the optimizer, the rest for raised parse workers and for search while the optimizer runs. Scaling past 8 optimizer threads was measured as poor (D17) |
| Single-core speed | Cached search (27 ms), Qdrant's one-thread phases and serial payload writes, the catch-up's page preparation, each parse worker's chunk | Any current x86_64 | One 24-vCPU server host; no comparison with other CPUs was made | Favour clock speed over core count past the point where `parse_workers` and 8 optimizer threads fit |
| GPU (the embedding server) | The first run and each month's catch-up; the question embedding of semantic and hybrid search | None for keyword search. For semantic there is no tested minimum; arithmetic: 100 passages/s gives a 4.8-day first run and a 4.6-hour monthly catch-up, and below 50 passages/s the monthly job passes 9 hours | Four to five nodes, 210-240 passages/s combined | About what the reference has or better: 2 days for a first run, 2 hours a month. Faster than about 240 passages/s the catch-up's write side (Qdrant operations, one core) paces it again |
| RAM | Search speed (page cache), a build's and a catch-up's survival | 8 GB (keyword only) | 32 GB, Qdrant at 28G or 24G in a build | 64 GB with larger Qdrant caps, a deliberate change (see [Memory budget](#memory-budget)) |
| Local disk | Cold search, the build, the optimizer, the plan | About 250 GB SSD or NVMe, local | NVMe ZFS mirror, 16K datasets for the stores and Qdrant | NVMe with its own pool, or datasets with `recordsize=16K` and `primarycache=all` on ZFS |
| Bulk storage | Download and parse reads | About 300 GB, NFS is fine | NFS from a NAS; about 63 MB/s write during a download | Anything that holds 63 MB/s writes for 40 minutes |
| WAN | The download only | About 100 Mbit/s (3.4 hours, arithmetic) | About 0.5 Gbit/s observed | Not a bottleneck beyond the reference |
| LAN to the embedding server | Embedding throughput if the link is slow; question latency | Not recorded | Not recorded as a limit | The embedding replies are 1,024 floats per text; the docs record no bandwidth need |

The gaps in that table (no SATA, no LAN-bandwidth, no GPU-model figures) are listed under
[Not measured yet](#not-measured-yet).

## What to tune first

Check `wiki-mirror status` first in every case; it names the stage and the reason
([OPERATIONS.md](OPERATIONS.md#what-healthy-looks-like)).

**The build is slow.**

1. Find the stage: `wiki-mirror logs build` shows download, parse or index progress. Compare with the table at the top.
2. Download: the WAN link and the NAS write speed; `download_concurrency` last.
3. Parse: raise `parse_workers` from 5 if the box has idle cores. The reference box, held to 6, has none
   ([Parse](#parse)). Watch the build unit's memory against its 5G cap.
4. Index: the same `parse_workers` sets the encoders. If the encoder processes are not at full CPU, look at Qdrant (its
   merges are one at a time and single-threaded in part) and at the disk; if Qdrant is the limit, more cores will not help.
5. Anything: is the box busy? The build runs at `Nice=10` and idle I/O priority, so searches and a catch-up slow it down.
6. Disk: is `primarycache=all` set, and are the article stores and Qdrant on `recordsize=16K` datasets
   ([Disk layout](#disk-layout-and-filesystem))?

**The catch-up is slow.**

1. Read the progress line's busy seconds (`wiki-mirror logs embed`). The largest of `build`, `embed wait` and `write`
   is the limit ([The monthly semantic catch-up](#the-monthly-semantic-catch-up)).
2. `embed wait` largest: the embedding cluster is the limit. Check that `embedding_concurrency` is above the cluster's
   slots, then add GPU capacity. The reference cluster's ceiling is about 240 passages/s.
3. `write` largest: it is Qdrant's operation count. Check the apply is on D16's code and that the optimizer is not
   building alongside (its first hours cut the write rate from 900-980 to 500-700 passages/s on 2026-12-03).
4. `build` largest, or a slow plan: the stores are being read with a bad pattern. Put the stores on a 16K dataset.
5. Slow after the apply: that is Qdrant indexing and vacuuming, which serving no longer waits for
   ([D17](DECISIONS.md#d17)).

**Semantic search is slow.**

1. Is it served at all? `wiki-mirror status` shows the search modes; `503 semantic_unavailable` has a reason
   ([OPERATIONS.md](OPERATIONS.md#when-a-search-says-semantic_unavailable)).
2. Time one question directly against the embedding server and one against Qdrant. The embedding is 25-70 ms warm and
   about 1.5 s on a model load; Qdrant is 45 ms cached.
3. If it is the embedding, check the model stays loaded on the node (`OLLAMA_KEEP_ALIVE`) and that bulk work is not
   queued ahead of questions.
4. If it is Qdrant and the cache is cold (after a restart or a catch-up), the first about 100 new questions are 2-3 s
   and settle to about 0.4-0.5 s. A few dozen searches warm it. Lasting slowness means the cache is too small: compare
   `memory.events` `max` in Qdrant's cgroup, which counts cache reclaims at the cap (13,693 on 2026-10-23), and its
   `anon` memory, against `MemoryMax`.
5. Disk read amplification: Qdrant reading far more than the working set (GB a minute on a quiet box) points at the
   `recordsize`/`primarycache` settings.

**Searches time out after a catch-up (`503 index_unavailable`, keyword included).**

1. Qdrant's anonymous memory is near the cap and no cache is left. Check
   `grep '^anon ' /sys/fs/cgroup/system.slice/wiki-mirror-qdrant.service/memory.stat` against
   `systemctl show -p MemoryMax wiki-mirror-qdrant.service` ([OPERATIONS.md](OPERATIONS.md#the-qdrant-memory-cap)).
2. It should read 28G (`30064771072`) between builds. A 24G reading with no build running is a leftover runtime
   override; set 28G once.
3. On a box with less RAM, the same squeeze is expected for the hours the optimizer holds 16-17 GB. Lending the container
   more RAM for that time (`pct set <ctid> -memory <MB>`, live for an LXC) is the measured remedy
   ([DESIGN.md §12.5](DESIGN.md#125-first-semantic-build-w2), step 3).
4. For `semantic` and `hybrid` only: more than 50,000 points are still in unindexed segments; it pairs by itself after
   about one to two hours.

**Qdrant or a unit is killed for memory.**

1. `wiki-mirror status` (Maintenance) and `systemctl show wiki-mirror-qdrant -p NRestarts`. Only anonymous memory
   triggers a kill, never page cache.
2. Keyword collection settings: `max_optimization_threads: 1` and `max_segment_size: 400000`
   ([OPERATIONS.md](OPERATIONS.md#what-a-build-refuses-and-what-it-leaves-behind)). Concurrent merges were the
   2026-10-17 cause.
3. The semantic collection's graph or binary copy in RAM again: the maintenance job reports and corrects a difference
   from the code's layout.
4. The container itself: the sum of the unit caps against the container's RAM ([Memory budget](#memory-budget)). A
   `parse_workers` raised past what 5G holds is the likely cause of a build-unit kill.
5. Do not add `MemoryHigh` to Qdrant; it throttled the optimizer into timeouts on 2026-10-17.

## Not measured yet

Open items, so that nobody has to wonder whether a figure exists:

* `parse_workers` above 5, and the build unit's memory peak. The first run to try it is a branch build, not `main`.
* Which of the encoders and Qdrant limits the index stage, and how long a build takes under the 6-core limit: the
  2026-12-02 build ran before it, and the 2027-01-02 build is the first under it.
* The controlled before-and-after of the 85-to-10-segment merge ([D9](DECISIONS.md#d9)).
* Whether the vacuum falls from about 19% to about 5% of the collection a month after [D16](DECISIONS.md#d16); the
  2027-01-02 run is the first that can say.
* The duration of a Qdrant restart on 1.12.6 under write load (about 70 s at rest, 2026-12-04). The whole-collection
  `embed-now --repair` is measured: about 2 hours at about 1,000 pages/s on 2026-12-09 (3,771 points deleted, 2,345
  re-embedded, the count then equal to the expected 41,848,746).
* Search under load with more than 8 search threads, from a client off the box, through the MCP door, and during a
  build. What was measured on 2026-12-30 is in [BENCHMARKS.md](BENCHMARKS.md).
* Whether Qdrant gives a deleted collection's memory back without a restart: on 2026-12-30 it was restarted right
  after the deletion. The first deletion by the maintenance job, 48 hours after the 2027-01-02 swap, will say.
* Any SATA SSD, spinning-disk or non-ZFS run; any embedding GPU model by name.
* Embedding speed against VRAM and against the LAN link to the embedding server.
* The effect of lower rescoring on recall, and of pre-warming.

## See also

[BENCHMARKS.md](BENCHMARKS.md) for the load test of 2026-12-30 and the comparison with Wikipedia's API limits;
[SIZING.md](SIZING.md) for data and compute arithmetic; [OPERATIONS.md](OPERATIONS.md) for the procedures named above;
[DESIGN.md §12](DESIGN.md#12-building-both-indexes-and-keeping-them-current) for the build and embedding measurements
in full; [DECISIONS.md](DECISIONS.md) D8, D9, D11 and D14 to D17 for the settings.
