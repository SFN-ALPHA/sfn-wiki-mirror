# Decision log

**What this file is:** the dated decisions that shaped the project, with their reasoning, for whoever maintains
it later.

Decisions are numbered D1, D2, ... in the order they were made. A new decision gets the next number and a row in
the table, in the same commit as the change it justifies. A decision that changes the stored data's format, the
chunker, the embedding model, the network posture or the update path belongs here. Quote the measurement, not
only the conclusion, and say what was accepted as a cost.

| ID | Date | Decision |
|---|---|---|
| [D1](#d1) | 2026-10-16 | A local Wikipedia mirror from Enterprise HTML snapshots on a dedicated container; keyword and semantic search; binary quantization |
| [D2](#d2) | 2026-10-16 | The first service build: Enterprise download, parser, article store, keyword index, HTTP API and an MCP server with a key per client |
| [D3](#d3) | 2026-10-17 | Two collections updated in place each month; a per-article `text_hash`; a format change before the first build |
| [D4](#d4) | 2026-10-17 | The container updates itself nightly at 02:20 local time (opt-in for other installations, 2026-10-19) |
| [D5](#d5) | 2026-10-19 | The semantic build embeds the live passage cut with bge-m3; packing rejected on measurement |
| [D6](#d6) | 2026-10-19 | A site's network lives in `/etc/wiki-mirror/site.env`; the firewall in the repository is a template |
| [D7](#d7) | 2026-10-19 | The embedding run is its own stage, unit and key file |
| [D8](#d8) | 2026-10-23 | The semantic index lives on disk, and a maintenance job keeps it healthy |
| [D9](#d9) | 2026-10-23 | Fewer, larger semantic segments: the cap goes from 1 GB to 10 GB, and the maintenance job applies it |
| [D10](#d10) | 2026-10-23 | Search modes: lexical, semantic and hybrid, one result shape; the API embeds the question, with its own key |
| [D11](#d11) | 2026-11-27 | A build deletes the keyword collections that are not serving before it creates its own; the rollback copy lives only between builds |
| [D12](#d12) | 2026-11-28 | Alerts are pulled: a monitor polls health, and `status` is the one signal; a bad code update, a long deferral and a stalled build now count |
| [D13](#d13) | 2026-11-28 | The semantic index's store is kept: a build's prune also keeps the article store the semantic index is paired with |
| [D14](#d14) | 2026-11-29 | The semantic index catches up in place, reusing vectors: a monthly run embeds only the text that is new |
| [D15](#d15) | 2026-12-03 | The semantic catch-up runs by itself after each successful build: Qdrant's memory cap is borrowed for the run, and semantic search waits for `green` (the borrow and the wait superseded by D17) |
| [D16](#d16) | 2026-12-03 | The catch-up writes kept payloads by page, keeps legacy points legacy, and prepares pages in parallel |
| [D17](#d17) | 2026-12-04 | Semantic search is ready when nothing significant is left to index; Qdrant keeps 28G outside builds; the optimizer gets 8 threads |
| [D18](#d18) | 2026-12-04 | Qdrant 1.12.6, because 1.12.4 loses deletes made during an optimization; a repair sweep and a count check guard the data |
| [D19](#d19) | 2026-12-29 | The reader signs a browser in with a cookie that holds a client key, accepted on `/reader` paths only; the primary key cannot sign in, and cross-site form posts are refused |
| [D20](#d20) | 2026-12-29 | The reader searches automatically by default: hybrid when it can be served, else keyword results with a line saying so; a mode asked for by name, and the API and MCP, still never fall back |
| [D21](#d21) | 2026-12-29 | The reader shows the real article: each article's HTML, cleaned through an allow-list, is stored in a pages file per snapshot by a pass with no network, which follows the monthly catch-up once the operator has run the first one |
| [D22](#d22) | 2026-12-29 | Images: the browser loads them from Wikimedia through a redirect, and a fetcher with its own user and one permitted destination keeps local copies of the ones that were viewed; the API still opens nothing and writes nothing |
| [D23](#d23) | 2026-12-30 | The maintenance job deletes the keyword rollback copy 48 hours after a swap, so it no longer takes the semantic index's cache until the next build (amends D11) |

<a id="d1"></a>
## D1 - 2026-10-16 - A local Wikipedia mirror

**Decision.** Build a local mirror of English Wikipedia ([DESIGN.md](DESIGN.md)): Enterprise HTML snapshots on a
dedicated container, search over all articles by keyword and by meaning, and no copying of articles into any other
store. Decided by the maintainer.

**Reasoning.** The aim is a local copy refreshed regularly, so that clients can process it as fast as they like
while Wikipedia itself is contacted only for the bulk refresh, with a semantic vector index as well, efficient on
disk (20 TB free on the NAS). **Checked that day:** the public HTML dump mirror stopped on 2025-03-24, so rendered
HTML now comes from the free Enterprise Snapshot API. The wikitext dump is about 26 GB compressed, twice a month;
Kiwix nopic is 49 GB, about quarterly. **Measured:** bge-m3 through the embedding server at background priority
ran 14.5 passages/s with 1 request in flight, 49.5 with 8 and 65.7 with 32; the server answered "busy" past that.
That put the first build of an estimated 13M passages at about 2.5 days with the nodes that were awake, and less
with every node up. **Decided:** Enterprise HTML; less RAM than the proposed 24-32 GB, so binary quantization with
full-precision rescoring from local disk, measured against int8 and a golden set first; a bulk window the operator
picks. Phases W0-W3 in [DESIGN.md section 7](DESIGN.md#7-phases).

*Later note.* The plan said Enterprise snapshots "twice a month". D2 measured that the free tier is monthly, and
the cadence has been monthly since.

<a id="d2"></a>
## D2 - 2026-10-16 - The first service build

**Decision.** Build the service ([DESIGN.md section 11](DESIGN.md#11-w0-what-the-box-and-the-account-turned-out-to-be-2026-10-16)):
Enterprise chunk downloads, a Parsoid-HTML parser, a SQLite and zstd article store, a keyword Qdrant index, REST
routes and an MCP server for other agents. Decided by the maintainer, who also asked for MCP access to make the
mirror easy to use from several agents, choosing **the whole LAN with a key per agent**.

**Reasoning.** **Measured (W0):** login works; the 2026-10-01 snapshot is 7,338,688 records, 151 GB in 435 chunks;
the **free tier is monthly**, not twice monthly as some documentation says; downloads redirect (307) to presigned
S3 URLs, and S3 answers 400 when the bearer token is forwarded, so egress is per Unix user (only `wikimirror-sync`
reaches HTTPS) rather than per address. A real 40-record sample shaped the parser and its fixtures. The container
came with public resolvers, which the LAN-only DNS rule would break, so the installer refuses them.

**Built:** `wiki_mirror` (config; records; `enterprise` with token refresh, resumable chunk downloads and
a monthly download budget; `parse`; `store` with highest-revision-wins and a finalized immutable read-only open;
`build` with per-chunk checkpoints and a bounded zstd spool between parse workers and the single writer; `index`
with resume and an atomic alias swap; `search`; `serving`, which follows the alias so a rebuild needs no restart;
hashed per-agent `keys` re-read live; `mcp_server` on the MCP SDK in stateless Streamable HTTP; and the API), and
`deploy/` (CPython 3.13 and Qdrant 1.12.4 checksum-pinned, Python dependencies pinned to the tested
versions, units, a monthly timer on the 2nd at 05:00 UTC with hourly retries, nftables, `wiki-mirror`).

**The fresh-eyes review caught** that apt fetches as `_apt` (the root-only web rule would have stopped every
update), that `python -m` imported from a directory the build user can write (now `-I`), that an early build
failure never reached health (now recorded, and a snapshot older than 40 days reads `degraded`), and that old
article stores were never deleted; plus a build lock, corrupt-chunk re-download, DHCP renewals, fast `reject` for
refused egress, and a chunker fingerprint so a changed chunker shows instead of misaligning snippets.

At the time of writing the service had not yet run on the box; the semantic vectors were still to come.

<a id="d3"></a>
## D3 - 2026-10-17 - Two collections, updated in place

**Decision.** Two Qdrant collections (`wikipedia_lexical`, `wikipedia_semantic`) sharing point ids, **updated in
place each month** instead of rebuilt beside the old ones; carry-forward parsing of unchanged revisions; a
per-article `text_hash` in the store and payload; and a format change (store schema 2, collections not named after
a snapshot, a segment cap) before the first build ([DESIGN.md section 12](DESIGN.md#12-building-both-indexes-and-keeping-them-current)).
Decided by the maintainer.

**Reasoning.** **Why in place:** the container's disk (139 GB free at the time) holds one copy of the store and
both indexes (about 100 GB at peak) but not two, so a build-beside sync cannot survive the semantic index; and a
month changes a minority of articles, so rebuilding tens of millions of passages and an HNSW graph monthly would
waste days. **Why two collections, not one holding both vectors:** the semantic index can be added without
rebuilding the keyword one beside itself, and an embedding-model change re-embeds only the semantic one; the cost
is two loopback queries per search. **Why `text_hash`:** during a half-applied update, a hit is resolved against
the store whose text it was cut from, so snippets and `?oldid=` citations stay honest, and fusion never merges two
months' versions of one passage. **Accepted:** an in-place update has no instant rollback; the protection is
validation before any write and an audit after, and the way back is applying the previous snapshot (kept on the
NAS). The first build waited for the format change, and the install itself went ahead the same day with a clean
dry run.

<a id="d4"></a>
## D4 - 2026-10-17 - Nightly self-update

**Decision.** The container updates itself nightly: `wiki-mirror-update.timer` at 02:20 local time (the
container's own time zone; first written with an explicit zone, changed on 2026-10-19 so the unit carries nobody's
location) runs `update.sh --unattended`, which pulls `main`. Decided by the maintainer, reversing the first
plan that code reaches the box only when the operator decides.

**Reasoning.** An unattended box that follows `main` stays current without a person remembering. **Guards,
because nobody is watching:** a running build (unit active or `state/build.lock` held) defers the update rather
than failing it, since the semantic build can run for days; a change to the on-disk format
(`deploy/FORMAT`: store schema, chunker fingerprint, `INDEX_FORMAT`, kept equal to the code by a test)
is **held** when built data exists, because restarting on it would leave the mirror unreadable until a rebuild;
any non-zero stop after the merge rolls back to the previous commit. Every run writes `state/update.json`, which
`/v1/wiki/health` and `wiki-mirror status` show. **Accepted:** nothing pushes an alert on `held` or `deferred` (there is
no alert unit on this box); the update that installs this feature runs the old script, so only later updates are
guarded; and anything merged to `main` reaches the box within a day. *(Amended 2026-11-28 by [D12](#d12): still
nothing pushes, but a `held`, `failed` or `rolled_back` update and a deferral past 4 days now turn health `degraded`,
so a monitor that polls it sees them.)*

**Amended 2026-10-19, before the public release.** For an installation other than the maintainer's, the timer is
opt-in: the installer enables it only with `--auto-update` (or the operator runs `systemctl enable --now
wiki-mirror-update.timer`), and re-running the installer never turns an enabled timer off. Reason: an enabled timer
means the box runs, as root, whatever lands on the upstream `main` (or the fork's), which is a trust decision for
each operator and not a default. The maintainer's own box keeps it on.

<a id="d5"></a>
## D5 - 2026-10-19 - The semantic build embeds the live passage cut

**Decision.** The semantic build embeds the index's live passage cut (sections never merge, 41.5M passages) with
bge-m3; packing is rejected on measurement; binary vectors with rescoring, as in D1. Decided by the maintainer.

**Reasoning.** **Measured** ([EVALUATION.md](EVALUATION.md)) with `tools/wiki_golden.py` (300 questions) and
`tools/wiki_passage_eval.py` on a 15,000-article sample. Packing to 1,024/1,536/2,048 characters found the right
article as often but lost the answer from a 320-character query-focused snippet by 7-12 points on random articles
(paired +9/-30 to +12/-49), so every packing failed the rule set before the run. A reviewer caught that the first
version's whole-passage metric favoured packing by length alone (chance 27% against 9%); the rule was fixed before
any number was read. **bge-m3 kept:** newer open models (Qwen3-Embedding 0.6B, EmbeddingGemma) were offered, and
the maintainer chose to stay with bge-m3 as long as it does well enough, since the priority is the work the mirror serves,
not a perfect Wikipedia lookup. **Also measured:** the canary showed identical vectors across all four embedding
nodes despite different Ollama versions; about 0.17M chars/s, so the build takes about two days; the focused
snippet beats today's snippet by 8-12 points on the live cut. **Accepted:** 85 GB of float16 originals on disk
(fits on the NVMe) and about 10-11 GB of binary vectors plus graph in RAM, so Qdrant's memory cap rises for the
semantic build (the box has 32 GB); binary-versus-int8 is not measured separately at full scale, and the
full-scale golden check (hybrid at least 90% top 5) is the guard.

<a id="d6"></a>
## D6 - 2026-10-19 - A site's network lives in `site.env`

**Decision.** The values that differ between networks - the LAN (`LAN_CIDR`, required) and, optionally, the
embedding server's address (`EMBEDDING_HOST`) and its port (`EMBEDDING_PORT`), both or neither - are read by `deploy/install.sh` from
`/etc/wiki-mirror/site.env` and rendered into `deploy/nftables/wiki-mirror.nft`, which is a template. Nothing of
any site's network is in the repository. Decided by the maintainer when the repository was prepared for
publication.

**Reasoning.** The firewall is the control that keeps the API off the internet and the build user off the LAN (except the
embedding server, when one is set), and
its three site values used to be literals in the ruleset, the installer's resolver check and the docs. A public
repository cannot carry one site's addresses, and a deployer should not have to edit a root-loaded file by hand.
**The values reach a ruleset that loads as root**, so the file is data, never sourced: each line must be one of
three keys and a value without whitespace, and each value must be a valid literal (an IPv4 network with no host
bits, a port of 1-65535, an IPv4 address) or the installer stops and lists every problem. The LAN is further
limited, because SSH and the API are admitted from everything in it: a prefix shorter than `/8` is refused (a `/0`
or a `128.0.0.0/1` would open them to the internet, or half of it), and so is any network outside RFC 1918
(10/8, 172.16/12, 192.168/16) and the shared address space 100.64/10, so a public block cannot pass as "the LAN".
Two connection-safety checks keep the firewall from locking the operator out: the installer stops when the SSH
client running it (`SSH_CONNECTION`, IPv4 only) is outside `LAN_CIDR`, and when the box has no global IPv4 address
inside it. The file itself decides what a root-applied firewall admits, so a file that is not owned by root, is
writable by group or others, or is a symbolic link is refused, and the copy of the example the installer makes is
root:root 0644. A first install copies `deploy/site.env.example` and stops, and a file still equal to the example
is refused, so a firewall is never built from example values. The rendered ruleset is checked whole with `nft -c` before it is
applied, and the install is transactional: the file it replaces is kept as `wiki-mirror.nft.previous` until that
check passes, and if the check fails the previous file is put back (or the new one removed, with the include line
and the configuration this run added), so the next boot never loads a ruleset that failed; the resolver preflight
now checks the resolver against `LAN_CIDR` rather than a fixed network. `update.sh` renders the same way (`install.sh --show-firewall`) to report a firewall change, and carries
on if it cannot. **Accepted:** an operator who leaves the example's values but edits a comment passes the
"unedited" check (it compares bytes, not meaning); the installer cannot know whether `LAN_CIDR` contains a
workstation other than the one running it, nor check an IPv6 client or a console session; a LAN outside the four
private blocks (a routed public allocation used internally, say) is refused with no override, because a mistake
there is silent and costly; and the box's existing ruleset is replaced only when the installer is run,
never by an update.

<a id="d7"></a>
## D7 - 2026-10-19 - The embedding run: its own stage, unit and key file

**Decision.** The first semantic build is a separate `embed` stage (`src/wiki_mirror/embed.py`), started by hand
with `wiki-mirror embed-now` through its own unit, `wiki-mirror-embed.service`, with no timer. The embedding
server is set in `mirror.yaml` (`embedding_url`, `embedding_model`, `embedding_concurrency`, `embedding_batch`,
`embedding_headers`); its key, if it needs one, is `EMBEDDING_API_KEY` in `/etc/wiki-mirror/embedding.env` (0600,
`wikimirror-sync`), loaded only by that unit and never a setting. Qdrant's memory cap rises to 20G. Decided by the
maintainer, who wanted the run started the same day.

**Reasoning.** The embed reads the store the live lexical collection serves, so it never touches the download or
parse and does not need the NAS. Each passage is embedded as its title, heading and text, the form the evaluation
measured (D5), and that form, the model and the chunker are recorded in the state, so a resume refuses to mix
vectors made differently. The run holds the build lock, commits windows of 64 articles in order and checkpoints
after each, so a failure repeats only the windows still in flight and the unit's retry resumes it. A server that
answers fewer vectors than texts stops the run rather than putting a vector on the wrong point. A failing run
leaves the build state alone, because the index being served is fine. **Deferred:** the health route's progress
(the journal has a line a minute), hybrid search and fusion weights, and the catch-up after a monthly rebuild,
which embeds only articles whose `text_hash` changed; until that lands, `embed` after a rebuild starts a new full
collection. **Accepted:** the HNSW graphs go in RAM, so the box needs 32 GB; the 1 GB segment cap is not measured
at this scale yet. **Superseded in part by [D8](#d8):** the graphs and the binary copy went in RAM for one day, and
the 20G cap did not hold them; both now live on disk and the cap is 24G.

<a id="d8"></a>
## D8 - 2026-10-23 - The semantic index lives on disk, and a maintenance job keeps it healthy

**Decision.** All three files of the semantic index live on disk: the float16 vectors (as before), the HNSW graph
(`hnsw_config.on_disk: true`) and the binary-quantized copy (`quantization_config.binary.always_ram: false`). The
optimizer threads for the semantic collection go from 1 to 2. The goal is a mirror whose pinned RAM stays under
10 GB. A new job, `wiki-mirror-maintain.timer`, runs `python -m wiki_mirror maintain` every 15 minutes: it resumes a
collection Qdrant left paused, keeps the semantic collection's live settings equal to the constants in `embed.py`,
and writes a record that `/v1/wiki/health` and `wiki-mirror status` show. Decided by the maintainer.

**Context.** The first full embedding run finished on 2026-10-22 at 21:34 CDT: 41,590,915 passages from 7,245,149
articles (exactly the keyword index's count), at 220 passages per second overall, with no over-stride or
empty-passage warning. As the code then said ([D7](#d7)), the run switched HNSW on with the graph in RAM
(`on_disk=False`) and the binary copy pinned (`always_ram=True`), and Qdrant built the graphs in the background, one
segment at a time. At 02:12:18 on 2026-10-23 Qdrant was killed for exceeding its 20G cap (`MemoryMax=20G`), 4 h
38 min into the build, with 25,855,559 of 41,590,915 passages indexed (62%, about 93,000 per minute). systemd
restarted it 6 s later (`Restart=on-failure`), so keyword search was down for those seconds only. After the restart
the semantic collection sat at status `grey`: optimizations pending and not started. Qdrant 1.12 does not restart
pending optimizations after it restarts until an update operation arrives, and nothing noticed; `wiki-mirror status`
did not show the semantic collection at all.

Qdrant's memory at rest after the restart was 19.2 GB of anonymous (pinned) memory, with a peak of 20.1 GB while
loading. Measured, the breakdown was:

| Part | Size |
|---|---|
| HNSW graph links, with 62% built | 6.87 GB (about 250 B per passage, so about 10.4 GB when complete) |
| Binary copy, pinned | 5.32 GB (128 B per passage) |
| Keyword index at rest (measured 2026-10-18) | 4.3 GB |
| Other per-point bookkeeping (ID maps, payload stores) | about 2.7 GB (the remainder; not measured directly) |

With the graph completed in RAM the collection would have rested at about 22.7 GB, so 20G could never have held it.

**Reasoning.** What "on disk" means here: Qdrant memory-maps the files, and the kernel's page cache keeps the
recently used parts in spare RAM and reclaims them under pressure. A Qdrant that is heavy on page cache is not
killed for it, because only anonymous memory can be. The container's memory graph shows the cache as used; it is
lent, not owned, with one exception found afterwards: under cgroup v2 the cache of Qdrant's memory-mapped files is
charged to Qdrant's cgroup, so `MemoryMax` is also its cache budget (below). With the graph and the binary copy on
disk, the pinned memory at rest was expected to be about 7.0 GB for Qdrant. **Measured after the rebuild finished
(2026-10-23, 13:10-13:20): 7.4-7.5 GB** (`RssAnon` 7.39 GB; 7.52 GB of anonymous memory in the cgroup), and 0.14 GB
for the API. The whole container used 7.9 GB of its 34.4 GB (a 32 GiB container, in decimal GB), with 18.7 GB of page
cache and 26.4 GB available. The goal of under 10 GB pinned is met.

The rebuild is not free to start: in every Qdrant version up to 1.20 (`HnswConfig::mismatch_requires_rebuild` and
the config-mismatch optimizer), changing where the graph or the quantized copy lives makes Qdrant rebuild every
segment's graph in the background, although the files are identical (its own source comment says so). It
costs background work, not embeddings: the keyword index keeps serving and nothing is embedded again. Changing
`max_optimization_threads` does not rebuild. The change was applied on the box by hand at 07:22 on 2026-10-23 (a
`PATCH` of the collection, with Qdrant's cap raised to 26G for the rebuild, temporarily, by `systemctl set-property
--runtime`). Measured on the rebuild: 16 segments in the first hour at one thread, and memory fell from 19.4 GB to
14.6 GB in the first 80 minutes. The threads were set to 2 by hand at about 08:45. The rebuild finished green at
13:04, about 5 h 40 min after it started: 41,590,915 points indexed in 85 segments, with no Qdrant restart. It was
limited by disk, not CPU: Qdrant used about 38% of one core.

The maintenance job exists because the incident had two halves, and only one was memory. The other was that nothing
resumed the paused collection and nothing showed it. The job resumes any `grey` collection with an empty optimizers
update, reconciles the semantic collection's settings to the code, and leaves a record that health turns into
`degraded` when the job stops, when Qdrant was restarted after a failure within 24 hours, or when its anonymous
memory is above 90% of its cap. Reconciling to the code, not to a hand `PATCH`, makes the layout a reviewed change.
A settings change that Qdrant would turn into a rebuild waits until the collection's embedding run is complete, the
collection is not `red`, the build lock is free, the disk has its free floor, Qdrant holds no more than 90% of its
memory cap and its restart count is readable and at most 1 ([OPERATIONS.md](OPERATIONS.md#the-maintenance-job)). A change that does not rebuild (the thread count)
waits until the collection is `green` instead: any collection update makes Qdrant stop the optimizations in flight,
which throws away the segment being rebuilt.

The resume is guarded, because Qdrant's `grey` after a restart is deliberate: it keeps an optimization that just ran
Qdrant out of memory from starting again by itself. A job that resumed every `grey` collection on every run would turn
one such optimization into a kill every 15 minutes, and each kill takes keyword search down. The guard is stateless
on purpose: it reads systemd's `NRestarts`, the count of Qdrant's automatic restarts after a failure since it was
last started by hand. A record the job keeps of its own work can be lost, damaged, or left stale by a run killed after
it sent its updates; the count cannot. A `grey` collection is resumed by itself only while the count is at most 1.
At 2 or more, or when the count cannot be read, it is held: neither resumed nor given a settings update. It is held
too when memory is above 90% of the cap or the disk is under its floor, and those two lift by themselves. The bound is
at most two crashes after a start by hand: a first crash the job did not cause is resumed once, and a resume that
kills Qdrant is held at the second crash. After a clean start the job gets one more retry.

The cost is accepted: a second crash holds the collection even when the job did not cause it, and a box whose unit
already shows `NRestarts` of 2 or more holds its `grey` collections until someone resumes them by hand or starts Qdrant
by hand. A start by hand, `systemctl reset-failed` and a reboot reset the count and give the job its allowance again,
on purpose: the operator has looked. The 90% is a judgment, the line health already uses, not a measurement
([OPERATIONS.md](OPERATIONS.md#the-crash-loop-guard)).

**Alternatives considered.**

* **Keep everything in RAM.** About 22.7 GB at rest; it crashed at 20G, and the cap would have had to rise past what
  a 32 GB box leaves for the API, a build and the page cache.
* **Graph on disk, binary copy pinned.** About 12.3 GB pinned. It is Qdrant's usual low-memory setup, and it misses
  the 10 GB goal. It remains the last resort if the latency below proves too slow (lever 6).
* **Upgrade Qdrant first, for inline storage.** Not needed to reach the goal. Still worth doing later, for two years
  of fixes, leaner ID maps and the inline option below.

**Consequences.**

* **Semantic search latency, measured 2026-10-23.** On the box, over loopback, with `limit` 10, `with_payload:
  ["page_id"]` and real stored passages as query vectors. Qdrant's data is on ZFS on the NVMe pool, not on NFS.

  | Case | Median | Worst |
  |---|---|---|
  | Right after the rebuild, 20 stored passages, first query each | 6.0 s | 37 s |
  | Same 20, repeated (cached) | 45 ms | 158 ms |
  | 5 random vectors, first time | 867 ms | 1.1 s |
  | Same 5, repeated | 42 ms | 45 ms |
  | Minutes later, 5 new stored passages, first time | 553 ms | 628 ms |
  | 5 more, first time, rescoring with the full vectors off | 231 ms | 258 ms |

  For the last 10 first-time queries Qdrant read 2,870 MB from disk, about **290 MB per query**: a search walks the
  graph of every one of the 85 segments and reads small pieces of the graph, the binary copy and, when rescoring, the
  float16 vectors. ZFS reads a whole record per access (128K by default; the dataset's `recordsize` was not checked),
  so most of those bytes are amplification. For comparison, keyword search on the box takes 241 ms cold and 27 ms
  cached. So cached semantic search is fast, a first-time search takes about half a second, and the first searches
  after a restart or with a cold cache can take seconds to tens of seconds. Nothing searches the semantic collection
  yet, so nothing is slower today; this decides what to do before hybrid search ships.
* **The levers if that is too slow for hybrid search**, in the order they are worth trying; each is still to be
  measured and none is done: (1) fewer, larger segments (about 85 down to 10-20), at the next rebuild: each search
  walks every segment's graph, so the work per query falls about in proportion, with no extra RAM (decided and
  measured in [D9](#d9)); (2) a smaller ZFS
  `recordsize` for Qdrant's dataset (for example 16K), host-side, applying to files written after the change and so
  to the next rebuild; (3) rescoring and oversampling: rescoring with the full vectors costs about half the time
  here, and whether it can be lowered without losing recall is to be measured on the golden set; (4) pre-warm the
  graph and binary files after Qdrant starts, so the first searches after a restart are not the slow ones; (5) a
  newer Qdrant (1.16 or later) with `hnsw_config.inline_storage`, which stores each neighbour's quantized vector next
  to the link so a graph step is one read (an estimate from its file format: about 150 GB more disk; it needs a
  staged upgrade from 1.12); (6) the binary copy in RAM (`always_ram: true`), about 5.3 GB more pinned (about 12.8 GB),
  which misses the 10 GB goal: the last resort.
* **The code is the truth for the semantic settings.** `embed.SEMANTIC_HNSW`, `SEMANTIC_QUANTIZATION` and
  `SEMANTIC_OPTIMIZATION_THREADS` are the layout. A setting changed by hand on the box is put back within 15 minutes.
  To change the layout, change the constants; the job then applies the change, and for a graph or quantization
  placement change Qdrant rebuilds every segment's graph (hours of background work, limited by disk). A new collection from `embed` is created
  with the same constants, so a fresh embedding run starts on the same layout. This applies to **every box that runs
  the code**: a changed layout constant starts a rebuild of the semantic collection on each box's next maintenance run
  after the code update (hours of disk work, search unaffected). Unlike a change to `deploy/FORMAT`, nothing holds
  such an update back; a hold like that is a possible follow-up.
* **Qdrant's memory cap is 24G, and the page cache counts against it.** *(Amended 2026-12-04 by [D17](#d17): 24G
  applies during a build only; outside builds the cap is 28G.)* Under cgroup v2 the cache that Qdrant's
  memory-mapped files bring in is charged to its cgroup, so `MemoryMax` is also its cache budget. Measured under a 26G
  runtime cap: `memory.current` 27.91 GB, equal to the cap (anonymous 7.52 GB plus file 19.93 GB, of which 16.06 GB
  mapped); `memory.events` showed `max` 13693 (the cgroup reached its cap and reclaimed cache that often), `oom` 0 and
  `oom_kill` 0. Reclaiming cache is normal and never kills, but a smaller cap means a smaller cache and slower
  semantic search. The 14G first planned would have left about 6.5 GB of cache, less than the graph (about 10.4 GB)
  and the binary copy (about 5.3 GB) that a search walks. The cap's job is to stop a runaway Qdrant before the
  container runs out of memory, not to limit cache. On a 32 GB box 24G is what is left after the other units' caps:
  API 1.5G, build 5G, maintenance job 256M (the embedding run, 2G, never runs beside a build: they share the build
  lock) and about 1.25 GB for the system, so even if everything peaks at once the container does not run out. A box
  with less RAM lowers the cap by the difference; the cost is cache, so semantic search is slower. Qdrant's pinned
  memory during a monthly build, when two keyword indexes exist side by side, was then an estimate of 12 GB; it
  measured 13.7 GB on 2026-11-27 ([D11](#d11)). A box that set a cap at runtime keeps it until reboot; the unit's
  24G applies after the next `install.sh` run or reboot.
* **Alerting stays pull-only.** Nothing pushes. A stopped job, a recent crash or a Qdrant near its cap shows as
  `degraded` in `/v1/wiki/health` and as red lines in `wiki-mirror status`. *(Amended 2026-11-28 by [D12](#d12):
  still pull-only, and now with a monitor to do the pulling.)*
* **Accepted:** the job's resume depends on a Qdrant behaviour that a newer version may fix, which makes the resume a
  harmless no-op; the job does not start or retry embedding runs, and does not touch the keyword collection's
  settings or any segment size. ([D9](#d9) later made the semantic collection's segment size cap one of the settings
  it keeps.)

<a id="d9"></a>
## D9 - 2026-10-23 - Fewer, larger semantic segments: the cap goes from 1 GB to 10 GB, and the maintenance job applies it

**Decision.** The semantic collection's segment size cap (`max_segment_size`) goes from 1,000,000 KB (1 GB of vector
data) to 10,000,000 KB (10 GB, about 5.0 million passages a segment: Qdrant's KB is 1024 bytes, and a float16
1,024-dimension vector is 2,048 bytes). It is the public constant
`embed.SEMANTIC_MAX_SEGMENT_KB`, beside the other layout constants, and a new collection from `embed` is created with
it. The maintenance job keeps the live collection equal to it, as it does the others, and treats a difference as a
rebuilding change: Qdrant merges the small segments into big ones in the background, which rewrites all of them. The
job's guards for a rebuild are the ones it already had, plus one new one: free disk of the floor
(`min_free_disk_gb`) plus the room the merges need while they write (below). Decided by the maintainer.

**Context.** The 1 GB cap was set before the semantic collection existed, and its own comment said it was not
measured. D8 listed fewer, larger segments as the first lever against slow first-time searches. It was then measured
on the reference box (2026-10-23, Qdrant 1.12.4, `limit` 10, payload `page_id`). The data was in the host's ZFS cache
(the ARC), so 0 bytes came from disk and the faults were satisfied from host RAM:

| Case | Major page faults | Time |
|---|---|---|
| First-time query (a random stored passage's vector) | about 1,370 | about 460 ms |
| First-time query, rescoring off (`rescore: false`) | about 130 | about 200 ms |
| The same query repeated | none to speak of | about 45 ms |

A fixed baseline of 30 queries by point id had a median of 285 ms, a worst case of 332 ms and about 1,310 faults each.
Rescoring therefore causes about 1,230 of the faults. Qdrant rescores per segment: each of the 85 segments re-reads
its own top 10 from the float16 originals, which are 85 GB and so are never all cached. 85 segments x 10 candidates x
about 1.5 pages is about 1,275, which is the measurement. Right after the rebuild earlier the same day, first-time
queries read about 290 MB from disk each, with a median of 6 s (D8).

On disk the collection was 85 segments and 100 GB in all. Measured with `du --apparent-size --block-size=1K` (KiB),
the largest segment was 1,264,748 KiB against the cap of 1,000,000 KiB: a ratio of 1.265, so 1.27 times the cap,
because the cap counts the vector data only, and the graph, the binary copy, the payload and the id tracker come on
top.

**Reasoning.** What Qdrant 1.12.4 does with a larger cap (`lib/collection/src/collection_manager/optimizers/
merge_optimizer.rs`, `check_condition`, at tag v1.12.4): when a collection has more segments than
`default_segment_number`, the optimizer merges its smallest segments, at least 3 at a time, as long as their
cumulative vector size stays under `max_segment_size`. `default_segment_number` 0 means automatic: the CPU count
clamped to 2..8, which was 6 on the reference box's six cores at the time (8 since it has 24; *corrected 2026-12-30: it never had 24, it had no CPU limit from 2026-11-27 and has been held to 6 since 2026-12-17*). With a 10 GB cap about 9 one-GB segments go into each
merge, and merging stops once the three smallest left exceed the cap, at about 10 or 11 segments in all. Each query
then walks about 8 times fewer graphs and does about 8 times fewer rescoring reads, if the page faults scale with the
segment count as measured above. **That is an expectation, to be measured after the merge, not asserted.**

Each merge writes the new segment before it deletes the old ones, and builds the new segment's HNSW graph on the
heap. The measured links file is about 251 bytes a point, so about 1.26 GB for a 5.0M-point segment.
`SEMANTIC_OPTIMIZATION_THREADS` is 2, so two merges were expected to run at once. *(Corrected 2026-12-04, [D17](#d17):
Qdrant's optimizer CPU budget admits one optimization job at a time across the node, so they never did. The
figures below for two merges at once are an upper bound.)*

**Alternatives considered.**

* **Turn rescoring off.** It cuts the first-time query from about 460 ms to about 200 ms, but it gives up recall that
  has not been measured on the golden set. It stays a lever (D8, lever 3) and is not needed to reach the segment
  count's effect.
* **A cap between 1 GB and 10 GB.** It would leave more segments, and the faults scale with the segment count, so
  the gain is the one thing being bought; a second rewrite to go further would cost the whole 100 GB again. 10 GB
  leaves the transient disk and heap below at a size the box has room for.
* **Leave it.** The cost of the status quo is a first-time search of about half a second and seconds to tens of
  seconds after a restart, and nothing searches the semantic collection yet. This decides what hybrid search starts
  from.

**Consequences.**

* **One rewrite of about 100 GB in the background.** Likely hours: the 85-segment rebuild of D8 took 5 h 42 min and
  was limited by disk. Search keeps answering throughout. The collection shows `yellow` ("building its
  search graph") while it runs, and the job records an `applied_settings` action with the change text
  (`segment size cap: 1000000 KB -> 10000000 KB`) when it starts it. Every box that runs the code applies it on its
  next maintenance run after the update, as for any layout constant (D8).
* **Transient disk of about 25 GB and heap of about 2.5 GB, as an upper bound.** *(The node runs one merge at a
  time, see the correction above; the job's guard still reserves room for two.)* Two merges at once, each writing a segment of up to
  10,000,000 KiB x 1.27 (about 12.1 GB) before it deletes its inputs, is 2 x 10,000,000 KiB x 1.27 = 24.2 GB (of 1024
  cubed bytes, the unit the job's disk check uses), rounded up to 25. The job derives this from the constants
  (`SEMANTIC_OPTIMIZATION_THREADS` x `SEMANTIC_MAX_SEGMENT_KB` x 1024 x `SEGMENT_DISK_FACTOR`) and holds a rebuild
  back until free disk is the floor plus that room: with the default 20 GB floor, 45 GB. Before this the job
  checked only the floor, which was written for 1 GB segments. Two graph builds at 1.26 GB each is about 2.5 GB of
  heap, on top of the 7.5 GB at rest: about 10 GB, under the 90% hold line of a 24G cap. A merge that a Qdrant
  restart cuts short leaves the collection `grey`, and the crash-loop guard decides whether the job resumes it.
* **A wait for green before it is measured.** `yellow` means merges are still running; the numbers are taken when the
  collection is `green` and the segment count has stopped falling. Any measurement during the merge says nothing
  about the result.
* **The measurement plan.** After `green`: (1) the same 30 queries by point id as the baseline, compared with the
  baseline for the overlap of the top 10 (recall of the merged index against the 85-segment one, which should be
  near-identical, and is not assumed to be) and for time and faults; (2) the first-time probe, with and without
  rescoring, on fresh random stored vectors, with the page cache as warm as for the baseline. The result is written
  back here. If the faults do not fall about in proportion to the segments, the expectation above was wrong and this
  decision says so.
* **The storage's record size is left alone until after that measurement.** Lever 2 of D8 (a smaller ZFS
  `recordsize` for Qdrant's dataset) applies only to files written after it changes, so it could be had for free
  during this rewrite. It is left out on purpose: two changes at once would not say which one helped, and the first
  measurement has one question, what the segment count does. The cost accepted is that if a smaller record size turns
  out to help, it takes a second rewrite of the files after it is set.
* **The cap is a setting of the code, like the rest.** A cap changed by hand on the box is put back as a rebuild
  within 15 minutes (hours of merging), so the way to change it is to change `SEMANTIC_MAX_SEGMENT_KB`. It is not
  adjustable in `mirror.yaml`: that would be a knob where a decision was made.
* **Accepted:** a segment of 10 GB is searched as one unit and rewritten as one unit, so the next rewrite that touches
  one (a vacuum after many deletions, or a graph rebuild) costs up to 12.1 GB of disk and about 1.26 GB of heap at a
  time, not the 1.2 GB of disk it did before. How much the monthly update ([D3](#d3)) rewrites on the new layout is
  not measured; it is looked at after the first update that follows this change.

<a id="d10"></a>
## D10 - 2026-10-23 - Search modes: lexical, semantic and hybrid, one result shape; the API embeds the question

**Decision.** `POST /v1/wiki/search` and the MCP `wiki_search` tool take a `mode`: `lexical` (the default,
unchanged), `semantic` or `hybrid`. Decided by the maintainer.

1. **One result shape.** Every mode returns the same `SearchReply` and `SearchResult`: page id, revision id, title,
   section, snippet, score, URL and the disambiguation flag. The reply's `mode` names the mode that answered, which is
   always the one asked for. Only `score` differs in meaning (BM25, cosine similarity, RRF sum), and it is documented
   per mode as not comparable across them. The two collections share point ids and payload fields
   ([ARCHITECTURE.md](ARCHITECTURE.md)), so a semantic hit is the same kind of object as a keyword hit and passes
   through the same fold to one result per article, the exact-title-first rule, the disambiguation ordering, the
   store and `text_hash` checks, and the same snippet.
2. **Hybrid is RRF with k=60, keyed on (point id, `text_hash`).** Each list is the best `limit x 4` passages; a
   passage scores `weight / (60 + rank)` in each list it appears in, ranks from 1, and the scores add; the best fused
   passage of each article is kept. A passage whose `text_hash` differs between the lists is two keys and is never
   merged: that is the reason for the key ([ROADMAP.md](ROADMAP.md) W2 item 5, [DESIGN.md](DESIGN.md) section 12.6).
   The two weights are named constants at 1.0 and 1.0 and are **not tuned**: on the evaluation sample equal-weight
   fusion's hit@1 (0.713) trailed dense alone (0.823) with hard negatives, and W2 item 6 requires a weight check on
   the golden set at full scale before hybrid becomes the default. With no searchable keyword term, hybrid is the
   semantic list alone, and still says `hybrid`. The two lists are queried one after the other, not in a thread pool,
   until a measurement says otherwise.
3. **The default stays `lexical`.** W2 item 5 says hybrid becomes the default only after the golden set passes. That
   rule stands. `semantic` and `hybrid` are opt-in.
4. **The model is taken from the semantic index's state, not from the settings.** A question must be embedded by the
   model the passages were: another model gives vectors of the right length and a similarity that is silently
   meaningless. `embedding_model` in `mirror.yaml` is what the *next* embed run will use; the query side reads the
   `model` and `dimensions` the last run recorded in `state/index_semantic_<born>.json`. The query is sent as plain
   text, the form the evaluation measured (D5).
5. **No silent fallback.** A `semantic` or `hybrid` request that cannot be served is `503 semantic_unavailable`
   with a plain reason, and is never answered with keyword results under another mode's name. A Qdrant failure on the
   dense query keeps the existing `503 index_unavailable`. The MCP tool gives a fixed sentence the model can act on.
6. **The semantic index is paired with the served store, and is usable only for the same snapshot.** `serving`
   follows the `wikipedia_semantic` alias on the lexical alias's cadence (`ALIAS_RECHECK_SECONDS`) and accepts it only
   when: the alias exists; its state is readable and `complete`; its `applied_snapshot` equals the served lexical
   store's; it was cut by this code's chunker; `embedding_url` is set; and `EMBEDDING_API_KEY`, if there is one, is
   printable ASCII (a header cannot carry anything else). Otherwise `semantic` and `hybrid` are
   unavailable with one plain reason, and health reports it (`search_modes`, and `semantic.searchable_reason`). The
   pairing reads local state and Qdrant only, never the embedding server. An unpaired semantic index does not make
   health `degraded`: nothing depends on it by default.
7. **After a monthly build the answer is a clear 503 until the catch-up.** The build of 2026-11-02 moves the served
   snapshot, and the semantic index stays on 2026-10-01 until the semantic catch-up exists
   ([ROADMAP.md](ROADMAP.md#the-semantic-catch-up)). During that time a semantic hit's passage number and section
   would point into the wrong month's text. So `semantic` and `hybrid` answer 503 with, for example, *the semantic
   index is of snapshot 20261001, the articles served are of 20261101; the semantic catch-up brings it up to date*,
   and `lexical` carries on. This is the intended behaviour, not a fault.
8. **The query embedding comes from the API process itself, and the API user gets one outbound connection.** The
   API calls the embedding server's `/api/embed` with its own key: `EMBEDDING_API_KEY` in the API's environment, that
   is in `/etc/wiki-mirror/mirror.env` (the API unit's `EnvironmentFile`), a different key from the embed run's
   `embedding.env` (D7), so either can be rotated alone. Until now the API user had no outbound connections at all
   (D2, D6). It may now connect to the embedding server's host and port and nothing else. This is a change to who may
   open a connection, so it is a security change: the nftables rule, the installer and the operations and security
   documents change in the same release. The rule is one line, `meta skuid "wikimirror" ip daddr $EMBEDDING_V4 tcp
   dport $EMBEDDING_PORT accept`, in its own `embedding-server` marker block, so a site with no `EMBEDDING_HOST` and
   `EMBEDDING_PORT` in `site.env` gets no such rule and the API user is refused everything, as before. It sits above
   the `wikimirror`/`qdrant` refusals, which stay above every other accept (so no later rule can widen what the two may
   do); it is the only accept above them besides the established flows and loopback. Qdrant gets no exception. DNS
   comes after the refusals, so the API user cannot resolve a name: `embedding_url` must hold the server's IPv4
   address and port, the same as `site.env`. A box applies the rule only when `install.sh` is run again (the update
   path reports a changed firewall and never applies it). The installer prints one line, and still succeeds, when
   `site.env` names a server and `mirror.yaml` an `embedding_url` but `mirror.env` has no `EMBEDDING_API_KEY` line (a
   keyless Ollama is valid); it never writes, rewrites or prints that line, and keeps `mirror.env` root:root 0600.
   Its check that the API user is refused outbound connections still probes a public host and never connects to the
   embedding server as that user. The client is synchronous (the routes are plain `def`), has no retries (a
   person is waiting; the caller can ask again) and a 15 s timeout (a cold model load, the slowest healthy answer,
   took about 1.5 s on the reference box; a warm embedding 25-70 ms). A new setting, `query_embedding_headers`, is
   separate from `embedding_headers` because the bulk run's headers lower its priority (`X-Priority: 3` on the
   reference box's router) and a person waiting on a search should not get background priority.

**Alternatives considered.**

* **Make hybrid the default now.** Rejected: the golden set and the fusion-weight check (W2 items 5 and 6) have not
  run on the full index, and equal weights trailed dense alone on the evaluation sample.
* **Fall back to keyword results when the semantic side fails.** Rejected: the reply would say `semantic` over
  results that are not, which is the silent fallback that hides a broken dependency. A client that wants keywords
  can ask for them.
* **Embed the question in another process (the build user's, or a small service), so the API keeps no egress.** Not
  chosen: the maintainer decided that the API embeds the question itself, which is one more moving part fewer, at
  the price of one narrow egress rule for the API user.
* **Take the model from `mirror.yaml`.** Rejected for the reason in item 4: a changed setting would silently break
  every semantic query until the next full embedding run.
* **A thread pool for the two lists of a hybrid query.** Not done: the embedding is tens of milliseconds and
  nothing yet says the two Qdrant queries are worth reasoning about concurrently. Revisit with a measurement.

**Consequences.**

* **Not measured yet:** the latency of a `semantic` or `hybrid` request through the API (the embedding is about
  25-70 ms warm and about 1.5 s on the first request after the model is loaded; a semantic query to Qdrant took about
  45 ms cached, D9), and the quality of equal-weight fusion at full scale. The first is read off the first real
  requests; the second is W2 item 6.
* **The embedding server becomes a dependency of two modes.** When it is down, `semantic` and `hybrid` fail with
  `503 semantic_unavailable`, and `lexical` does not notice. Health does not call it, so it does not show there.
* **A key in `mirror.env` that the embedding server must accept.** Without `EMBEDDING_API_KEY` the API sends no
  `Authorization` header (right for a server that wants none, a 401 for one that does, which is reported as a refused
  key, naming the variable but never the key).
* **Accepted:** an attacker who takes over the API process can now send requests to the embedding server with the
  API's key, limited to what that server lets the key do. It still cannot reach any other host or port or resolve a
  name; each attempt is counted in `service_refused` and logged. The mitigations are the narrow rule, a key of its own
  that may embed and nothing more, and a rotation that does not touch the bulk run's key. The operator procedure and
  the failure sentences are in [OPERATIONS.md](OPERATIONS.md#turning-on-semantic-and-hybrid-search).
* **The operator command shows the reason.** `wiki-mirror search --mode semantic|hybrid` prints a
  `semantic_unavailable` reply's reason and exits 1, and `wiki-mirror status` shows `search_modes` and the reason. For
  that its API calls use `curl --fail-with-body` (curl 7.76; Debian 12 ships 7.88) so an error status still hands
  over the reply's body.
* **The monthly cycle has a gap until the catch-up.** From each build until the catch-up completes, `semantic` and
  `hybrid` are unavailable. The gap is the catch-up's to close; hybrid cannot become the default before it does.
* **Accepted:** a semantic request that is paired at the moment of a snapshot swap may see the unpaired reason once,
  for the few milliseconds between the swap and the next pairing look.
* **A bound and a breaker keep a stalled embedding server from starving the API (review of 2026-10-23).** The routes
  run in anyio's pool of 40 threads, shared with lexical search and `/v1/wiki/health`, and one embedding call can hold
  a thread for its whole timeout. So at most 4 embeddings run at once (the fifth fails at once, kind `busy`), the
  connect timeout is 3 s while the read, write and pool timeouts stay 15 s, and after 3 timeouts or unreachable errors
  in a row the embedder refuses for 30 s (kind `breaker_open`), then lets one trial call through: a success closes it,
  a failure opens it again. A call the server answered (a refused key, another status, a bad reply) never counts and
  closes the breaker, because the server is up. The state belongs to one embedder, one per pairing, with one shared
  `httpx.Client` (an SSL context costs about 3.4 ms of CPU with the GIL held to build, per call). Every failure,
  including an undecodable reply, a 400-digit integer in a vector, and a key that is not printable ASCII, is a
  `QueryEmbedError` and so a 503, never a 500; non-ASCII header values are refused at startup.
* **The dense query's quantization parameters are explicit.** It sends `rescore=True` and `oversampling=1.0`, from named
  constants, so Qdrant's defaults are not what recall depends on. The per-segment candidate pool is already
  `limit x 4` (32 for the default limit of 8), which reaches the evaluation's measured setup (10 x oversampling 3.0,
  recall@10 at least 0.9997); rescoring costs candidates times segments (D9). The golden-set run tunes it (W2 items 5
  and 6). The keyword query sends none: sparse vectors are not quantized.
* **`wiki-mirror status` warns when the installed firewall is not the checkout's.** `update.sh` reports a changed
  firewall and never applies it, so a box can run new code under old rules, advertise `semantic` in `search_modes`, and
  have the rules refuse the API's embedding call (each attempt counts in `service_refused`). Status renders the
  checkout's ruleset for this site with `install.sh --show-firewall`, as `update.sh` does, and says so when it differs
  from the installed file. It says nothing when the ruleset cannot be rendered; `update.sh` and the installer already
  report that.

<a id="d11"></a>
## D11 - 2026-11-27 - A build deletes the keyword collections that are not serving before it creates its own

**Decision.** When a full build creates its keyword collection, it first deletes every `wikipedia_lexical_<born>`
collection that is neither the alias's current target nor the one being built: the debris of failed builds and the
rollback copy the last swap kept. Decided by the maintainer. It deletes only names this code creates, so the semantic
collections and anything made by hand are never touched; it deletes nothing when the alias points nowhere (nothing then
says which collection is live) or when the alias's target is not one the API can serve (no usable index state, or no
complete article store of its snapshot opens: the same test `serving` applies, and the state in which the API keeps
serving the previous collection by name); and a resume of a half-built collection deletes nothing. The swap at the end of a
build is unchanged: it still keeps the new collection and the one it replaced.

**Reasoning.** **Measured:** the monthly build of 2026-11-02 was OOM-killed on the 16 GB container with three
collections loaded (the serving keyword collection, the semantic one and the new keyword collection), and it left
`wikipedia_lexical_20261101` behind with 31M points, about 4.7 GB of anonymous Qdrant memory. Nothing deleted it: the
swap that removes superseded collections runs only when a build succeeds, so the next build would have started with
that debris loaded as well. And every successful swap kept the replaced collection as a rollback copy, so a build
after a success would have started with the serving collection, the rollback copy, the new one and the semantic one
loaded. **Capped:** with the cleanup a build's peak is the serving keyword index, the new one and the semantic index,
whatever failed or succeeded before it. With the serving index, the semantic index and 75% of the new one loaded,
Qdrant's anonymous memory measured 12.2 GB; with the whole of the new index loaded, at the end of the November build
(2026-11-27), it measured 13.7 GB, and the cgroup's peak with page cache included was 16.8 GB, with no OOM kill.
That fits the box as it is now, a 32 GB container on a host it shares with other containers; it did not fit the
16 GB container, and the cleanup does not make a build smaller than that, it keeps it from growing.

**Alternatives considered.**

* **Delete only the orphans of failed builds and keep the rollback copy.** Rejected: the rollback copy would be one
  more keyword index in memory for the whole of every build. Memory is the scarcer resource here, and the serving
  collection is a way back that a build never touches.

**Consequences.**

* **Accepted:** the rollback copy lives only between builds. It is made by a swap and deleted when the next build
  starts, so there is none while a build runs. The way back during a build is the serving collection itself, which a
  build never touches. A build that fails, or is refused for lack of disk, has already deleted the previous rollback
  copy.
* Amended by [D23](#d23): the rollback copy now lives 48 hours after a swap, not until the next build.
* **The cleanup comes before the disk check**, so the space the deleted collections held can count towards
  `min_free_disk_gb`. Qdrant may free a deleted collection's files in the background, so on a nearly full disk the
  check can still refuse the first start; the retry an hour later sees the space.
* **Nothing is guessed when the alias is missing or its target is not servable.** The build goes on, warns in the
  log (`cleanup_skipped_no_alias`, `cleanup_skipped_alias_not_servable`) and leaves the other collections alone until
  its own swap, which behaves as it did before.
* **A Qdrant error during the cleanup fails the build** with the usual `failed` build state; running it again
  repeats the cleanup. The article stores and index states of a collection deleted early stay until the swap prunes
  them, as before.

<a id="d12"></a>
## D12 - 2026-11-28 - Alerts are pulled: a monitor polls health, and `status` is the one signal

**Decision.** The mirror sends no alert. An external monitor (Uptime Kuma, Home Assistant, ...) polls
`GET /v1/wiki/health` every 5 minutes with a key of its own and alerts when `status` is not `ok`, or when there is
no answer. Decided by the maintainer. To make that one field enough, health's `status` turns `degraded`, with a
fixed plain sentence in `reasons`, on five more causes: the last code update was `held`, `failed` or `rolled_back`;
code updates have been `deferred` for more than 4 days (`UPDATE_DEFERRED_DAYS`); and a running build has not
stamped its state for 12 hours (`BUILD_STALLED_HOURS`). Like the maintenance-record causes they only turn a serving
mirror `degraded`, never override `building` or `empty`, and each is logged once when it starts and once when it
clears. `update.sh` records `deferred_since`, when the current run of deferrals began, so health can tell a night's
wait from a week's.

**Reasoning.** **Measured:** the monthly build of 2026-11-02 failed and nobody saw it for 25 days
([OPERATIONS.md](OPERATIONS.md#the-monthly-build)); health said `degraded` only once the snapshot passed 40 days. The
faults that needed a person on the nightly update path (a held format change, a failed or rolled-back update) were
reported and not flagged, and a hung build was not noticed at all. **Thresholds:** an update defers while the build
lock is held, and the longest legitimate holder is the full embedding run, measured at about 3 days (2026-10-20 to
2026-10-22, [ROADMAP.md](ROADMAP.md) W2), so 4 days is that plus a day. A normal build stamps its state after every
downloaded chunk (about 6 s each), every parsed chunk (minutes) and every 20 indexed batches (about 10 s; the
longest Qdrant stall measured was 144 s), and waits for nothing between stages, so 12 hours is far past any normal gap.
**Pull, not push:** a monitor that asks needs no new outbound connection from the box, and it notices a box that is
down, which a box cannot report itself.

**Alternatives considered.**

* **Push an alert from the box** (mail, a webhook, a chat message). Rejected: it needs a new egress, which is a
  security change ([the network rules](OPERATIONS.md#network)) for the API user, or a new user and unit with their
  own rule, and it says nothing when the box, the container or the network is down, which is the case that went
  unseen longest.
* **Leave the update outcomes as reporting only and tell the monitor to read `update.outcome`.** Rejected: a monitor
  would need to know the outcomes, and the next one added would be silently missed. One field is a smaller contract.

**Consequences.**

* **Accepted:** a `held` update keeps health `degraded` every night until a person accepts it
  (`wiki-mirror update --accept-format-change`) or a later run finds nothing to hold; before this, "held" was a state
  a box could stay in without anyone being told. A deferral with an unknown start (a record from before the field
  existed) raises nothing, so a box already deferring when this ships is flagged only after its next deferral.
* **Accepted:** `semantic.status` (`grey`, `red`) and `maintenance.problems` stay out of `status` ([D10](#d10)):
  nothing depends on the semantic index unless a search asks for it. A monitor that wants them adds a second check.
* **A first build reads `building`, not `degraded`**, so a monitor on a new box alerts until it is serving, which is
  right: nothing is served.
* **No change to the network posture.** The monitor connects in from the LAN like any client, with a key of its own
  (`wiki-mirror key add monitor`), which can be revoked alone.

<a id="d13"></a>
## D13 - 2026-11-28 - The semantic index's store is kept: a build's prune also keeps the article store it is paired with

**Decision.** After a keyword build swaps in its collection, the prune of local files (`index._prune_local`) keeps
one more article store besides those of the two kept keyword collections: the store named by the `applied_snapshot`
in the state file of the collection behind the alias `wikipedia_semantic`. When that state is unreadable or records
no snapshot, it keeps the store of the target's born tag (the date in its name) instead. With no semantic alias it
prunes exactly as before. When Qdrant cannot say where the alias points, the prune deletes no store and no index
state, logs a warning (`prune_skipped_semantic_alias_unknown`, with the exception's type and nothing else), and the
build still succeeds; the next build prunes what this one left. Only the alias target counts, never every
`index_semantic_*.json`. There is no `deploy/FORMAT` change: nothing stored changes shape,
only which old files survive.

**Reasoning.** The semantic index is brought up to date in place, a month or more after the keyword one
([ROADMAP.md](ROADMAP.md), "Semantic catch-up"), so it is paired with an older store than either kept keyword
collection, and the catch-up needs that store to detect renamed pages: a moved page keeps its `text_hash`, but its
vectors carry the old title, and only the old store says what the title was. **Measured on the box, 2026-11-28:** the
semantic index (`wikipedia_semantic_20261001`) is paired with the snapshot of 2026-10-01; the November build kept
`20261101` and `20261001`; the next build (2026-12-01, 23:05) would keep `20261201` and `20261101` and delete the
`20261001` store, so the catch-up would have to re-embed every page whose revision moved instead. **Alias only:**
nothing deletes a semantic state file, so reading every `index_semantic_*.json` would let an abandoned semantic
collection's state pin its store for ever. **Unknown means keep:** the prune runs after the swap, so a failure to
delete costs disk, never correctness; guessing wrong deletes the one file that cannot be rebuilt without the
snapshot download.

**Alternatives considered.**

* **Keep a third keyword collection's store (the last three months).** Rejected: it keeps a store the pairing does
  not name, and the pairing can drift further than any fixed count of months.
* **Have the catch-up re-embed every page whose `revision_id` moved when the store is gone** (the fallback in the
  roadmap). Kept as the fallback, but rejected as the plan: it re-embeds a few hundred thousand pages to find the few
  that were renamed.

**Consequences.**

* **Accepted:** one more article store on disk while the semantic index lags the keyword one. It is released by the
  next build after the catch-up moves `applied_snapshot`.
* **Accepted:** a build that cannot read the semantic alias keeps every old store until the next build, and says so
  in the log.
* **The catch-up will amend this decision** when it lands: it moves the semantic `applied_snapshot` forward, which
  moves the pinned store with it, and may change how the store is found. (Landed in [D14](#d14): the store this
  decision keeps is now required, and the catch-up reads it.)

<a id="d14"></a>
## D14 - 2026-11-29 - The semantic index catches up in place, reusing vectors

**Decision.** `wiki-mirror embed` decides by itself what the semantic index needs (`catchup.choose_mode`): a **full
run** (a new collection, every passage embedded: the first run, the resume of an unfinished one, or `--full`), a
**catch-up**, or nothing. A catch-up brings the existing collection, the one behind the alias `wikipedia_semantic`,
from the snapshot A its state records to the snapshot T the keyword index serves, **in place**: it never recreates,
updates or re-aliases the collection (an HNSW parameter change rebuilds every segment, 5 h 42 min,
`maintain.py`), and it embeds only text that is new. Amends [D13](#d13) (its store is now required).

* **The diff reads the two article stores, never Qdrant.** One merged pass over `iter_signatures()` of the store of A
  and the store of T lists the pages that changed (text, title, disambiguation flag, added, removed) and is written
  to a change list (`state/catchup_<born>_<A>_<T>.list`), so the apply needs no second diff, resumes by page id, and
  the safety valve counts before anything is written. Qdrant is read **per listed page only**, by a filtered scroll
  on the `page_id` payload index: what the collection really holds decides every write, so a page in any
  intermediate state (untouched, part applied, reverted after the target moved on) is repaired the same way.
* **Reuse is keyed on the exact embedded text.** A vector is a function of `passage_embedding_text` (title, heading
  and passage). A heading-aware cut renumbers every later chunk when one is inserted, and an edit inside a long
  section shifts the overlapping spans after it, so chunk numbers say little. A new passage takes the vector of
  *any* point of its page that was embedded from the same text, under any id: **keep** (same id, same text: only
  the payload is written), **move** (the vector is read from the source point and upserted under the new id) or
  **embed**. A rename changes the title in every passage, so every passage of a renamed page is embedded. (Not quite:
  a passage whose heading equals the title, ignoring case, is embedded without the title, so a case-only rename keeps
  it; corrected in [D16](#d16).)
* **A new payload field, `embed_hash`**: `records.text_hash` of the passage's embedding text, written by the
  catch-up on every point it writes and by the full run on every point from now on. It makes what a held point was
  embedded from explicit. A point without it was written by the full run before the field existed or by a completed
  catch-up, and holds chunk `chunk` of the text named by its `text_hash`, under the title of the store of
  `applied_snapshot`; the catch-up only ever writes points that carry it, so that invariant holds while one is
  pending. **This is not a format change** and does not touch `deploy/FORMAT`: the semantic collection is not in
  it, search reads payload keys by name, and the keyword payload is unchanged.
* **The safety valve is 40% of the old store's articles**, counting pages that need real work (text changed,
  renamed, added, removed), and it is checked at the end of the plan, before anything is written. A second guard
  trips during the apply: after 180,000 passages (about 20,000 changed pages), refuse if more than 60% of them
  needed an embedding. There is no override flag: past either, the remedy is `embed --full`.
* **Refusals are exit 2.** `embed.EmbedRefused` (the valve, the embed trip, a base point count that is not the
  state's, a missing store of A, vectors made with other settings than the configuration's, a keyword index older
  than the semantic one, a verify that failed twice) maps to exit code 2, which the unit's
  `RestartPreventExitStatus=2` does not retry: a person must decide. Every other failure is exit 1 and resumes from
  its checkpoint.
* **Verify has no checkpoint, and the catch-up settles before it finishes.** A write acknowledged with `wait=True`
  can be lost in a power cut until Qdrant and the file system flush it. A verify that resumed past pages it had
  already read would then record the catch-up done over lost writes, and for a renamed page leave vectors made under
  the old title beside the new text's hash, which the next catch-up would trust as sources. So verify starts from
  the first listed page in every process, and when it is clean the run waits 60 seconds (a Qdrant flush interval
  and a ZFS transaction group, with margin) and counts again before `applied_snapshot` moves. (Found in review.)
* **While a catch-up is pending the semantic index is unpaired**, whatever `applied_snapshot` says: serving answers
  `semantic` and `hybrid` with 503 and the plain reason that the catch-up to snapshot T is in progress. This holds
  even when the keyword index is rolled back to A mid-catch-up, because points of A already hold T's text.
* **Revision-only pages keep A's `revision_id` in the payload.** A page whose text, title and disambiguation flag
  are unchanged is not listed; search shows the revision from the article store (`search.py`), never from the
  payload, so nothing reads the stale value.
* **A moved vector is not bit-identical.** Qdrant normalises a vector it receives (cosine distance), so a moved
  vector is re-normalised on write. It is the same direction to rounding, and the engine's tests compare with a
  tolerance.

**Measurements.**

* **M0 (2026-11-28, October to November, both stores on the 16K copies, merged signature pass 1,753 s):**
  888,717 pages changed their text (**12.25%** of the articles, **22%** of the text), 19,602 were added, 8,358
  removed and 1,863 renamed. Re-embedding whole changed pages would be about 9.4 million passages, about 15 hours
  at the embedding server's 175 passages per second.
* **M5 (every 240th page of the November title index, 30,235 pages, cut as `embed` cuts):** 3,633 changed pages
  with 32,343 new passages, of which **76% keep, 4% move and 20% need an embedding**; 134 deletes. Scaled: about
  **1.6 million embeddings, 2.6 hours, a month**, against 15 hours, and about 2.5 to 3 million (4 to 5 hours) for
  October to December in one run.
* **The Qdrant diff was rejected on cost.** Scrolling the semantic collection's payloads is about 100 minutes and
  about 315 GB of physical reads even with `primarycache=all`, because Qdrant stays on the 128K dataset; a signature
  pass of one store on the 16K dataset is about 11 minutes.

**Alternatives considered.**

* **Re-embed every page whose text changed.** Rejected on M0 and M5: about 9.4 million embeddings a month for 1.6
  million that are really new.
* **Diff by scrolling the collection's `text_hash`.** Rejected on cost, above.
* **Key reuse on chunk number.** Rejected: one inserted section renumbers every later chunk of the page, so a number
  match would put a vector on a point whose text it was not made from.
* **A valve with an override flag.** Rejected: a change touching 40% of the articles is a parser or store change, not
  Wikipedia, and the remedy is a full run on purpose.
* **A weaker path when the store of A is gone** (re-embed every page whose revision moved). Rejected for one code
  path and no silent fallback: it refuses, and names `embed --full`.

**Consequences.**

* **Accepted: the Qdrant write cost.** The payload carries the article's `text_hash`, so every passage of a changed
  page is rewritten, a keep update included: about 9.4 million point rewrites a month, about 22% of the collection.
  The optimizer's vacuum then rewrites most segments about monthly (about 25 GB transient, an HNSW rebuild per
  vacuumed segment, ungated); the catch-up checks that room first. 76% of those rewrites change nothing but the hash.
  A per-passage hash would avoid them, but search and fusion key on the article hash
  ([DESIGN.md §12.6](DESIGN.md#126-the-monthly-update-w3)), so it is a later, separate change.
* **Accepted: the first run is a plan of about 30 minutes before anything is written**, and the operator runs
  `embed-now --dry-run` first to see its counts.
* **The store of A is required** and is released by the next build's prune once `applied_snapshot` moves.

<a id="d15"></a>
## D15 - 2026-12-03 - The semantic catch-up runs by itself after each successful build

**Context.** The first catch-up (2026-11-29, [D14](#d14)) ran by hand. It needed Qdrant's memory cap raised by hand
(`systemctl set-property --runtime`), and about two hours of waiting after it finished before the collection was
`green` and semantic search worked again. The December build (2026-12-02) passed unattended, so the one remaining
manual step in the month was the catch-up, and nothing showed when it was forgotten.

**Decision.** Three changes make the monthly catch-up run unattended. It is the update path, so it is recorded here.

* **It starts by itself.** `wiki-mirror-build.service` has `OnSuccess=wiki-mirror-embed.service`; a failed or stopped
  build starts nothing. The embed unit's default is `EMBED_ARGS=--catch-up-only`: `wiki-mirror embed
  --catch-up-only` does a catch-up if one is due and otherwise exits 0 having started nothing (no semantic index,
  an unfinished first run, nothing to do, no `embedding_url`). It never starts a full run, which is days of the
  embedding server's time and stays a person's decision (`wiki-mirror embed-now`). A refusal is still exit 2, loud and
  not retried. `embed-now` now always writes `/run/wiki-mirror/embed.args` (`EMBED_ARGS=` for a plain run,
  `EMBED_ARGS=--full`), which overrides the default; the build unit's ExecStartPre removes a stale file so the start
  after a build does not inherit a failed manual `--full`.
* **Qdrant's memory cap is borrowed for the run.** *(Superseded 2026-12-04 by [D17](#d17): Qdrant keeps 28G outside
  builds, the build lowers it to 24G, and the wait for green below is gone.)* The embed unit's ExecStartPre raises
  `wiki-mirror-qdrant.service` MemoryMax from 24G to 28G (runtime only), and its last ExecStopPost puts 24G back, on
  every stop. The 4G are the build unit's 5G, which cannot be in use: the build and the embed share the build lock.
  After a catch-up, `catchup.wait_for_green` waits (poll 60 s, a progress line every 10 minutes, at most 6 h) until
  the semantic collection is `green` before the process exits, so the borrowed cap and the lock are held for as long
  as Qdrant's optimizer needs; on timeout it logs a warning and exits 0.
* **Serving and health follow the collection's status.** *(The "only when green" rule was superseded 2026-12-04 by
  [D17](#d17): it pairs when nothing significant is left to index; the reason text changed too.)* `serving.py` pairs the semantic index only when Qdrant
  reports its collection `green`; otherwise `semantic` and `hybrid` answer 503 `semantic_unavailable` with the reason
  that the semantic index is still being indexed (Qdrant status `<status>`), and it re-pairs by itself on a later
  look. Health gains a cause: a complete semantic index whose applied snapshot is older than the served one, with the
  build in phase `serving` and `updated_at` more than `SEMANTIC_BEHIND_DAYS` = 2 days ago, makes status `degraded`. A
  box with no semantic index is never degraded by it.

**Alternatives considered.**

* **A timer for the embed unit.** Rejected: a second schedule to keep in step with the build's, whose start date
  moves; `OnSuccess=` fires exactly when there is something to do.
* **A config switch to turn the automatic start on.** Rejected: a knob instead of a decision. `--catch-up-only`
  already makes it a no-op on a box without a semantic index.
* **Raise Qdrant's cap to 28G permanently.** Rejected: the sum of the units' caps would no longer fit 32 GB during a
  build. *(Done in [D17](#d17) with the build unit lowering it to 24G for its own run.)*
* **Warm the page cache after green.** Not built: the first 100 or so searches after green take 2 to 3 s, under the 5 s
  limit, and it is not worth the code. It stays on the [roadmap](ROADMAP.md#the-semantic-catch-up) as possible work.

**Consequences.**

* **A catch-up that stopped, was refused or failed shows on health after 2 days** (`degraded`, with the snapshots and
  the days), where before it showed nowhere.
* **The nightly update defers while the catch-up holds the build lock**, as before; the catch-up is hours, plus up to
  six waiting for green.
* **Accepted:** the embed unit runs two commands as root (`+`) that change a runtime property of the Qdrant unit.
  Nothing is written to disk, and a reboot restores the unit file's value.
* **Not yet proven on the box:** `OnSuccess=` and the empty `EMBED_ARGS=` override of the default are covered by the
  deploy tests but untested on a real systemd 252 until the build of 2027-01-02. If the catch-up does not start after
  that build, `wiki-mirror embed-now` is the fallback and health says so after 2 days.

<a id="d16"></a>
## D16 - 2026-12-03 - The catch-up writes kept payloads by page, keeps legacy points legacy, and prepares pages in parallel

**Context.** The first run of the November to December catch-up (2026-12-03) ran at 900-980 passages/s, then 500-700
once Qdrant's optimizer began building graphs. On the reference box (Qdrant 1.12.4) the kept passages were about 76% of
the points written and the payload updates about 80% of the write time: `batch_update_points` of 256 single-point
operations averaged 434 ms, against 264 ms per 128-point upsert. The build stage's scrolls averaged 713 ms and the stage
was busy about 45 s of every minute, with the rest of the box about 85% idle. The run was paused at 19:47 (page id
217,104 of 770,646 listed) to change the write path, after the measurements below.

* **Benchmark (local, Qdrant 1.12.4, 5M points, 8-dimension vectors, the real payload shape).** 256 single-point
  operations with the full payload took 242 ms; with only the 2 changed keys 218 ms; one operation on 256 points 4-5 ms;
  4 operations of 64 points 7 ms; `wait=False` 7 ms. The cost is the server applying the operations of a request one
  after another, about 1 ms each, whatever their size. `set_payload` with a subset of keys merges (verified on 100
  points).
* **Rehearsal of the staged Qdrant upgrade, 1.12.4 to 1.20.3** (9 hops, all lossless on up to 15M points): no speed-up
  for this write pattern (`set_payload` of the main set 273 ms before, 267 ms after), and scrolls up to 75% slower when
  warm. The 1.16.3 gnu tarball lacks RocksDB and cannot migrate (the `.deb`'s binary can). Payload storage grew by
  about 260-300 bytes a point after migration, and the API is down during it (estimated 5-15 minutes on the box).
* **Local simulation of preparing pages in parallel, with 50 ms scrolls:** 1.10 s, 0.64 s and 0.39 s of wall time for 1,
  2 and 4 builders. `reconcile` is GIL-bound (about 1 ms a page, 1.04 ms on one thread and 1.20 ms on four), so the gain
  is overlapped Qdrant and store waits, not CPU.

**Decision.** Two changes to `catchup.py`, neither a format change (`deploy/FORMAT` is untouched).

* **A kept point is written by the keys that differ, and the points that need the same keys are one operation.** A
  kept point's vector is right; its payload differs from the new one only by page-level keys (`text_hash`,
  `revision_id`, `disambiguation`), the same on every point of the page. So `reconcile` returns `KeepGroup`s, each the
  differing keys and the points to write them to (at most 1,024 per operation), and a window sends one
  `SetPayloadOperation` per group: about one per changed page instead of one per kept point. The counters still count
  points.
* **A legacy point stays legacy.** A point written by the first full run, before `embed_hash` existed, has none, and
  81% of the reference box's collection is such points (sampled 2026-12-03). Storing the hash on a kept point would
  make every update its own operation, which is the cost above, so a kept legacy point is written without it and goes on
  deriving it: `_made_from` accepts the old article's or the target's `text_hash` and derives the text from the old
  article either way. Moves and embeds still write the whole payload, `embed_hash` included. Verify (`_residue`)
  therefore requires `embed_hash` only on the points of `renamed` pages (a lost rewrite there shows as its absence).
* **Kept legacy points of a renamed page carry their `embed_hash`.** A rename leaves a passage's embedding text alone
  where the title is not part of it: `compose_indexed_text` drops the title from a passage whose heading equals it,
  ignoring case. That passage's point is kept, and on a legacy collection it has no hash, so a case-only rename of such
  a page refused the whole catch-up (found in review, reproduced). When a page's title differs from the applied
  snapshot's, `reconcile` writes the hash with the kept legacy point's update, so every point of a renamed page carries
  one by construction: one operation a point on those pages, which are rare. Rejected: exempting renamed pages' legacy
  points from the check, which would lose the way verify finds a lost rewrite on a renamed page.
* **Pages are prepared by four threads.** `_ReadAhead` prepares blocks of 64 pages (the scroll, the store reads,
  `reconcile`) on 4 threads, ahead of the window being assembled. A serial assembler packs the prepared pages into
  windows by the same two caps as before, and the commits stay strictly in window order (`_Commits`, unchanged), so the
  windows, their operations and the checkpoints are what one builder would make. At most 576 pages are prepared ahead,
  and they hold no vectors.

**Alternatives considered.**

* **Upgrade Qdrant to 1.20.3 for its Gridstore payload storage.** Rejected for speed: measured no gain for this write
  pattern (above), and it costs a nine-hop migration with the API down, a tarball that cannot migrate, more payload
  storage and slower warm scrolls. Deferred to a later maintenance job if it is wanted for another reason.
* **Skip the kept rewrites entirely and check per-passage hashes at query time.** Rejected: it changes search's
  integrity check and the hybrid fusion key (the `text_hash` checks in `search.py`), the larger risk, for no more gain
  than merging the operations. (The per-passage hash is the later change [D14](#d14) named.)
* **Merge only the points that already have `embed_hash`, with no rule change.** Rejected: 81% of the points are legacy,
  so it gains about 20% this month only.
* **More write concurrency.** Rejected: Qdrant applies the operations of a collection serially, and four concurrent
  callers measured no gain.
* **A process pool for `reconcile`.** Not built: threads overlap the waits, which is where the time is, and the
  pickling of pages would cost part of what a pool gains (reasoned, not measured). Revisit if a run shows the build
  stage CPU-bound.

**Consequences.**

* **[D14](#d14)'s statement that a finished catch-up equals a full run is amended.** It read: "a finished catch-up leaves
  exactly the points a full run over the new store would write". It now holds "except that a kept point written by an
  earlier full run keeps deriving its `embed_hash` instead of storing it".
* **A legacy point kept for an abandoned target is embedded again.** If the keyword index is rolled back to the applied
  snapshot mid-catch-up, or the page changes again, a legacy point already kept carries a `text_hash` that is neither
  the old article's nor the new target's, so it is no source and its passage is embedded again: a cost, never a wrong
  vector.
* **Accepted: a superseded target can leave a wrong vector that the next month keeps.** The earlier target kept a
  legacy point under the applied snapshot's title; the later target has the same text under another title and the same
  revision, so it embeds the passage over that point, and that write is lost after being acknowledged. Verify, which
  reads payloads only, accepts the point, and the next month derives its text under the new title and keeps a vector
  made under the old one. Before this change the earlier target wrote the point whole with the old title's
  `embed_hash`, so the old code missed it in verify as well but healed it a month later; now it persists. Accepted
  because it needs all four at once: a catch-up superseded before it finished, a page renamed only in the later target,
  a rename that made no revision (MediaWiki records one on every page move, and the revision check catches every real
  one), and a lost acknowledged write. The fix, if ever wanted, is storing the hash on every kept legacy point, which
  costs the per-point writes this decision exists to avoid.
* **`build` in the progress line changed meaning:** it is now the wall seconds the apply loop waited for the next
  window, not the busy time of one builder.
* **Not yet measured on the box:** the combined effect. The paused catch-up resumes on this code. *(Measured the next
  day: see [D17](#d17) and [OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up).)*

<a id="d17"></a>
## D17 - 2026-12-04 - Semantic search is ready when nothing significant is left to index; Qdrant keeps 28G outside builds; the optimizer gets 8 threads

**Context.** The resumed November to December catch-up ran on [D16](#d16)'s code (2026-12-03 23:11 to 2026-12-04
01:18): apply and verify took about 2 hours at 1,470-1,660 passages/s, paced now by the embedding cluster at about 240
passages/s embedded (its ceiling, measured in the 2026-12-01 load test). Then the collection stayed `yellow` for about 5
hours more (01:18 to about 06:20) while Qdrant **vacuumed**: it rewrites a segment with more than 20% deleted points and
rebuilds its HNSW graph, 34 to 77 minutes a segment, one at a time. Every point was already indexed, so a search would
have been fast, but [D15](#d15) paired the semantic index only at `green`, so semantic and hybrid search were off the
whole time for nothing. At the 6-hour wait limit the embed unit would also have restored Qdrant to 24G with its
anonymous memory at 17.5 GB, the condition of 2026-11-29 in which every search timed out. Three findings, one change
each.

* **Where the deleted points came from.** In Qdrant 1.12.4 a set-payload on a point in an optimized (non-appendable)
  segment is applied in place only if the payload touches no indexed field; otherwise the whole point, vector
  included, is copied to an appendable segment and the old one deleted (`segment_holder.rs`
  `apply_points_with_conditional_move`, v1.12.4 lines about 570-625; `segments_updater.rs` `set_payload`, about
  181-204). The catch-up's old full-payload keep updates included the indexed `page_id`, so about 6 million kept points
  in November and about 0.6 million at the start of this run were copied: the deleted points the vacuum then cleaned up.
  D16's keep updates send only the changed keys, never `page_id`, so they are applied in place.
* **What the optimizer's CPU budget does.** From Qdrant 1.12.4's source (cited in `deploy/qdrant.yaml`): an
  optimization job asks for `min(8, cores)` threads, the budget admits a job only if it gets at least half of that, and
  the permit is held for the whole job. So `optimizer_cpu_budget: 3` (sized for the 6 vCPUs the box had before
  2026-11-27; it has 24 cores now; *corrected 2026-12-30: it had no CPU limit then, and has been held to 6 cores
  since 2026-12-17, so a build of 8 threads now shares 6 cores and has not been measured so*) and a budget of 8 both admit **one job at a time across the node**, while one HNSW
  build got 3 threads and now gets 8. Measured locally (Qdrant 1.12.4, 800,000 1,024-dimension float16 points, one
  segment): 375 s down to 210 s (the HNSW phase about 325 s down to about 155 s, 2.1 times; a copy phase of about 50 s
  is single-threaded and fixed).

**Decision.** Three parts.

1. **Readiness is "nothing significant left to index".** `serving.py` pairs the semantic index when Qdrant reports
   `green`, or, when the collection is not green (`yellow`, `grey`), when the points in `plain` (unindexed) segments,
   read from `GET /telemetry?details_level=3`, are at most 50,000 (`_UNINDEXED_POINTS_LIMIT`). Qdrant's
   `indexing_threshold` of 20,000 KB is about 10,000 float16 1,024-dimension vectors, so small plain tails are normal at
   `green`; 50,000 allows about five of them, about 100 MB scanned a question. `red` unpairs. The reasons are "the
   semantic index is still being indexed (<n> passages not yet indexed); semantic and hybrid search come back when they
   are", and, for `red`, "Qdrant reports the semantic index <name> failed (status red); semantic and hybrid search come
   back when it recovers". The collection's `indexed_vectors_count` is not used: it counts points the vacuum has deleted
   but not yet removed (45,262,580 against 41,848,746 points on 2026-12-04). The fixture is recorded from the box
   (`tests/fixtures/qdrant/telemetry_semantic_green.json`).
2. **The memory borrow is inverted and the catch-up's wait is gone.** Qdrant's `MemoryMax` is **28G**. The build unit
   lowers it to 24G at runtime for its run and restores 28G on every stop; the build is the only job whose budget needs
   it (Qdrant 24 + build 5 + API 1.5 + maintenance 0.25 + system about 1.25 on 32 GB). The embed unit no longer touches
   the cap, and `catchup.wait_for_green` is deleted: the process exits when verify and settle are done and the lock is
   free. Semantic search gets about 4 GB more page cache all month.
3. **The optimizer's CPU budget goes from 3 to 8** (`deploy/qdrant.yaml`), so one HNSW build uses 8 threads; the
   node still runs one optimization job at a time, which is the memory guard for the lexical merges.

**Alternatives considered.**

* **Keep waiting for green.** Rejected: hours of needless semantic downtime every month, measured above.
* **Keep the embed-unit borrow, with a memory-aware restore.** Rejected: more moving parts (a restore that must read
  Qdrant's memory and decide) for no benefit once Qdrant can keep 28G outside builds.
* **Raise the CPU budget to 12, or to `0` (auto).** Rejected: 12 admits two jobs at once and auto three, which is the
  2026-10-17 kill (parallel lexical merges ran Qdrant out of memory).
* **Set `max_indexing_threads` per collection for 12 or more threads.** Rejected: poor scaling past 8 was measured, and
  Qdrant advises 8 to 16.
* **Wait for the optimizer to be idle, not for the plain points.** Rejected: that is `green`, with its hours.

**Consequences.**

* **Monthly churn should fall from about 19% to about 5% of the collection.** Predicted from the source above, to be
  measured on the January run (2027-01-02); until then it is a prediction.
* **[D15](#d15) is superseded in three parts:** the embed unit's borrow of 4G, the wait of up to 6 hours, and "pairs
  only when green". The rest of D15 stands.
* **[D9](#d9) is corrected:** `SEMANTIC_OPTIMIZATION_THREADS = 2` never ran two merges at once, because
  the budget (3, now 8) admits one job; the transient disk and heap figures for two merges are an upper bound that was
  never reached.
* **Accepted: the sum of the caps is 33 GB during an embed run** (Qdrant 28 + embed 2 + API 1.5 + maintenance 0.25 +
  system about 1.25) on a 32 GB box, as D15 accepted. The embed run's memory is small in practice and a cap is a limit,
  not a use; Qdrant's anonymous memory was about 17 GB.
* **A build that starts while an embed run holds the lock** lowers Qdrant to 24G for the seconds before it exits 1 and
  restores 28G. Harmless at about 17 GB of anonymous memory.
* **A runtime override left by D15's embed unit** on the box holds Qdrant at 24G until a reboot or the next build's
  restore. The operator sets 28G once after deploying ([OPERATIONS.md](OPERATIONS.md#the-qdrant-memory-cap)).
* **Deploying the budget needs a Qdrant restart** and an edit of the box's `/etc/wiki-mirror/qdrant.yaml`:
  `install.sh` never overwrites an edited config, and `--adopt-config` would replace `mirror.yaml` too
  ([OPERATIONS.md](OPERATIONS.md#changing-qdrants-configuration)).
* **Known wording gap:** `wiki-mirror status` still words a `yellow` collection as "building its search graph", even
  when search is on.

<a id="d18"></a>
## D18 - 2026-12-04 - Qdrant 1.12.6, because 1.12.4 loses deletes made during an optimization

**Context.** The graceful Qdrant restart of 2026-12-04 07:12 (to load D17's optimizer budget) changed the semantic
collection: one segment of 3,937,617 vectors went from 3,651,114 live points to 3,657,252 (+6,138), the newest segment,
of 2,118,111, went from 0 deleted to 2,367, and the exact count rose from the 41,848,746 the catch-up had verified at
01:18 to 41,852,517 (+3,771). Nothing had written to the collection since 01:12. Both keyword collections kept their
exact counts. The evidence and the investigation are summarised here; the source references are at tag v1.12.4.

* **The cause is a Qdrant 1.12.4 bug, fixed in 1.12.5.** Writes made to a segment while the optimizer rebuilds it are
  applied to the new segment as deletes carrying that segment's own version, which does not move it past its persisted
  version, so its flush returns early and the deletion marks stay in memory (`segment_optimizer.rs`, `entry.rs`
  `flush`, the immutable id tracker's buffered updates); the WAL had already been truncated past those operations. Any
  later restart, graceful or not, loses them. At load, the de-duplication of points found in two segments compares
  versions wrongly and can delete the newest copy. Qdrant 1.12.5 fixed both: "fix proxy segment not using correct point
  versions when propagating point deletes" (#5573) and "fix point deduplication on start potentially removing newest
  point version" (#5585), with four related fixes (#5527-#5531, #5543, #5553, #5557), all in its release notes.
* **Every write counts**: a delete, an upsert over an existing id, a move's source, and a payload update of a kept
  point all go through the proxy segment while its segment is optimized. The catch-up of 2026-12-03 wrote for hours
  while Qdrant vacuumed, which is the trigger. The restart at 23:11 the evening before very likely did the same and
  was repaired unseen by that run's verify of the listed pages, which is why its exact count matched at 01:18.
* **What the damaged points hold** (inferred from the source, with high confidence; the repair's dry run measures it):
  the lost deletes had also cleared the payload, durably, so a resurrected point has an empty payload, a `page_id`
  payload-index entry under its old page, and its old vector. Search never serves their text: a stale payload or a
  page the store lacks is dropped by the `text_hash` and store checks, and an empty or partial payload is dropped too
  (review found on 2026-12-04 that it raised, a 500 for the whole query, until `search._hit_of` was added; one warning
  per query counts them). But 2,367 passages whose current copy was deleted at load are missing from semantic results,
  and the 3,771 extra points break the next catch-up's base count, whose only way out was `embed --full`.

**Decision.**

* **Qdrant 1.12.6** (`QDRANT_VERSION` in `deploy/install.sh`, sha256 `38f12b8f...cdcd`, downloaded twice on 2026-12-04):
  the last patch of 1.12, so the same storage format and the same client (`qdrant-client` 1.12.x); its own notes add
  `fsync` on flushes and atomic writes of quantization and mmap metadata (#5627-#5629). The 1.12.4 -> 1.12.6 hop was
  rehearsed losslessly on 2026-12-03 (counts, aliases, payloads, vectors, both kinds of search). The installer leaves
  another version in place, so the box is moved by hand.
* **Upgrade before repairing**: a repair on 1.12.4 writes while the optimizer runs and would be exposed to the same
  bug at the next restart. The restart for the upgrade is safe from it: the segments the vacuum built after the writes
  stopped carry no lost marks, and the damaged segment was read back from disk at the 07:12 restart.
* **`wiki-mirror embed-now --repair`** sweeps the whole semantic collection by point id (the change list was deleted
  when the catch-up completed, and a resurrected point cannot be found through its payload), derives each point's page
  from its id, deletes what should not exist and rewrites what is not provably right, then requires the exact count
  again ([OPERATIONS.md](OPERATIONS.md)).
* **The maintenance job compares exact counts with the states** after a Qdrant restart and every few hours, and health
  is `degraded` on a mismatch, so a drift shows within the day and not at the next month's catch-up.

**Alternatives considered.**

* **The full staged upgrade to 1.20.3 now.** Rejected for now: nine hops, a storage migration with the API down, and
  no speed gain measured (D16); 1.12.6 removes this bug with one restart.
* **Restart only after a vacuum to `deleted_threshold` 0.01 has rebuilt every segment** (the investigation's rule for
  staying on 1.12.4). Rejected: hours of optimizer time before every restart, an operator rule no one follows at 23:00
  with a service down.
* **`embed --full`.** Rejected: three days of embedding to fix about 6,000 points.

**Consequences.**

* **The installer's pin moves**, and boxes on 1.12.4 are told so (`install_qdrant` warns about another version).
* **Until a box is on 1.12.6**, do not restart Qdrant after a write run without running `embed-now --repair --dry-run`
  afterwards.
* **The repair rewrites the damaged points** with the current vectors; its cost is a read of every point's payload.

<a id="d19"></a>
## D19 - 2026-12-29 - The reader signs a browser in with a cookie that holds a client key

**Context.** The reader ([ROADMAP.md](ROADMAP.md#the-reader)) puts pages for a person's browser under `/reader/`,
served by the API process. Until now every route required `Authorization: Bearer <key>`, checked by one ASGI
middleware (`_Guard` in `api.py`), and a browser cannot send that header when a person clicks a link. The service
is plain HTTP on a LAN, the serving process writes nothing ([CLAUDE.md](../CLAUDE.md), constraint 6), and keys are
random 64-character strings stored as hashes and compared in constant time. This is a change to who the guard lets
in, so it was built at the top coder tier and reviewed independently before merging; the review found nothing
exploitable and its defects are closed in this change.

**Decision.**

* **The cookie holds the client key itself** (`wm_reader`, percent-encoded, `HttpOnly`, `SameSite=Lax`,
  `Path=/reader`, 30 days, `Secure` only when the request came over https). The guard checks it with the same
  `ClientKeys.authenticate` as a bearer token, so revoking the key signs the browser out within seconds (the
  clients file is re-read every five), there is no session store to write and no server secret to manage.
* **The cookie counts on `/reader` paths only.** It is never read for `/v1/...` or `/mcp`, and not at all when
  the app is served under a root path, where a `/reader/...` path could route elsewhere.
* **Three things need no key:** the sign-in page, sign-out, and the files under `/reader/static/`, which are
  served by exact name from a fixed set. A `GET` or `HEAD` of any other reader path without a key is sent to
  sign in (303) with a `next` that is accepted only when it is a location inside the reader; any other method
  gets the JSON 401.
* **The primary key cannot sign a browser in.** It cannot be revoked with `wiki-mirror key revoke` and every
  agent's configuration holds it, so it does not belong in a browser's cookie jar: a correct primary key is
  refused at sign-in (403) and a cookie holding it counts as signed out. The operator issues a key for the reader
  (`wiki-mirror key add reader`). As a bearer token the primary key works everywhere, as before.
* **A form post from another site is refused before any key is looked at** (403 `forbidden`): any method other
  than `GET` or `HEAD` on a reader path whose `Origin` names another host. This stops another page from posting
  its own valid key over a person's session, and from changing preferences or signing them out.
* **Every reader page forbids scripts and inline styles** by `Content-Security-Policy`, is never cached, and is
  built from autoescaped templates, so Wikipedia's text cannot run in the signed-in browser.

**Alternatives considered.**

* **A signed session token in the cookie.** Rejected: the key would not sit in the browser, but the box would
  gain a secret to generate, store and rotate, revoking a key would no longer end its sessions, and the
  token would still cross the LAN in clear.
* **`SameSite=Strict`**, the first choice. Rejected in review: a link to the reader from any other site or
  application then shows the sign-in form to someone who is signed in. `Lax` still withholds the cookie from
  cross-site posts, and the `Origin` rule covers what `SameSite` does not.
* **HTTP Basic authentication.** Rejected: the browser would send the key to every path on the host, there is
  no sign-out, and the prompt cannot say which key to use.
* **No sign-in on the LAN.** Rejected: the reader calls the same search as the API, including the embedding
  server, and the API's rule is that nothing answers without a key.

**Consequences.**

* **The operator makes one key**, `wiki-mirror key add reader`, before the reader can be used, and can revoke
  it alone.
* **Accepted: the cookie is a full client key.** If it is stolen it also works as a bearer token on `/v1` and
  `/mcp`; `Path=/reader` limits where a browser sends it, not what it can do. It crosses the LAN in clear, as
  bearer keys already do.
* **Accepted: browsers do not scope cookies by port.** Another web service on the same hostname would be sent
  the cookie on its own `/reader` paths, and could set shadowing cookies; the guard tries up to four values so a
  stray one does not lock the reader, and the box runs no other web service.
* **Reader `GET` routes must stay free of side effects.** With `Lax`, a link on another site sends the cookie
  on a `GET`. Phase 3's plan to hand an article's images to a fetcher when the article is viewed has to be
  designed with that in mind.
* **A reverse proxy that rewrites `Host`** would have every reader form post refused; none is in use.
* **What the tests ran on:** the pinned set the box runs (fastapi 0.142.2, starlette 1.7.0 and the rest of
  `deploy/constraints.txt`) and, before that, the newer versions the workstation had drifted to (0.148.0,
  1.9.0); 3,334 tests passed on both. The interpreter was Python 3.14 both times; the box runs 3.13, which no
  run covered.

<a id="d20"></a>
## D20 - 2026-12-29 - The reader searches automatically, and says when it could only use keywords

**Context.** The reader's first version made a person pick a search mode: radio buttons on the home page, a tab per
mode on the results page, and two buttons ("Go" for an exact title, "Search" for results). The maintainer asked for a
search that just works: one box, and the reader runs the best search it can. Two rules stand in the way of doing
that naively. [D10](#d10) says a `semantic` or `hybrid` search that cannot be served is an error, never keyword
results under another mode's name, and [CLAUDE.md](../CLAUDE.md) counts a silent fallback as a defect. And hybrid is
not the API's default yet, because its fusion weights are untuned: on the evaluation sample equal-weight fusion's
hit@1 (0.713) trailed dense alone (0.823) with hard negatives ([ROADMAP.md](ROADMAP.md#w2-the-semantic-build), items
5 and 6).

**Decision.**

* **The reader has a fourth choice, `auto`, and it is the default.** It exists in the reader only
  (`reader.prefs.READER_MODES`); `SEARCH_MODES`, the HTTP API and the MCP tools are unchanged, and their default
  stays `lexical`.
* **Automatic runs `hybrid`, and falls back to `lexical` in the same request when hybrid cannot be served.** The
  results page then says so in one line with the reason (`Keyword results only. Search by meaning is unavailable
  right now: ...`), and answers 200. The fallback is announced, never silent: a person sees which search answered.
* **A mode asked for by name keeps D10's rule.** `lexical`, `semantic` or `hybrid` from the settings page or a
  `mode=` parameter behaves as before: unavailable means the reason, no results and 503, with a link to search
  automatically instead.
* **One button.** An exact title or redirect opens its article, anything else lists results. The mode radios and
  tabs are gone; the search lab still compares the three modes side by side, and the settings page still lets a
  browser fix one.
* **No guessing from the wording of the question.** Automatic does not sort questions from names to pick a mode:
  hybrid already ranks an exact title match first, and such a rule would be a guess nobody has measured.

**Alternatives considered.**

* **Make hybrid the reader's default and keep the error.** Rejected: for hours after every monthly swap, until the
  catch-up finishes and Qdrant has indexed it ([D15](#d15), [D17](#d17)), every search would show an error to
  someone who chose nothing.
* **Fall back for the API and MCP too.** Rejected: an agent cannot read a line of text above the results, and a
  caller that asked for `hybrid` must be able to trust that it got it.
* **Wait for the fusion-weight check.** Not chosen: the check decides what the best search is, not whether a
  person should have to choose. Because the reader promises only "automatic", what runs behind it can change with
  that result and nothing a person sees changes.

**Consequences.**

* **Automatic is only as good as untuned hybrid until the fusion-weight check is run.** That check now decides
  two things: the API's default and what automatic runs.
* **Every reader search embeds the question** on the embedding server when the semantic index is usable, where
  before only a search in `semantic` or `hybrid` did. It is the API user's one permitted connection
  ([D10](#d10)); no new egress.
* **A reader search takes about half a second instead of about 27 ms** when hybrid answers. When the embedding
  server is down, the first searches wait for its timeout before falling back; the query embedder's breaker then
  opens and they fall back at once, apart from the trial call it lets through after each pause.
* **On a box with no semantic index, every automatic search carries the "keyword results only" line.** Accepted:
  it is true, and it is quiet.
* **Full results for a phrase that is also a title** are no longer one click away: the search opens the article.
  The search lab lists results for any phrase.
* **The log** names the mode that answered (`used`) and counts fallbacks (`reader_search_fallback`, with the
  kind of failure), never the question.

<a id="d21"></a>
## D21 - 2026-12-29 - The reader shows the real article, from a pages file of cleaned HTML

**Context.** The reader's first phase rebuilt each page from the stored plain text, in which tables and infoboxes
are flattened and links and references are gone, so no page could look like Wikipedia
([ROADMAP.md](ROADMAP.md#phase-2-real-pages)). The Enterprise records carry each article's full HTML, and their
chunks stay on the NAS for the two newest snapshots. That HTML can be edited by anyone and is served to a
signed-in browser, so whatever keeps it is security code; and it must not change the article store's schema,
because that would change `deploy/FORMAT`, hold the nightly update and need a rebuild
([DESIGN.md §12.7](DESIGN.md#127-what-forces-a-full-rebuild)).

Measured on the box on 2026-12-29, read-only, over one chunk of the served snapshot (18,159 articles of chunk 200
of 2026-12-01): the HTML averages 84 KB an article, of which Parsoid's `data-mw` is 14% and template `<style>`
blocks 18%; roughly cleaned and compressed with zstd level 9 it is about 8.1 KB an article, so about 60 GB for the
7.27M articles; an article uses about 10 images (median 6); the chunk took 131 s on one core, which is about 3
hours for the snapshot with five workers. The estimate was made with a rough cleaner, not the one that was built;
the first real pass gives the true figures.

**The first pass, 2026-12-30** (added after the decision; the figures below are corrected to it). It ran on the
box over the whole snapshot of 2026-12-01, from 2026-12-29 20:44 to 2026-12-30 01:25 CST: 4 h 41 min with five
workers and 23 h 39 min of CPU (about 11.7 ms an article), 7,272,064 pages, and a pages file of 51.0 GB (7.0 KB a
page). So the size was estimated 18% too high and the time 36% too low: the cleaner that was built costs about
190 s of CPU a chunk, not the rough one's 131 s. The pass is limited by CPU. Its five workers ran at 100%
throughout, on a box held to 6 cores since 2026-12-17 (this line first said 24 cores; the limit of 6 was already
in force); the processes held about 0.5 GB, and the unit's 4G cap filled with file
cache only. No restart and no out-of-memory event. The file holds 1,807 more pages than the article store has
articles; why has not been traced, and they are never shown, because a page is served only for an article the
store holds.

**Decision.**

* **A pages file per snapshot**, `articles/<identifier>_<yyyymmdd>.pages`: a SQLite file with its own schema
  version, one zstd-compressed row per article (`pagestore.py`). The article store stays at schema 2 and
  `deploy/FORMAT` does not change. It is written as `.pages.building` and renamed only when every chunk is in, so
  the reader never opens half a file; it is kept and deleted with its snapshot's article store.
* **The cleaner is an allow-list that writes its own output** (`pagehtml.py`). It walks the parsed record and
  writes each permitted element, attribute and address itself; it never serialises the parser's tree and never
  filters a string, so what it does not know it cannot pass on. Scripts, forms, embedded objects, event
  attributes, `data-mw`, template style blocks and every `style` attribute are dropped; the one thing kept from a
  style is a text alignment, as a class. Class names come from a fixed list that the reader's stylesheet covers.
* **Links are rewritten when the page is cleaned.** A link to an article becomes `/reader/wiki/<Title>`; a link
  to a page that does not exist becomes plain text; a link to another namespace or to a file page goes to
  Wikipedia; an external link keeps its address and opens with no referrer.
* **Each row records the cleaner's version, and the reader refuses older ones**
  (`pagehtml.MIN_SERVED_CLEANER_VERSION`). A flaw found in the cleaner later is closed by raising that number in
  the same commit as the fix: every page cleaned before it falls back to the text view at the next nightly
  update, until a pass has cleaned it again.
* **The page is the one value a reader template is given as markup.** Everything else is still autoescaped. The
  page view keeps the policy of every reader page (no script, no inline style) as a second line, and the page
  sits in a container that clips whatever it draws.
* **A page is shown only when it is the revision the stored text is.** Otherwise, and when the snapshot has no
  pages file, the reader shows the text view with a line saying why. A link switches between the two views.
* **The pass is a stage of its own**, `python -m wiki_mirror pages`, run by `wiki-mirror-pages.service`
  (`pagebuild.py`): resumable with a checkpoint per chunk, under the build lock, for the newest snapshot that has
  a finished keyword index. It keeps its own state (`state/pages.json`) and never writes the build state, so a
  failed pass leaves search and health as they were.
* **The pass has no network and no credentials.** It parses all of Wikipedia as the build user, the identity the
  firewall lets reach the internet, so its unit runs in an empty network namespace, may open only Unix sockets,
  and cannot see the two credential files.
* **The update path gains one step, and only on a box that asked for it.** The order each month is build,
  catch-up, pages: the catch-up first so that semantic search is back as early as before. The catch-up's unit
  starts the pages unit when it ends in success or in a refusal, and only if `state/pages.json` exists. The first
  pass is the operator's (`wiki-mirror pages-now`), so a box that only takes the nightly update never spends the
  hours and the disk unasked.

**Alternatives considered.**

* **A column in the article store.** Rejected: a schema change, so a `FORMAT` change, a held update and a
  rebuild; and a failed pages pass would then be a failed build.
* **Keep the raw HTML and clean it on each view.** Rejected: 84 KB an article is ten times the disk, and the
  parser of untrusted HTML would run inside the process that holds the keys and answers every agent.
* **A sanitizer library.** Rejected: a new dependency (the set is pinned, constraint 9) that would still need
  the link, class and image rewriting written around it.
* **Pass `style` attributes through a property allow-list.** Rejected for now: inline styles are where
  positioning and overlays come from, the reader's policy forbids them anyway, and classes cover what the common
  templates need. The cost is in the consequences.
* **Clean in the build's parse stage, in the same pass.** Not yet: it would put the cleaner in the path of the
  monthly build before it has run once over the whole snapshot. It is the natural next step and saves a second
  read of the chunks ([ROADMAP.md](ROADMAP.md#phase-2-real-pages)).
* **Start the pass after every build from the first update on.** Rejected: hours of work and tens of gigabytes
  on every box, for a reader some boxes never open.

**Consequences.**

* **About 51 GB of local disk per snapshot (measured; estimated at 60), and two snapshots are normally kept**:
  the served one and the one before it, whose article store a build's prune keeps too, so about 100 GB from the
  second month on, and a third file while the semantic index still needs an older store ([D13](#d13)). The pass
  refuses to start without room for the file it is about to write.
* **Each month the reader shows the text view from the alias swap until the pass ends**: the catch-up's hours
  plus about five (4 h 41 min measured with five workers; estimated at three). The page says why.
* **The pass holds the build lock for about five hours.** The nightly update defers meanwhile, and
  `build-now` and `embed-now` refuse with the reason.
* **Accepted: a nightly update can take the lock between the catch-up and the pass.** The catch-up releases
  the build lock as it exits and its unit then starts the pass; an update that begins in that instant makes the
  pass fail on the lock, and nothing retries it. `wiki-mirror status` shows the failed pass and
  `wiki-mirror pages-now` starts it.
* **A catch-up that uses up its retries starts no pages pass that month.** The reader keeps the text view and
  says so; `wiki-mirror pages-now` starts it by hand.
* **Accepted: what needs an inline style is lost.** Markers on location maps lose their positions, coloured
  table cells lose their colour, and a few templates lay out plainly.
* **Mathematics is shown from the record's MathML**; the fallback images are dropped.
* **Cleaning twice is not the same as cleaning once**, so a stored page is never cleaned again; a new cleaner
  version means a new pass.
* **A security change, built and reviewed as one.** Top coder tier, then an independent review, which found no
  script execution, no injection and no way out of the page's container, and two misuses of what the allow-list
  let through: a MathML attribute that could enlarge a link over the reader's own header, and markup that a
  browser expands into over a million elements. Both are closed in this change, each with a second line.

<a id="d22"></a>
## D22 - 2026-12-29 - Images: the browser loads them from Wikimedia, a fetcher keeps copies of the ones viewed

**Context.** The pages of [D21](#d21) name about ten images each, and the mirror holds none. A bulk copy is not
possible ([ROADMAP.md](ROADMAP.md#phase-3-images-cached-as-articles-are-visited): no media dump since 2013, and
Wikimedia's media servers allow a robot two connections and about one request a second), and only a tiny share
of the mirror is ever read. Two rules shape any design: the API user opens one outbound connection and writes
nothing to the data ([CLAUDE.md](../CLAUDE.md), constraint 6), and a reader `GET` must have no side effect
another site can cause ([D19](#d19)).

Checked on 2026-12-29: thumbnails are served from `upload.wikimedia.org` and `thumb.wikimedia.org`; only the
standard widths are answered (the 220-pixel address in a record answers 400); the addresses in the December
records carry a tracking query string; the media server sends an `ETag` and answers a request that quotes it
with 304.

**Decision.**

* **One grammar for image addresses** (`mediaurl.py`). The cleaner turns each Wikimedia image address into a
  local one, `/reader/media/<upload|thumb>/<commons|en>/<path>`, snapped up to a standard width and without its
  query string. Anything the grammar does not accept is not an image on the page. The same code turns a local
  address back into the one Wikimedia address it stands for, so no part of the system holds a free-form URL.
* **The image route answers from the box's copy, or redirects the browser to Wikimedia** (302). The serving
  process never fetches an image. A cached file is sent with `nosniff`, a sandboxing policy of its own and one
  of four image types fixed by its name; SVG originals are never served from the box.
* **Only the page view loads from Wikimedia.** That one view, and only when the browser's images setting is
  "on", carries a policy that adds the two Wikimedia hosts to `img-src`. Every other reader page keeps the strict
  policy. The redirect sends only the reader's origin as referrer, never the article's address.
* **A per-browser setting:** local copies and Wikimedia (the default), local copies only, or no images.
* **A fetcher keeps copies of what was viewed** (`mediacache.py`, `wiki-mirror-media.service`). The API tells it
  over a local Unix datagram socket which image a browser just asked for; it downloads at most one a second on
  one connection, never follows a redirect, stores at most 20 MiB a file, keeps the cache under `media_cache_gb`
  (20 by default) by dropping the images viewed longest ago, and checks a copy again by `ETag` when it is viewed
  30 days or more after its last check.
* **The fetcher is its own Unix user, and the firewall gives it one destination.** `wikimirror-media` may open
  TCP 443 to Wikimedia's public IPv4 networks and nothing else. The list is the seven prefixes Wikimedia
  publishes, less the half of one that holds Wikimedia Cloud Services, where anyone with an account can run a
  server. On loopback it may reach nothing but DNS, so it cannot talk to Qdrant, which has no authentication, or
  to the API's port. The API's own egress is unchanged: a datagram on a local socket is not an outbound
  connection, and the API writes nothing under the cache.
* **Off until the operator gives a contact address.** Wikimedia asks robots for one in the User-Agent;
  `media_contact` in `mirror.yaml` holds it, on the box only. Without it the fetcher exits at once, pages still
  show their images from Wikimedia, and nothing is saved.
* **The fetcher is told only by an image load, never by a navigation.** The sign-in cookie is `SameSite=Lax`, so
  another site's image tag or script reaches the route without it; the one cross-site request that carries it is
  a followed link, which every browser sends with `Accept: text/html`, and such a request tells the fetcher
  nothing.
* **Non-free images are cached like the rest**, by the maintainer's decision. About 829,000 files hosted on
  English Wikipedia itself are used there under fair use; the box keeps a copy of the ones on pages that were
  read, on a private LAN, for the people who read them.
* **Statistics, not a history.** The settings page shows counts (articles viewed, images served from the box and
  from Wikimedia, downloaded, re-checked, removed, the cache against its cap, the queue, failures, the last
  throttle). No name, address or title is logged or counted. The cache is the only trace of what was read: its
  files, and a private index of image names with the time each was last viewed, readable by the fetcher's user
  alone.

**Alternatives considered.**

* **The API fetches and caches the image itself** (a caching proxy). Rejected: it gives the process that holds
  the keys a connection to the internet and write access to data, the two things constraint 6 denies it.
* **Point the page's images straight at Wikimedia.** Rejected: the box could never serve its own copy without
  rewriting stored pages, and the record's addresses ask for widths Wikimedia no longer answers.
* **Fetch an article's images when the article is opened.** Rejected: the article page is a `GET` that a link
  on any site can trigger. Telling the fetcher per image, from the image request, meets D19's rule by design.
* **A bulk image mirror.** Rejected: weeks of rate-limited downloading for images nobody will see.
* **A group of its own for the fetcher.** Rejected for now: it shares the group `wikimirror`, as the build user
  does, so the API can read the cache through the group. The cost is in the consequences.
* **Always load non-free images from Wikimedia.** Offered and declined by the maintainer.

**Consequences.**

* **With images on, Wikimedia sees the reading device's address** and which images it loads, and the box's
  origin as referrer. "Local copies only" and "No images" send nothing.
* **A first view is illustrated by Wikimedia, later views by the box.** A changed image is shown stale once
  after its 30 days; an image deleted upstream is removed at its next check.
* **Accepted: a link from another site to an article is a view.** The page it opens loads its images, and those
  are cached. The effect is bounded by the cache's cap and the fetcher's pace, and names only Wikimedia images.
  A prerender hint on another site does the same without a click in Chrome, as far as the count of articles
  viewed; it loads no image.
* **Accepted: a page of the same site** (another port of this host, or a sibling host under the same domain)
  sends the cookie with its image requests and could cause downloads into the same bounded cache. The box runs
  no other web service ([D19](#d19)).
* **The fetcher shares the group, and its unit hides what it does not need.** The group lets the API read the
  cache. It would also let the fetcher's user read the article data and the key hashes, and take the build lock,
  which a read-only handle is enough for: a compromised fetcher could then have deferred every nightly update
  and failed every build. So the unit makes the state directory and the article stores inaccessible to it, and
  gives it a view of the settings directory that holds the settings file and nothing else: not the key hashes,
  and not the directory whose lock `wiki-mirror key` takes. The settings file holds no secret, and the fetcher
  holds no key.
* **The API trusts nothing the fetcher wrote.** A cached file is opened without following a link, must be a
  regular file with one name and owned by the cache directory's owner, and is sent with a fixed image type,
  `nosniff` and a sandboxing policy; the statistics file is read with every type checked. A cached image is
  revalidated on every view (`no-cache`), so a refreshed copy shows at once and the fetcher learns of every
  view.
* **The prefix list is a tripwire.** If Wikimedia moves, images stop being saved, the fetcher's failures and
  the firewall's refusal counter rise, and pages still show their images from Wikimedia.
* **Accepted: the list is Wikimedia's public address space, not only its media servers.** A compromised
  fetcher could reach whatever else Wikimedia serves on port 443 from those networks. Wikimedia publishes no
  narrower list that would stay true.
* **The nightly update restarts the fetcher** after it replaces the code, and again after a rollback, so the
  fetcher never runs code the checkout no longer holds. A fetcher that does not come back is logged and does not
  fail the update or roll the API back: search does not depend on it.
* **A box that took this change by the nightly update has no fetcher until its operator re-runs
  `install.sh`**, which creates the user, the cache directory and the firewall rule. Until then the unit is
  skipped and images come from Wikimedia.
* **The settings page's "last report" is not a heartbeat.** A fetcher that hangs shows its last numbers.
* **A security change**: a new identity with internet egress, a firewall rule, a new policy on one page and a
  route that serves files another user wrote. Top coder tier and an independent review, which found no way to
  redirect outside Wikimedia, to make the fetcher contact another host, or to load a firewall naming a missing
  user. What it did find assumed a fetcher already compromised (the build lock, one string in the statistics
  file that broke the settings page, a race in the check of a cached file) or was a plain bug (a refreshed image
  not shown for a day); all are closed in this change. The installer's coder found the two firewall gaps above
  (the Cloud Services half-prefix and Qdrant on loopback) before the review did.
* **On the box since 2026-12-30** (this point replaces "not run on the box", which was true when the decision
  was made). The installer created the user and the cache directory and loaded the
  firewall. systemd 252 in the LXC loaded both new units: the pages pass ran to its end under its sandbox
  ([D21](#d21)), and the fetcher's unit started, read its configuration through its private view of
  `/etc/wiki-mirror`, and stopped because no contact was set. As the fetcher's user, a connection to Qdrant on
  loopback and one to a host outside the set were refused, and one to `upload.wikimedia.org` on 443 was
  accepted. **The fetcher first fetched from Wikimedia the same day**, once the operator had set a contact: an
  image asked for through the reader was redirected to Wikimedia (302), and the same request eight seconds later
  was answered from the box's copy (200, `image/jpeg`, 23,265 bytes). In its first four minutes it saved 20 files
  (1.4 MB) with no failure, no rejected file, no throttling and no restart, and the firewall's refusal counters
  did not move. The re-check after 30 days, the deletion at the cap and the pause after a 429 or 503 have run
  only in the tests. The suite runs on a workstation's Python 3.14 and in CI on 3.13, the box's version.

<a id="d23"></a>
## D23 - 2026-12-30 - The keyword rollback copy is deleted 48 hours after a swap

**Decision.** The maintenance job deletes the keyword collections older than the one serving once the new one has
served for 48 hours (`index.delete_rollback_copies`, called by `maintain`). The maintainer set the 48 hours. This
amends one consequence of [D11](#d11): the rollback copy no longer lives until the next build. D11's cleanup at the
start of a build is unchanged.

The job acts only when all of this holds:

* `state/build.json` has said `serving`, for the snapshot the alias's collection was born from, for 48 hours;
* this run found that collection neither `red` nor `unknown`, the API can serve it, and an exact count of it that is
  not due again equals what its state promises (the job's existing counts; none is taken for this);
* the build lock is free. The job then holds it over a fresh read of the state and the delete, about half a minute
  once a month, so that no index run can be building one of the older collections meanwhile. A build that starts then
  exits 1 and systemd retries it an hour later.

It keeps D11's guards: only names this code creates, never the alias's target, and nothing when the alias is missing
or its target is not servable. The alias is read again before each delete. It deletes only collections born before the
serving one, because a later-born one is the half-built work of a failed build, which the retry resumes. Every doubt
keeps the collection; damage to the serving one, and a serving one the API cannot serve, are problems in the
maintenance record. The article store, pages file and index state of the deleted collection's snapshot stay until the
next swap prunes them.

**A fix that came with it.** A build that creates a collection now removes the index state left under its name first.
Without that, a snapshot indexed again after its collection was deleted, and killed before the first checkpoint, was
resumed from the old `complete` state and swapped in with no points. The deletion here leaves such a state behind
every month.

**Reasoning.** A loaded keyword collection holds its sparse index in Qdrant's pinned memory. Under a fixed cap that
memory is taken from the page cache, and the semantic index is served from that cache. The copy was loaded for all but
a few days of every month.

**Measured** on the reference box on 2026-12-30 ([BENCHMARKS.md](BENCHMARKS.md#semantic-and-hybrid-search)):

| | With the rollback copy loaded | After it was deleted by hand and Qdrant restarted |
|---|---|---|
| Qdrant's anonymous memory, under a 28 GiB cap | 14.0 GiB | 8.0 GiB |
| Qdrant's file cache | 13.7 GiB | grew to 17.6 GiB |
| Swap in use | 1 GiB | none |
| Semantic search, one at a time, median | 2.76 s (0.35 a second, n=96) | 272 ms (n=19) |
| Semantic search, the same question again | 2.35 s | 65 ms (n=19) |
| Semantic search, four in flight | not measured | 22.8 a second (n=60, none failed) |

The same restart raised Qdrant's search threads from 2 to 8, which confounds the keyword figures. It does not explain
the semantic ones: Qdrant used about one core during the semantic runs. **Not measured:** whether Qdrant gives a
deleted collection's memory back without a restart. The job does not restart it.

**Alternatives considered.**

* **Keep it until the next build.** Rejected: the memory cost above, about 29 days of every month.
* **Delete it at the swap.** Rejected: no way back at all in the hours after a swap, when a bad index is most likely
  to be noticed.
* **A config setting for the hours.** Rejected: this is a decision, not a knob.

**Consequences.**

* **Accepted:** for 48 hours after a swap the way back from a bad keyword index is to point the alias at the older
  collection ([OPERATIONS.md](OPERATIONS.md#going-back-to-the-previous-keyword-index)). After that it is a new build:
  the next monthly one, or `wiki-mirror build-now`. `build-now` builds a new collection when Enterprise has a newer
  snapshot; for the snapshot already serving it keeps the finished collection as it is, so building that one again
  means deleting the collection first, with keyword search down until the build ends.
* **The 48 hours are not counted from when the alias last moved.** They run from the index stage's last `serving`
  write. Point the alias back by hand at hour 47, stay there ten days, point it forward again, and the next run deletes
  the older collection within 15 minutes. What starts the hours again is the index stage run on the serving snapshot.
* **The deletion can come later than 48 hours.** It waits for the build lock, which the semantic catch-up after a
  build and the pages pass hold, and for a count of the serving collection that is not due again. The other way
  round, a catch-up or a pages pass started in the half minute the job holds the lock exits 1 and, unlike a build, is
  not retried by a timer: start it again.
* **Accepted, as in D11:** whether the alias's target is servable is judged by the build user. An API that cannot
  follow the alias for a reason of its own still answers from the older collection and would lose it. Health reads
  `degraded` then, and that needs an answer within the 48 hours.
* **A new action in the maintenance record**, `deleted_rollback_copy`. The record's schema number does not move: a
  reader that does not know the action reads the whole record as absent, which is what another number would do.
* **Built and tested off the box.** The job has not deleted a collection there.
