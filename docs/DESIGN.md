# Design: a local, searchable, regularly synced English Wikipedia

What is built and what is next: [ROADMAP.md](ROADMAP.md#where-it-is-now). [DECISIONS.md](DECISIONS.md) logs the
decisions with their dates.

This is the design document: why it is built the way it is, with the measurements behind each choice.
[ARCHITECTURE.md](ARCHITECTURE.md), [API.md](API.md), [MCP.md](MCP.md) and [OPERATIONS.md](OPERATIONS.md) describe
what the code does today. Where this text and the code disagree, the code wins.

---

## 1. Purpose

AI agents and applications that use Wikipedia live run into its API rate limits, its policies for automated
clients, and network latency, and a loop that fetches pages hammers a volunteer-run service. This project holds
the whole of English Wikipedia locally and answers searches and article reads from local disk.

What that demands:

| Goal | Requirement |
|---|---|
| Broad knowledge across many topics | All English articles, searchable by keyword and, later, by meaning |
| Reasonably current | A refresh every month (the free source's cadence), cheap enough to run unattended |
| Not hammering Wikipedia | One bulk download per month from Wikimedia's own data service; every lookup answered locally |
| As fast and as often as a client likes | The text is on local disk; no external rate limit applies |
| Usable by any agent | An MCP server and a plain HTTP API, with a key per client |
| Citable | Every reply names its snapshot date and a permanent link to the exact revision |
| Efficient on disk and RAM | Compressed text, compact vectors, rebuildable data kept out of backups |

## 2. What Wikimedia publishes (checked 2026-10-16)

| Source | What it is | Size | Cadence | Notes |
|---|---|---|---|---|
| Wikitext dump (`pages-articles-multistream.xml.bz2`) | Every article's source markup | about 26 GB compressed | Twice a month (1st, 20th) | No account. Templates (infoboxes, units, maths) arrive unexpanded; turning them into clean text is the hard part |
| Daily adds-changes (`other/incr/enwiki/`) | Revisions of new and changed pages | Small | Daily | Wikitext; could keep a mirror fresher between dumps |
| Wikimedia Enterprise Snapshot API | Every article as rendered HTML (plus wikitext), NDJSON in `.tar.gz` | **151 GB** (435 chunks, measured 2026-10-16) | **Monthly on the free tier** (the 1st, 00:00 UTC); weekly or daily paid | Needs a free Enterprise account. Free tier: 30 full-snapshot and 1,500 chunk downloads a month. The public HTML mirror on dumps.wikimedia.org stopped on 2025-03-24 |
| Kiwix ZIM | Packaged offline Wikipedia with its own search | nopic 49 GB, with images 119 GB | About quarterly | Easiest to stand up; too stale for "regularly synced" |

**Choice: the Enterprise HTML snapshot**, with the wikitext dump as the fallback. Rendered HTML has the templates
already expanded (infobox values, converted units, maths alt text, reference text), so its plain text is what a
reader sees. The wikitext route needs a template expander and still loses infobox and maths content. The cost is a
free account and one secret.

## 3. Scale

- **Articles:** about 7 million in namespace 0, of which about 0.3 million are disambiguation pages. Redirects are
  kept as title aliases, not documents. Measured on the 2026-10-01 snapshot: 7,245,149 articles, 30.0 billion
  characters of plain text.
- **Passages:** the chunker (512 tokens, 50-token overlap) splits on every heading, and most Wikipedia sections are
  short, so the average passage is about 720 characters and the index holds **41,590,915 passages**: three times
  the 13M first estimated from a 2,000-character assumption.
- **Embedding rate:** measured in section 12.5. The whole snapshot embeds in about two days.
- **Each monthly refresh:** an estimated 10-20% of articles get a new revision in a month, many of them bot edits
  that leave the plain text unchanged; measured October to November 2026 (D14): 12.25% of the articles changed
  their text, carrying 22% of the characters.

## 4. Where it lives: a dedicated container

A separate LXC on a Proxmox host (hostname `wikipedia-mirror`) so that:

- **Egress is confined.** It is the only machine that downloads from Wikimedia. Its firewall is default-deny, scoped
  per Unix user (section 6): the build user may open HTTPS (tcp 443) to the internet but not to private or shared
  address ranges, because the Enterprise API and
  the S3 bucket its downloads redirect to cannot be named by address, and the one optional embedding server; root
  gets what installs and updates need; the API user gets nothing, except a connection to that same optional
  embedding server (and no name lookup) to embed the question of a semantic search ([D10](DECISIONS.md#d10)); the
  reader's image fetcher, a user of its own, may open tcp 443 to Wikimedia's public networks (Cloud Services' left
  out) and no other host, and on loopback only DNS
  ([D22](DECISIONS.md#d22)). The template is
  [`deploy/nftables/wiki-mirror.nft`](../deploy/nftables/wiki-mirror.nft).
- **Memory is its own.** Its Qdrant holds tens of millions of points.
- **It is disposable.** A rebuild, a bad snapshot or a runaway embed job touches no other service. Clients reach it
  over the LAN.

**Storage:**

| Data | Size | Where | Backed up |
|---|---|---|---|
| Downloaded snapshots (current and previous) | 2 x 151 GB | NAS (NFS dataset bind-mounted at `/mnt/wikipedia`) | No (re-downloadable) |
| Article store: clean text per article, zstd, SQLite | 25 GB measured | Local disk (NVMe) | No (rebuildable from the snapshot) |
| Qdrant: sparse keyword vectors, and the semantic index's dense vectors, binary copy and HNSW graph | 37 GB measured for keywords; about 100 GB for the semantic index (section 12.1) | Local disk | No (rebuildable) |
| Index state and build state | small | Local disk | Should be: losing an index state file takes search down until it is restored |

- Qdrant must not run on NFS: it memory-maps its files, and a network filesystem makes every search a network round
  trip. SQLite's locking misbehaves on NFS too. The NAS holds only the large, rarely read snapshots.
- **Memory.** The container started with 8 GB, had 16 GB when the 2026-11-02 build was killed for memory, and has
  32 GB since 2026-11-27. The first keyword build peaked at
  5.1 GB of anonymous memory and rests at 4.3 GB. D7 raised Qdrant's cap from 12G to 20G for a semantic index held in
  RAM; that layout needed about 22.7 GB and Qdrant was killed at the cap on 2026-10-23, so D8 moved the semantic
  index's graph and binary copy to disk (section 12.1). Measured after that rebuild, the pinned memory rests at 7.4-7.5
  GB, and the cap is now 28G (24G during a build) because under cgroup v2 it is also Qdrant's page-cache budget (D8, D17). Decision D1 chose binary quantization (about 2 GB per 13M vectors) with full-precision rescoring from disk,
  which keeps the searchable vectors small; they are now read from the page cache rather than pinned.

## 5. The design

**The article store.** Each article becomes one record: `page_id`, `title`, `revision_id`, `revision_time`, `url`,
`categories`, redirect aliases, `license`, and its text as plain text with section headings. Reference lists,
navigation boxes and "See also" link farms are dropped. Infobox fields are kept as a short key-value block,
because they are often the answer.

**The index.** Qdrant collections whose points are passages:
- A sparse `lexical` vector per passage: hashed BM25-style term weights (2^24 hashed dimensions) with Qdrant's IDF
  modifier. The semantic collection (W2) adds a dense `bge-m3` vector (1,024 dimensions, cosine). Results from the
  two are fused with reciprocal rank fusion (RRF, k=60) in the `hybrid` search mode ([D10](DECISIONS.md#d10)).
- Payload: `page_id`, `revision_id`, `chunk`, `section`, `disambiguation`, `text_hash` (semantic points also carry
  `embed_hash`, D14). No text: the article store serves it, which saves tens of GB.
- Point id = `page_id * 10000 + chunk`, in both collections.

**The service** (FastAPI on the container, bearer keys and request ids):
- `POST /v1/wiki/search {query, limit, mode}` returns one result per article: title, section, a snippet, `page_id`,
  `revision_id`, score, the revision permalink, and the snapshot date on the reply. `mode` is `lexical` (the
  default), `semantic` or `hybrid`, and every mode returns this one shape ([D10](DECISIONS.md#d10)).
- `GET /v1/wiki/article?page_id=|title=&offset=` returns the article in windows, so a long article reaches a
  client that cannot take 100K characters in one reply.
- `GET /v1/wiki/health` reports the snapshot date, article and passage counts, build state and the last update.
- **An MCP server** at `/mcp` (Streamable HTTP, stateless) offers the same two read-only tools, `wiki_search` and
  `wiki_read`, to any MCP client on the LAN. It calls the same search code as the REST routes, so results rank
  identically. Each client has its own key, so logs name the caller and one key can be revoked alone.
- **A web reader** at `/reader/` (added 2026-12-29, [D19](DECISIONS.md#d19)) gives a person with a browser the
  same search and the stored articles as pages: server-rendered, no JavaScript, behind the same guard, signed in
  with a client key kept in a cookie that counts on `/reader` paths only. It is a third door onto the one search
  path, not a second service. An article is shown as its real HTML, cleaned and stored per snapshot, or as the stored
  text ([D21](DECISIONS.md#d21)), with images from Wikimedia and from the box's cache ([D22](DECISIONS.md#d22)). What
  has been built and what has run: [ROADMAP.md](ROADMAP.md#the-reader).

**Citations.** A reply carries `url`, a permanent link to the exact revision the mirror holds
(`https://en.wikipedia.org/wiki/<Title>?oldid=<revision_id>`), the snapshot date, and the licence (CC BY-SA 4.0).
Wikipedia is editable by anyone, so the text is labelled untrusted.

**Embedding: the bulk job (W2).** Runs on the container against an Ollama-compatible embedding server, configured
by URL, not a direct GPU path. A checkpointed queue of passages (resume after any crash), concurrency held at the
server's measured limit, background priority, and back-off on 503 (section 12.5).

**Sync.** Superseded by section 12.6: the original plan built a new collection beside the old one each month and
swapped an alias. Monthly updates will change the collections in place instead. Today the monthly job is still the
build-beside path, which remains the route for rare full rebuilds (section 12.7).

## 6. Security

- **Untrusted content.** Wikipedia text can be vandalised. Replies and MCP tool descriptions say so; the text is
  never treated as instructions.
- **Secrets.** The Enterprise sign-in lives in a 0600 env file on the container, readable only by the build user,
  never in the repository, configuration, logs or model context.
- **Network.** The container accepts its service port and SSH from the LAN only, and every caller needs its own
  key. The data is public Wikipedia, so a leaked key exposes nothing private to a LAN host; the key still limits
  who can use the service and tells the logs who asked.
- **A browser signs in with a client key** ([D19](DECISIONS.md#d19)). The reader keeps the key in a cookie that
  the guard accepts on `/reader` paths only; the primary key is refused there, form posts from another origin are
  refused, and only the sign-in page, sign-out and the stylesheet answer without a key. Every reader page forbids
  scripts and inline styles and is built from autoescaped templates, because it shows untrusted text to a
  signed-in browser; the one value sent as markup is an article's stored page, rebuilt from an allow-list
  ([D21](DECISIONS.md#d21)). Accepted costs: the cookie is a full client key, it crosses the LAN in clear like any bearer
  key here, and browsers do not scope cookies by port.
- **Per-site settings, not per-site code.** Three values differ between networks: the LAN (`LAN_CIDR`), the
  embedding server's address (`EMBEDDING_HOST`) and its port (`EMBEDDING_PORT`); the last two are optional (both or
  neither) and open two egress rules, each for that one address and port: the build user's, for the semantic
  index's embedding run (W2), and the API user's, for semantic and hybrid search ([D10](DECISIONS.md#d10)). They live in
  `/etc/wiki-mirror/site.env`, not in the repository, and the firewall file in the repository is a template with a
  placeholder for each. The values reach a ruleset that loads as root, so the installer treats the file as data
  (it is never sourced), accepts only a dotted-quad network or address with every octet 0-255 and a port of 1-65535,
  refuses a LAN shorter than `/8` or outside the private blocks (10/8, 172.16/12, 192.168/16, 100.64/10) and an
  address with host bits set, and stops on anything else, rather than escaping it. It also refuses a file that
  is not root's or is writable by others, and a LAN that this box or the SSH session running it is not in. A first
  install copies the example and stops; a file still equal to the example is refused, because a firewall built from
  someone else's network would lock the real one out. The whole ruleset is then checked with `nft -c` before it is
  applied, and the install is transactional: the file it replaces is kept until the check passes and put back if it
  fails, so a ruleset that failed its check is never left for the next boot to load ([D6](DECISIONS.md#d6)).
- **Egress is per Unix user, not per address.** Downloads redirect (307) to presigned URLs on an S3 bucket whose
  addresses rotate, so an address allowlist cannot work. Only the build user (`wikimirror-sync`) may open HTTPS to the
  internet; the API user (`wikimirror`) may open one connection, to the optional embedding server's address and port
  ([D10](DECISIONS.md#d10)), and nothing else, so a flaw in the code that serves untrusted text cannot phone out to
  the internet, though it could now reach that one server with the API's own key. The reader's image fetcher
  (`wikimirror-media`) is the one other user with egress, to Wikimedia's networks on tcp 443
  ([D22](DECISIONS.md#d22)). The access token is never sent to the presigned URL (S3 refuses it with a 400, observed
  2026-10-16), and the presigned URL is never logged: its query string is a credential.

## 7. Phases

| Phase | What | Done when |
|---|---|---|
| **W0** | The container and storage, the Enterprise account, the egress rule | The container answers, and the snapshot API returns its catalogue |
| **W1** | Download and parse into the article store; keyword search; the MCP server | An MCP client searches and reads Wikipedia with revision citations |
| **W2** | Measure the bulk embed rate; first full semantic build; hybrid search | Hybrid search live over all articles; a golden set of questions finds the right article in the top 5 for at least 90% |
| **W3** | Monthly in-place update with revision diff | Two consecutive updates complete unattended; a changed article serves its new revision |

W1 is useful without any embedding. W2 is the long one.

What is built and what is next: [ROADMAP.md](ROADMAP.md#where-it-is-now).

## 8. Not in scope (now)

- A bulk mirror of images. The reader caches the images of the articles that are visited
  ([ROADMAP.md](ROADMAP.md#phase-3-images-cached-as-articles-are-visited), [D22](DECISIONS.md#d22)).
- Other languages, Wiktionary, Wikidata. Wikidata is a strong later candidate for facts (dates, populations,
  constants).
- Talk, user and project pages.

## 9. Risks

- **The Enterprise free tier changes or ends.** The wikitext dump is the fallback (parser cost, lower text
  quality).
- **The bulk embed competes with other users of the embedding server.** Mitigated by background priority, a
  concurrency cap and a bulk window.
- **Disk:** a monthly build needs about 100 GB more than the serving stores at peak (two stores side by side for a
  few hours). Plan on 250 GB of local disk ([SIZING.md](SIZING.md)).
- **A half-updated index.** Mitigated by the per-passage text hash (section 12.6).

## 10. Choices made at the start (2026-10-16, D1)

1. **Source:** the Enterprise HTML snapshot.
2. **Where:** a dedicated container, with less RAM than the 24-32 GB first proposed. So the default is **binary
   quantization**: about 2 GB of RAM per 13M vectors, with full-precision rescoring from local disk. W2 measures
   its recall against int8 on a sample and against the golden set before the full build. If binary misses the
   bar, a larger RAM allocation is the alternative.
3. **The bulk window:** a time the operator picks, with every embedding node awake.
4. **Scope:** the mirror serves Wikipedia itself; it does not copy articles into any other store.

## 11. W0: what the box and the account turned out to be (2026-10-16)

- **The container:** hostname `wikipedia-mirror`, an address reserved in the router's DHCP server, Debian 12, 6 vCPU,
  8 GB RAM at the time (32 GB since 2026-11-27; no CPU limit from then until 2026-12-17, 6 cores since), 150 GB local disk. Debian 12 ships Python 3.11 only, so the installer builds 3.13 from
  source. Qdrant 1.12.4 then; 1.12.6 since 2026-12-04 ([D18](DECISIONS.md#d18)).
- **The snapshot:** `enwiki_namespace_0` dated 2026-10-01, 7,338,688 records, 151 GB compressed in 435 chunks of
  236-372 MB. One chunk downloaded in 6 s and unpacks to 2.1 GB of NDJSON (HTML and wikitext per article).
  Rendered HTML per article: median 70K characters, 90th percentile 226K, largest 1.0M.
- **The record:** `identifier` (page id), `name`, `version.identifier` (revision), `date_modified`, `abstract`,
  `categories[]`, `redirects[]`, `templates[]`, `license[]`, `article_body.html` (a full Parsoid document with
  `<section>` wrappers) and `article_body.wikitext`. Duplicates are possible; the highest revision wins.
- **Auth:** login returns a 24-hour access token and a refresh token (90 days or 90 refreshes). The container keeps
  the username and password in a 0600 file so a monthly job can always sign in again.
- **Chunks, not the single file:** a chunk is a small unit to retry and parse in parallel, and 435 of the 1,500
  monthly chunk downloads leaves room for retries. The build counts its own downloads against a budget (1,200 by
  default) and stops before Enterprise does.

## 12. Building both indexes and keeping them current

Decided 2026-10-17 (D3). This section replaces the original "build beside" sync and the original refresh
estimate.

### 12.1 What constrains it

- **Disk.** All sizes are measured or estimated as marked:

  | Data | Size |
  |---|---|
  | Article store | 25 GB measured, doubled for a few hours during a monthly update |
  | Keyword index | 37 GB measured |
  | Semantic index, float16 originals | about 85 GB (41.5M x 1,024 x 2 B) |
  | Semantic index, binary-quantized copy, on disk | 5.3 GB (measured 5.32 GB) |
  | HNSW graph links, on disk | about 10.4 GB (measured 6.87 GB with 62% built, about 250 B per passage) |

  One copy of everything fits on the NVMe pool (206 GB free after the first build); two full copies of both indexes
  side by side do not, which is why monthly updates change the collections in place.
- **RAM.** The goal is a mirror whose pinned (anonymous) memory stays under 10 GB. All three files of the semantic
  index are on disk and memory-mapped (D8): the kernel's page cache holds the parts in use in spare RAM and gives
  them back under pressure, so a Qdrant heavy on cache is not killed for it. Pinned memory at rest, measured after the
  rebuild finished on 2026-10-23, is 7.4-7.5 GB for Qdrant (the estimate had been 7.0 GB) and 0.14 GB for the API. The
  earlier layout, with the graph and the binary copy pinned, was
  measured at 19.2 GB with 62% of the graph built and would have rested at about 22.7 GB. Section 12.5 has the
  incident and the trade-off.
- **The free tier.** It gives one full snapshot a month and no change feed. Downloading the whole 151 GB takes about
  45 minutes (435 chunks at about 6 s each), so the download is not worth optimising. Working out what changed is
  our job.
- **Churn is unknown** until two snapshots exist.

### 12.2 The four decisions in this plan

1. **Two collections, one per index, sharing point ids and payload.**
   - `wikipedia_lexical` is the keyword index; `wikipedia_semantic` is W2's.
   - Point id stays `page_id x 10000 + chunk` in both.
   - `hybrid` search queries both and fuses the results with RRF (k=60), keyed on (point id, `text_hash`);
     `semantic` queries the dense collection alone; `lexical`, the default, the keyword one
     ([D10](DECISIONS.md#d10)).
   - **Why not one collection holding both vectors:** W2 would have to rebuild the keyword index beside the live
     one, putting two keyword copies on a tight disk. And a future embedding model change would re-encode every
     keyword vector for nothing.
   - **The cost:** two loopback queries per search instead of one.
2. **Monthly updates change the collections in place; they are not rebuilt beside the old ones.**
   - A month changes a minority of articles. Rebuilding tens of millions of passages and an HNSW graph every month
     would waste days of compute and double the disk.
   - Building a new collection beside the old one and moving the alias stays for the rare full rebuild: a new
     embedding model, a new chunker, or a damaged index (section 12.7).
3. **Work is reused at three levels:**
   - an article with an unchanged revision is copied forward without parsing its HTML;
   - an article with unchanged plain text costs no index work;
   - a changed article re-embeds only the passages whose text is new.
4. **Semantic vectors:**
   - bge-m3, 1,024 dimensions. Re-examined 2026-10-19: newer open models (Qwen3-Embedding 0.6B, EmbeddingGemma)
     score higher on public benchmarks and would build in about the same time. The maintainer kept bge-m3, since it
     serves the need and the priority is the work the mirror serves rather than a perfect Wikipedia lookup. A model change
     stays possible at any later full rebuild (section 12.7);
   - float16 originals on disk, the binary-quantized copy on disk too (D8; it was in RAM until 2026-10-23), and
     rescoring with oversampling (D1);
   - W2 checks binary against int8 through the golden set.

### 12.3 W1.5: format changes before the first build

These changed the store and index formats and landed before the first build, because afterwards they cost a
rebuild:

- **Store schema 2:**
  - a `text_hash` column (the first 8 bytes of SHA-256 of the article's plain text), so the diff never decompresses
    unchanged text;
  - `parser_version` in `meta`, so a parser change forces a full reparse instead of copying stale text forward.
- **Payload gains `text_hash`.** It records which month's text a passage was cut from (section 12.6, "during an
  update").
- **Collections are not named after a snapshot.**
  - They are `wikipedia_lexical_<born>` and `wikipedia_semantic_<born>`, behind the aliases `wikipedia_lexical` and
    `wikipedia_semantic`.
  - The snapshot an index reflects is recorded as `applied_snapshot` in the index state. Serving and health read it
    instead of parsing the collection name.
- **A segment size cap** (`max_segment_size`). When Qdrant's optimizer rewrites a segment to clear deleted points,
  it then needs a few GB of headroom, not a third of the disk.

### 12.4 First keyword build (W1)

1. Download the snapshot to the NAS (about 45 minutes).
2. Parse it into the store with 5 workers.
3. Build the keyword index with 5 encoder processes.

Each stage resumes after a crash. The first run measured the rates and sizes in section 12.8.

### 12.5 First semantic build (W2)

1. **Measurements on a sample** (the HNSW build time and Qdrant's memory use at scale were measured in the first
   full run, below, and so were memory and semantic search latency on the on-disk layout).
   - **Embedding rate:** below.
   - **Recall:** binary and int8, each rescored, against exact search: recall@10 at least 0.9997 on the evaluation
     sample ([EVALUATION.md](EVALUATION.md)); the full-scale golden check is the guard.
2. **Build.** One pass over the store in page-id order:
   - cut each article with the same chunker;
   - embed through the embedding server's `/api/embed` at **16 requests in flight** (the server's knee, below),
     **8 texts per request** (batching adds no speed, but it cuts the server's per-request bookkeeping eightfold
     while a search query waits at most one batch, about 0.5 s); retry a 503 honouring `Retry-After`, and retry a
     timeout;
   - upsert into `wikipedia_semantic_<born>` with HNSW indexing off during the load and switched on at the end
     (Qdrant's bulk-load pattern);
   - checkpoint the last page id fully embedded, so a resume repeats at most the windows in flight;
   - show progress and the ETA in the log (built); not on health, which the embed stage deliberately never
     touches.
3. **Lend RAM if the graph build is disk-bound:** give the container more memory for the build only
   (`pct set <ctid> -memory <MB>` takes effect live on an LXC), then hand it back. With the graph on disk (D8) this
   is less likely to be needed; what a rebuild of the graphs needs is CPU time and free disk.
4. **Switch hybrid on** when the semantic collection covers every page in `applied_snapshot` and the golden set
   passes (at least 90% in the top 5). Until then, keyword search answers alone **by default**: `semantic` and
   `hybrid` are built and opt-in (the `mode` of a search, [D10](DECISIONS.md#d10)), and the default stays `lexical`.

**What is built** (`src/wiki_mirror/embed.py`; the operator's view is in [OPERATIONS.md](OPERATIONS.md#the-semantic-index-w2-the-first-embedding-run)).
Step 2 is built, with the HNSW switch at the end. Step 3 is an operator action, not code. Step 4 is half built: the
`semantic` and `hybrid` search modes exist (`search.py`, `serving.py`, `query_embed.py`; D10) and are opt-in, but
the golden set and the fusion-weight check that switch hybrid on have not been run on the full index.
- **Windows.** Articles go through in page-id order in windows of 64 (about 400 passages). The requests of up to four
  windows are in flight together, `embedding_concurrency` at a time across them, so replies arrive in any order; a
  window is upserted only when it and every window before it is fully embedded.
- **The checkpoint.** `last_page_id` in `state/index_semantic_<born>.json` is the last page id of the last upserted
  window, written atomically after Qdrant confirms the upsert (the client's default `wait=True`). So every article
  at or below it is fully in Qdrant. Points beyond it, from a crash between an upsert and the write, are harmless:
  point ids are deterministic (`records.passage_point_id`), so they are written again.
- **Verification on resume.** The settings check (chunker, model, dimensions, text form) is not enough, because the
  state file can outlive part of what it describes: a power loss or host crash can lose the tail of Qdrant's
  write-ahead log, which is the points with the highest page ids, and a resume on trust would skip those windows for
  good. So a resume counts the points with `page_id` at or below the checkpoint (one exact filtered count on the
  `page_id` index, measured at 26 s on the 41M-point lexical collection, so it asks Qdrant for a 600 s limit instead
  of its 60 s default) and compares it with the state's passage count. On a mismatch it finds the highest page id
  present at or below the checkpoint with one ordered scroll (`order_by` descending on the integer payload index,
  limit 1; instant on Qdrant 1.12.4), sets the checkpoint to just before it (that article may be partial), recounts
  the passages, writes the state and goes on. The article count, which only feeds the ETA, is scaled in proportion:
  an exact one filters on the unindexed `chunk` field and hit Qdrant's 60 s timeout at full scale. A binary search
  over exact counts would also find the step-back point; the ordered scroll is one index read instead of some 25
  counts. A finished run is not scanned.
- **Retries.** 429, 500, 502, 503 and 504, timeouts and connection errors are retried per request with exponential
  backoff (1 s, doubling to 60 s), honouring `Retry-After` up to 5 minutes, for 15 minutes in all; then the run
  fails and the systemd unit starts it again 15 minutes later (six starts a day), and it resumes. Any other status
  fails at once with a fixed message. One vector per input is required: a short reply, a wrong-sized vector or a
  non-number stops the run rather than put a vector on the wrong point.
- **The text form.** A passage is embedded as its title, section heading and body (`Chunk.indexed_text`), the
  form the passage-length evaluation measured (dense hit@5 0.953), recorded as `TEXT_FORM` in the state. A question
  is embedded as plain text. Changing the form is a new `TEXT_FORM`, and so a new collection.
- **The collection.** Float16 vectors on disk, the binary-quantized copy on disk (`always_ram=False`), HNSW off
  (`m=0`) during the load and on (`m=16`, `ef_construct=100`, `on_disk=True`) at the end, segments capped at 10 GB
  of vector data (the load itself left 85 segments of about 1 GB, under the cap of 1 GB used until D9; the cap was
  raised after measuring them, below), two optimizations at a time. These values are the constants `SEMANTIC_HNSW`,
  `SEMANTIC_QUANTIZATION`, `SEMANTIC_OPTIMIZATION_THREADS` and `SEMANTIC_MAX_SEGMENT_KB` in `embed.py`, and the code is
  the truth for them (below). The finish switches HNSW on, then moves the alias `wikipedia_semantic` (both idempotent, so a run that
  died between them repeats them), and records the run complete.
- **What it will not do.** It does not delete a collection that has no usable state, and it does not resume with
  other settings. After a monthly rebuild it does not start a new collection: `embed` brings the existing one up to
  the new month in place (section 12.6 step 6, D14). A new full collection (about 85 GB, about two days of embedding)
  is built only for the first run or on `embed --full`.

**The first full run and the move to disk, measured 2026-10-22/23** ([D8](DECISIONS.md#d8) has the decision).
The run finished at 21:34 CDT on 2026-10-22: 41,590,915 passages from 7,245,149 articles, exactly the keyword
index's count, at 220 passages/s overall. Qdrant then built the graphs with the graph and the binary copy pinned,
and was killed at its 20G cap at 02:12 on 2026-10-23, 4 h 38 min in, with 62% of the passages indexed (about 93,000 a
minute). Its anonymous memory at rest was 19.2 GB (peak 20.1 GB while loading): graph links 6.87 GB (about 250 B per
passage, about 10.4 GB complete), binary copy 5.32 GB, keyword index 4.3 GB, and about 2.7 GB of other per-point
bookkeeping (the remainder). Complete, it would have rested at about 22.7 GB.

* **The layout that follows.** The graph (`hnsw_config.on_disk`) and the binary copy (`always_ram=False`) go on disk
  with the float16 vectors, optimizer threads go from 1 to 2, and the rebuild finished at 13:04 on 2026-10-23 (about
  5 h 40 min, 85 segments, no restart; limited by disk, not CPU). Measured, the pinned memory is 7.4-7.5 GB for Qdrant
  plus 0.14 GB for the API. Qdrant memory-maps the files, and the page cache keeps the hot parts and gives them back
  under pressure. That cache is charged to Qdrant's cgroup, so `MemoryMax` is also its cache budget, and it was set to
  24G (D8); it is 28G outside builds since 2026-12-04 (D17).
* **What it costs.** Measured on the box over loopback (`limit` 10): about 45 ms median once cached; about 0.5 to
  0.9 s the first time a query touches the files; 6 s median and 37 s worst for the first queries right after the
  rebuild. A first-time query reads about 290 MB from disk, because a search walks the graph of every one of the 85
  segments; most of it is read amplification (the ZFS `recordsize` of the dataset was not checked). Semantic search
  is now an opt-in mode of the API (D10), and this decides what to do before hybrid becomes the default (step 4). The levers, in order,
  each still to be measured: fewer, larger segments (done, next paragraph; its effect is not yet recorded); a smaller ZFS
  `recordsize` for Qdrant's dataset; lower rescoring and oversampling, if the golden set shows no recall loss;
  pre-warming the graph and binary files after Qdrant starts; and last, pinning the binary copy again (+5.3 GB, about
  12.8 GB pinned, which misses the goal). A newer Qdrant (1.16 or later) with `hnsw_config.inline_storage` is a further
  option, about 150 GB more disk (an estimate; a staged upgrade from 1.12).
* **Fewer, larger segments, decided 2026-10-23** ([D9](DECISIONS.md#d9)). The 1 GB cap had never been measured; it
  was, with the data in the host's ZFS cache (the ARC), so that nothing came from disk and the faults were served
  from host RAM. A first-time query caused about 1,370 major page
  faults and took about 460 ms; with rescoring off it caused about 130 and took about 200 ms; a repeat took about 45
  ms. Qdrant rescores per segment, so the 85 segments each re-read their own top 10 from the float16 originals (85 x 10
  x about 1.5 pages, about 1,275), and those 85 GB are never all cached. The cap went to 10 GB (about 5.0 million
  passages a segment), and Qdrant merges the segments in the background down to about 10 or 11, one rewrite of about
  100 GB. The expected effect, about 8 times fewer rescoring reads and graph walks per query, is **measured after the
  merge**, not asserted: the plan is in D9. The merge has finished (the collection has 10 segments); the
  measurement is not yet recorded. The storage's record size is left alone until then, so that the two
  levers are not confounded.
* **Why moving it costs a rebuild.** In every Qdrant version up to 1.20, changing where the graph or the quantized
  copy lives makes Qdrant rebuild every segment's graph in the background, although the files are identical. It
  costs CPU only; the keyword index keeps serving and no embedding is redone. A change of the optimizer thread count
  does not rebuild. On the maintainer's box the graph build took 16 segments in its first hour at one thread.

**The maintenance job** (`src/wiki_mirror/maintain.py`, its record `maintenance_record.py`; the operator's view is in
[OPERATIONS.md](OPERATIONS.md#the-maintenance-job)). The same night showed that Qdrant 1.12 does not restart pending
optimizations after it restarts: the semantic collection sat `grey` until an update operation arrived, and nothing
noticed. Every 15 minutes the job resumes any `grey` collection with an empty optimizers update, makes the live
semantic collection's HNSW, quantization, optimizer-thread and segment-size-cap settings equal to the four constants, and writes
`state/maintenance.json`, which health and `wiki-mirror status` read. Choices that would look like bugs:

* **The code is the truth.** A setting changed by hand is put back within 15 minutes. A layout change is a change to
  the constants, reviewed and shipped like any other.
* **A settings change that rebuilds waits** until the collection's embedding run is complete (the embed stage keeps
  HNSW off during the load on purpose), the collection is not `red`, the build lock is free and free disk is at
  least `min_free_disk_gb` plus the room the merges need while they write (25 GB for the 10 GB cap and two merges
  at once, D9). For this the lock is probed, not held; the job holds it only to mark a killed build `failed`, and
  only while the build state is stuck in progress (ARCHITECTURE.md, the maintenance job), and to delete the keyword
  rollback copy (D23). A different segment cap is a rebuild too, because the merges
  rewrite every segment.
* **Nothing stops the record.** Qdrant not answering, `systemctl` failing or an unreadable cgroup file become empty
  fields and a problem sentence. The job exits 1 only when it cannot write the record.
* **A crash is an automatic restart.** `last_crash_at` is the start time of the Qdrant run in which systemd's
  `NRestarts` went up; a start by hand resets that count and is not a crash. systemd's `Result` and the cgroup's
  `oom_kill` counter are not used: the first reads `success` after an automatic restart, the second restarts at 0
  with the unit.
* **The keyword rollback copy goes 48 hours after a swap** ([D23](DECISIONS.md#d23)), because loaded it takes the
  semantic index's cache. The build state's `serving` stamp is the record of when. It goes only beside a serving
  collection that is described, not `red`, servable and counted as its state promises; the lock is held over the
  delete; every doubt keeps it, and a collection born after the serving one is never touched.
* **Out of scope:** starting or retrying embedding runs, the keyword collection's settings, segment sizes other than
  the semantic collection's cap, deleting any collection but the keyword rollback copy, and pre-warming. Nothing pushes an alert; health turns `degraded` (a stale record, a restart after a failure within 24
  hours, Qdrant above 90% of its cap; and, from the update record and the build state, a held, failed or
  rolled-back code update, updates deferred for more than 4 days, a build silent for 12 hours,
  [D12](DECISIONS.md#d12); and a complete semantic index more than 2 days behind the snapshot served,
  [D15](DECISIONS.md#d15)) and `wiki-mirror status` shows it. A monitor that polls health and alerts when `status` is
  not `ok` is the alert ([OPERATIONS.md](OPERATIONS.md#alerts)).

**Embedding rate, measured 2026-10-16** (bge-m3 through the embedding server at background priority, about
2,000-character passages, whichever nodes were awake): 14.5 passages/s with one request in flight, 49.5/s with 8,
65.7/s with 32, no errors; at 64 and 128 in flight the server answered "busy" to most requests.

**Embedding rate, measured 2026-10-18** (with other traffic present on the server). The test drove the server
one text per request, because the server then returned only the first vector of a batch (since fixed). The texts
were real mirror text cut to two lengths and every request was unique, so no runner could reuse work. The server
had bge-m3 on all four nodes by the end of the run; its demand-driven co-load spread it unprompted.

| Passage length | Rate | Levels off at | 503s |
|---|---|---|---|
| about 720 chars (the index's average) | 277 per s, 0.20M chars/s | 16 in flight | none at 48 or fewer in flight |
| about 2,000 chars | 132 per s, 0.26M chars/s | 16 in flight | none |

So the whole snapshot (30.0 billion characters) embeds in **about 42 hours as 41.6M short passages, or about 32
hours as about 15M merged ones**. Passage length moves the time by about a quarter, but storage and RAM by about
2.7x: float16 originals of 85 GB against about 31 GB, and binary vectors of 5.3 GB against about 2 GB.

**What the maintainer of the embedding router used for these measurements confirmed (2026-10-18).** This
is specific to that router, a front end the maintainer runs over four Ollama nodes (it has a priority header, a
bounded queue and a usage ledger). It is not what the mirror requires: a plain Ollama server or any
OpenAI-compatible embeddings endpoint is the expected general case, and the knee, queue depth and housekeeping
below are that router's, not yours.
- **The knee is 16, and it is structural.** Each node's bge-m3 runner takes one sequence at a time, and the server
  admits 4 per node. Raising the parallelism setting is server-wide and would multiply the chat models' KV cache
  on the 8 GB cards, so it stays.
- **Batching was expected to be the remaining lever; measured, it is not.** After the server's `/api/embed` fix
  (returns every vector of a list, sizes a batch by its longest text), at 16 in flight: about 2,000 characters
  gave 123, 126, 125 and 122 texts/s at batch 1, 8, 16 and 32; about 720 characters gave 268, 267 and 264 at batch
  1, 16 and 32. The GPUs are the limit, so batch size is chosen for bookkeeping and query latency, not speed.
- **The queue is 32 deep and shared with every other client's query embeddings.** A full queue refuses whatever
  the priority, and priority 3 ages past 5 within a second. **The job's concurrency is the only thing protecting
  other clients' live requests**, so 16 in flight keeps the queue empty and a query waits for at most one batch.
- **One build everywhere.** bge-m3 is the same F16 digest on all four nodes. The Ollama versions differ between
  nodes (0.35.1 to 0.40.3), but the evaluation's canary showed identical vectors.
- **Housekeeping for a two-day run:** the server's usage ledger gains a row per request, so batching helps; a
  pause longer than 5 minutes unloads bge-m3 and lets small GPUs sleep, so a resume waits a minute or two; deploy
  any server fix before the run starts, because it restarts the server.

If a new monthly snapshot arrives mid-build, the build lock holds the monthly job until the semantic build is
done (built). Once W3 exists the update will apply that month's diff to both collections, the same operation either
way; until then a monthly rebuild leaves the semantic collection on the older snapshot until the operator runs
`wiki-mirror embed-now` (the catch-up).

### 12.6 The monthly update (W3)

It runs from the existing timer, on the 2nd at 05:00 UTC.

1. **Download** the new snapshot to the NAS (about 45 minutes, counted against the download budget).
2. **Parse with carry-forward.**
   - When a record's page id and revision id match the previous store, and the parser version is unchanged, its row
     (compressed text and hash) is copied across without parsing the HTML.
   - Everything else is parsed.
   - Expected 5-10x faster than a full parse.
3. **Validate before touching either index.** The new store must meet three checks:
   - the record count is within 3% of last month's;
   - parse failures are under 0.1%;
   - a fixed list of 100 sentinel titles is present with text.

   A failure stops the update here. The previous month keeps serving, and health says why.
4. **Diff** by streaming both stores in page-id order. Every page is one of:
   - added;
   - removed;
   - text changed;
   - unchanged (a new revision with the same text counts as unchanged).

   The change list is written to a file on the local disk, and the counts appear on health.

   **As built for the semantic index** ([D14](DECISIONS.md#d14)): the diff is one merged pass over the two stores'
   signatures (`ArticleStore.iter_signatures`, no text read), never a scan of Qdrant's payloads (about 315 GB of
   reads). The classes are added, removed, text changed, renamed (the title is in every passage's embedded text),
   disambiguation-only (a payload change) and revision-only (unlisted, no work). The list is
   `state/catchup_<born>_<A>_<T>.list`, written before anything else is, after the safety valve (40% of the old
   store's articles) and the disk floor have passed.
5. **Apply to the keyword index.** This is fast, CPU only.
   - For each added or changed page: encode all its passages, upsert them (overwriting the same ids), then delete
     its chunks numbered at or beyond the new count.
   - Removed pages are deleted by a `page_id` filter.
   - Progress is checkpointed by page id, and re-running a step does no harm.
6. **Apply to the semantic index.**
   - For each changed page, cut both the old and the new text.
   - A new passage whose text hash matches an old passage's takes that point's stored vector, retrieved by id.
   - Only new text goes to the embedder.
   - Checkpointing and re-runs work as in step 5.

   **As built** ([D14](DECISIONS.md#d14), `catchup.py`): the semantic index is brought forward in place, in windows
   over the change list, by `wiki-mirror embed` (it decides between this and a full run). What is held in Qdrant for
   each changed page, read by `page_id`, decides every write, and reuse is keyed on the exact embedded text (title,
   heading and passage), not on chunk number: a new passage with the same text as a held point is a keep (payload
   only) or a move (that point's vector under the new id), and only the rest is embedded (measured: 76% keep, 4%
   move, 20% embed). Every point written carries `embed_hash`. Verify then re-reads every listed page and the
   exact point count, from the first page in every process, and a 60 s settle precedes the final count.
   While it runs the semantic index is unpaired and answers 503. The hash-keyed fusion rule below covers the
   keyword side of a month's apply; the semantic index is not searched during its own catch-up.
7. **Switch over.** When both applies are done:
   - `applied_snapshot` moves to the new month, and serving swaps in the new store;
   - an audit samples 1,000 random pages and checks that their points' `text_hash` matches the store;
   - the old store is deleted once its readers' leases end;
   - the NAS keeps the previous snapshot.

**During an update, search keeps working.** The index is a mix of old and new text while steps 5-7 run, and three
rules keep each answer consistent:
- every hit carries its `text_hash`;
- serving resolves the hash against the new store, then the old one, so a snippet and its `?oldid=` citation always
  come from the text the passage was cut from;
- fusion keys on (point id, `text_hash`), so a passage already updated in the keyword index is never merged with the
  semantic index's older version of it.

**The way back is the same operation.** An in-place update has no instant rollback. The protection is step 3's
checks before anything is touched and step 7's audit afterwards. A bad month found later is undone by applying the
previous snapshot, which the NAS keeps, as if it were the new one. That re-embeds only the passages that differ.

**Expected cost per month** (estimates that W3 replaces with measurements):

| Step | Time |
|---|---|
| Download | about 45 minutes |
| Parse | 1-2 hours |
| Diff | minutes |
| Keyword apply | under an hour |
| Semantic apply | Estimated 0.3-1M new passages: 1.5-4 hours at 66/s. Measured (D14): about 1.6M embeddings, about 2.6 hours, at 175/s |

It runs at background priority on whichever nodes are awake, so a monthly update needs no bulk window.

### 12.7 What forces a full rebuild

| Change | What it rebuilds | How |
|---|---|---|
| Parser version | The store (full reparse) | The monthly path with carry-forward off. Passage reuse still saves the embeddings of text that comes out the same |
| Chunker fingerprint | Both indexes | Build beside, then move the alias. The semantic index needs about 85 GB of headroom for this |
| Embedding model | The semantic index | Build beside, then move the alias |
| The audit fails | The damaged index | Build beside, then move the alias |
| The semantic collection's point count differs from its state (a lost write, as Qdrant 1.12.4 lost on 2026-12-04) | Nothing: the collection is repaired in place | `wiki-mirror embed-now --repair` ([D18](DECISIONS.md#d18)), in hours; the maintenance job's exact count shows the drift in health. `--full` (days) only if the repair refuses. A damaged keyword index is still only rebuilt |

### 12.8 Phases and measurements

| Phase | What | Done when |
|---|---|---|
| **W1.5** | Store schema 2, `text_hash` in the payload, collections not named after a snapshot, segment cap | Built 2026-10-17; the first keyword build ran after it and its sizes and rates are below |
| **W2** | Sample measurements, the semantic build, hybrid search with (point id, hash) fusion | Hybrid live; golden set at least 90% top 5 |
| **W3** | Carry-forward parse, validation, diff, both applies, switch-over and audit | Two monthly updates applied unattended; the audit passes; a changed article serves its new revision; measured churn recorded here |

What is built and what is next: [ROADMAP.md](ROADMAP.md#where-it-is-now).

**W1.5 as built.** The store is schema 2 (`text_hash` column, `parser_version` in `meta`). The keyword collection is
`wikipedia_lexical_<born>` behind the alias `wikipedia_lexical`. Its index state,
`state/index_lexical_<born>.json`, doubles as the build checkpoint and records `applied_snapshot`. Serving pairs
(collection, applied snapshot) with that snapshot's store. Search drops a hit whose `text_hash` disagrees with the
store. Carried into W3:
- **Exact-title hits:** during a mixed-month update, a title match with a stale passage should fall back to the
  article's lead rather than be dropped.
- **Rebuilding a snapshot that is serving:** a full rebuild of the snapshot whose `wikipedia_lexical_<born>` is
  serving now refuses with "delete it by hand"; section 12.7's build-beside needs a distinct name.
- **Losing the index state file takes search down** until it is restored, so the state directory should be backed
  up (nothing does it yet).

**First keyword build, as measured (2026-10-17 15:45Z to 2026-10-18 05:12Z).** Snapshot 2026-10-01: 7,245,149
articles, 30.0 billion characters, article store 25 GB. **41,590,915 passages** (exact count, matching the
build's log; Qdrant's approximate collection count read 41,593,444) in 43 segments, collection green, Qdrant
storage 37 GB; 170 GB of disk free afterwards. Indexing ran at 1,150-1,500 passages/s, CPU only. Qdrant's
anonymous memory peaked at 5.1 GB during the last merges and rests at 4.3 GB; the unit's cap was then 12G (it is 28G now, 24G during a build, D8, D17). Test
searches put the expected article first and answer in 0.2-0.6 s through `wiki-mirror search`. Five things broke on the
way, each fixed in the repo: the client's 5 s timeout, MemoryHigh throttling that stalled the optimizer, and three
OOM kills from concurrent merges and oversized sparse segments (now one optimization at a time, 400 MB segments).
Qdrant recovered from its WAL every time and the build resumed from its checkpoint.

**Moved to NVMe (2026-10-18).** The container's disk now lives on NVMe storage on the host (45 GB used with
compression, 206 GB free). After the move the index was green with the same exact count, 43 segments, and the 12G
cap in force. Measured by a client over the API, 20 searches and 10 article reads, right after the reboot: search
p50 241 ms / p90 483 ms on first touch (segments read from disk), 27 ms / 35 ms once cached; article reads 1-2 ms.

**What that meant for W2.** The passage count is three times the first estimate: the average passage is about
720 characters, not about 2,000. **Passage length was W2's first decision.** Packing short sections together
would need a re-index of the keyword collection too (about 9 hours, CPU only), since both indexes share point ids.

**Passage counts, measured 2026-10-19** on 20,000 random articles from the store, cut with the live chunker and then
packed greedily (consecutive pieces joined while they fit the target; a piece is never split). The v1 projection,
41.5M, matches the 41.59M actually indexed. Packing only inside one top-level section barely helps (2,048 gives
35.8M), because most sections have no subsections, so the options below pack across sections:

| Cut | Passages | Mean chars | Under 300 chars | Embed time | float16 on disk | Binary copy |
|---|---|---|---|---|---|---|
| v1, sections never merge | 41.5M | 717 | 31% | ~42 h | 85 GB | 5.3 GB |
| pack to 1,024 | 30.1M | 1,004 | 6% | ~41 h | 62 GB | 3.9 GB |
| pack to 1,536 | 25.1M | 1,205 | 4% | ~39 h | 51 GB | 3.2 GB |
| pack to 2,048 | 21.6M | 1,400 | 3% | ~37 h | 44 GB | 2.8 GB |

Packing buys memory and time, not disk: v1's binary vectors plus HNSW graph were estimated at about 10-11 GB
beside the keyword index's ~4.3 GB, above Qdrant's then 12G cap, while 2,048 needs about half that (the graph
measured later is about 10.4 GB alone, [D8](DECISIONS.md#d8); both now live on disk, so this is page cache and
build time rather than pinned memory). The cost is retrieval quality, which the passage-length evaluation measured
before anything was rebuilt.

**Passage-length evaluation and result (2026-10-19, D5): keep v1.** The method, the fairness corrections, the
decision rule and the full results table are in [EVALUATION.md](EVALUATION.md). In short: on 300 golden questions
and a 15,000-article sample, packing found the right article as often but lost the answer from a 320-character
query-focused snippet by 7 to 12 points on random articles (paired +9/-30 to +12/-49), so every packing failed
the rule set before the run. W2 embeds the live cut: 41.5M passages, no keyword re-index. Four more findings:
- **The focused snippet helps today's search:** on v1 it holds the answer 8 to 12 points more often than the live
  cut. It is a change to the snippet alone, worth making before W2.
- **Semantic is the stronger channel on these questions** (dense hit@5 0.953 against lexical 0.750 with hard
  negatives), and equal-weight fusion trails dense alone on hard negatives, so W2 checks fusion weights at full
  scale.
- **Quantization:** binary and int8 with rescoring matched exact search (recall@10 at least 0.9997) on the sample;
  W2 keeps binary vectors with rescoring, with the full-scale golden check as the guard.
- **Embedding rate:** 212,026 texts in 24 min (145 per second, about 0.17M chars/s with this sample's longer
  passages), so the full v1 build is about **two days** (about 31 billion characters).
