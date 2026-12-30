# Architecture

**Audience:** engineers changing the code. This is the map; [DESIGN.md](DESIGN.md) holds the reasoning and the
measurements, and each section below says which part of it to read for depth. Where the two differ, this file
follows the code. What limits each stage, and which hardware speeds it up, is in [PERFORMANCE.md](PERFORMANCE.md).

## Overview

One LXC (hostname `wikipedia-mirror`) does everything. Two groups of processes share it and are
kept apart by Unix user, not by address:

* **The build** (user `wikimirror-sync`) runs once a month. It has HTTPS to the internet and no listening port. It
  downloads Wikimedia Enterprise's snapshot, parses it into a SQLite article store and loads a keyword index
  into Qdrant.
* **The service** (user `wikimirror`) runs all the time. It has no internet and listens on :8300 for the LAN. It
  reads the store and queries Qdrant, which listens on loopback only.

Three more identities exist: Qdrant runs as its own user, `qdrant`, with no outbound access; the reader's image
fetcher runs as `wikimirror-media`, which may reach Wikimedia's networks and nothing else
([D22](DECISIONS.md#d22)); and the nightly code update (`update.sh`) runs as root, because it installs code and
restarts units.

```mermaid
flowchart LR
    WME[Wikimedia Enterprise<br/>snapshot API + S3] -->|HTTPS, user wikimirror-sync| DL[download]
    DL --> NAS[(NAS: snapshot chunks<br/>/mnt/wikipedia)]
    NAS --> PARSE[parse<br/>5 workers]
    PARSE --> STORE[(article store<br/>SQLite + zstd)]
    STORE --> IDX[index<br/>chunk + encode]
    IDX --> QD[(Qdrant<br/>wikipedia_lexical<br/>wikipedia_semantic, W2)]
    STORE --> API
    QD --> API[API + MCP door<br/>:8300, user wikimirror]
    API -->|HTTP, bearer key| APPS[Applications]
    API -->|MCP /mcp, own key each| AGENTS[MCP clients and agents]
    NAS --> PAGES[pages pass<br/>5 workers, no network]
    PAGES --> PF[(pages file<br/>cleaned HTML)]
    PF --> API
    API -.->|datagram: what was viewed| MF[image fetcher<br/>user wikimirror-media]
    WM[Wikimedia media servers] -->|HTTPS, 1 request a second| MF
    MF --> MC[(image cache)]
    MC --> API
    GH[GitHub main] -->|02:20 nightly if enabled, user root| UPD[update.sh]
    UPD -.restarts.-> API
```

## Components

| Component | Code | What it does |
|---|---|---|
| Enterprise download | `enterprise.py`, `build.run_download` | Signs in (token refresh), lists the snapshot's 435 chunks, downloads them 4 at a time to the NAS with resume, and keeps a monthly download counter (`state/enterprise_budget.json`, 1,200 by default against the free tier's 1,500). |
| Parse | `parse.py`, `build.run_parse` | Turns each chunk's Parsoid HTML into plain text with section headings, infobox key-value blocks and category lists; drops reference lists, navigation boxes and "See also" link farms. Workers are spawned processes, one chunk each, streaming to a zstd spool; the parent is the single SQLite writer. |
| Article store | `store.py`, `records.py` | One SQLite file per snapshot, `articles/<identifier>_<yyyymmdd>.db`. Compressed text, title and redirect-alias indexes, a per-article `text_hash`. Highest revision wins on duplicates. A finished store is immutable and opened read-only. |
| Keyword index | `index.py`, `passages.py` | Cuts every article into passages with the vendored chunker and encodes each with the vendored hashed-BM25 sparse encoder, then upserts them into Qdrant. Checkpointed; ends by pointing the alias at the new collection. |
| Semantic index (embedding run) | `embed.py` | Cuts the same passages as the keyword index, asks an Ollama-compatible embedding server for a vector each, and upserts them into `wikipedia_semantic_<born>` in windows of 64 articles with a checkpoint (`state/index_semantic_<born>.json`). Resumable, and a resume verifies the checkpoint against Qdrant. Every point carries `embed_hash`, the hash of the text it was embedded from. Started by hand (`wiki-mirror embed-now`) as `wiki-mirror-embed.service`, and as a catch-up only (`embed --catch-up-only`) after each successful build ([D15](DECISIONS.md#d15)); `embed` decides between this full run, a catch-up and nothing (next row). The API's `semantic` and `hybrid` search modes read the result ([D10](DECISIONS.md#d10)). The collection's layout (graph and binary copy on disk, optimizer threads, segment size cap) is the constants `SEMANTIC_HNSW`, `SEMANTIC_QUANTIZATION`, `SEMANTIC_OPTIMIZATION_THREADS` ([D8](DECISIONS.md#d8)) and `SEMANTIC_MAX_SEGMENT_KB` ([D9](DECISIONS.md#d9)). |
| Semantic catch-up | `catchup.py` | Brings the existing semantic collection from the snapshot its state records to the one the keyword index serves, in place ([D14](DECISIONS.md#d14)). `choose_mode` picks full run, catch-up or nothing; the plan merges the two stores' signatures into a change list (`state/catchup_<born>_<A>_<T>.list`) behind a 40% safety valve; the apply reconciles each listed page against the points Qdrant holds (`reconcile`: keep, move a vector to another id, or embed, keyed on the exact embedded text) in windows with a checkpoint (pages are prepared by four threads ahead of the window being assembled, commits stay in window order; a kept point is written by the payload keys that differ, one set-payload operation per group of points that need the same ones, and a legacy point stays without `embed_hash`, [D16](DECISIONS.md#d16)); verify re-reads every listed page and the exact point count; the finish moves `applied_snapshot` and the process exits (Qdrant indexes the rewritten segments after it, and serving pairs the index by itself, [D17](DECISIONS.md#d17)). Never recreates, updates or re-aliases the collection. A refusal (`EmbedRefused`) is exit 2. The same module holds the **repair engine** (`run_repair`, `wiki-mirror embed-now --repair [--dry-run]`, [D18](DECISIONS.md#d18)): for a collection whose exact point count differs from its state, it sweeps every point by id and every page of the applied snapshot's store, deletes what should not exist, rewrites what is not provably right, is checkpointed in `repair_*` state fields, and ends on the exact count, which it records. |
| Maintenance job | `maintain.py`, `maintenance_record.py`, `wiki-mirror-maintain.{service,timer}` | Every 15 minutes, as `wikimirror-sync`: reads Qdrant's systemd unit and memory, resumes a paused (`grey`) mirror collection, keeps the semantic collection's live settings equal to the constants in `embed.py`, deletes the keyword rollback copy 48 hours after a swap ([D23](DECISIONS.md#d23)), takes the exact point counts of the two served collections (about every 12 hours, after a Qdrant restart, and when a state's promise changes; the `counts` of the record, which health compares with the states, [D18](DECISIONS.md#d18)), and writes `state/maintenance.json` for health and `wiki-mirror status`. |
| Serving | `serving.py` | Holds the (collection, store) pair currently served, follows the alias and the index state, and hands requests a lease so a swap never closes a store under a reader. It also pairs the semantic index with the served store (usable only for the same snapshot) and keeps the plain reason when it is not. |
| Search | `search.py` | The three search modes (`lexical`, `semantic`, `hybrid`) behind one result shape: query encoding, passage ranking from one or both collections, reciprocal rank fusion keyed on (point id, `text_hash`), article folding, exact-title priority, snippets cut from the store, windowed article reads. It admits at most 16 index queries at once and refuses the rest as busy after 2 seconds ([API.md](API.md#limits-and-logging)). |
| Query embedding | `query_embed.py` | A synchronous client that embeds one question through the embedding server, with the model and vector length the semantic index recorded in its state. One typed error, no retries, a 3 s connect and 15 s read timeout, one shared HTTP client, at most four embeddings at once and a 30 s pause after three unanswered calls in a row, the API's own key from `EMBEDDING_API_KEY`. |
| API and MCP door | `api.py`, `mcp_server.py`, `keys.py` | FastAPI app with a pure-ASGI guard in front: authentication, request ids, JSON errors. `/mcp` is the MCP SDK's Streamable HTTP endpoint behind the same guard. |
| Reader | `reader/` (`auth.py`, `pages.py`, `article.py`, `prefs.py`, `forms.py`, `templating.py`, `templates/`, `static/`) | Web pages under `/reader/` in the API process: sign-in, search, search lab, article pages (the cleaned HTML of the pages file, or the stored text), the image route, settings. Jinja2 templates, autoescaped; no JavaScript; reads the store, the index, the pages file and the image cache, writes nothing ([D19](DECISIONS.md#d19), [D21](DECISIONS.md#d21), [D22](DECISIONS.md#d22)). |
| Page cleaner | `pagehtml.py` | Turns one record's Parsoid HTML into the fragment the reader sends: an allow-list that writes every element, attribute and address itself. A security control. `CLEANER_VERSION` is recorded in each pages file, and the reader refuses one below `MIN_SERVED_CLEANER_VERSION`. |
| Pages file | `pagestore.py` | The per-snapshot SQLite file of cleaned pages, `articles/<identifier>_<yyyymmdd>.pages`, with its own schema version (the store's schema and `deploy/FORMAT` do not change). Kept and deleted with its snapshot's article store. |
| Pages pass | `pagebuild.py`, `wiki-mirror-pages.service` | Cleans a snapshot's chunk archives into its pages file ([below](#the-pages-pass)). |
| Image addresses | `mediaurl.py` | The one grammar for a Wikimedia image address, shared by the cleaner, the reader's image route and the fetcher. |
| Image fetcher | `mediacache.py`, `wiki-mirror-media.service` | A process of its own (`wikimirror-media`): told over a local datagram socket what was viewed, downloads at most one image a second into the cache, keeps it under `media_cache_gb`, re-checks old copies and publishes counts to `media/stats.json`. The same module holds the API's side (`MediaNotifier`, `read_cached`, `read_media_stats`) ([D22](DECISIONS.md#d22)). |
| CLI | `__main__.py`, `deploy/wiki-mirror` | `python -m wiki_mirror <download|parse|index|build|embed|pages|media|maintain|serve|status|key>` (`embed` takes `--full`, `--dry-run`, `--catch-up-only` or `--repair`, and `--repair` takes `--dry-run`); `wiki-mirror` is the operator wrapper (`wiki-mirror embed-now [--dry-run|--full|--repair [--dry-run]]`, `wiki-mirror pages-now`). |
| Update path | `deploy/update.sh`, `update_record.py` | Self-update from `main` (nightly, if the operator opted in) with a format guard and rollback; writes `state/update.json`. |

DESIGN.md sections: the article store and index in [§5](DESIGN.md#5-the-design), the Enterprise snapshot in
[§2](DESIGN.md#2-what-wikimedia-publishes-checked-2026-10-16) and [§11](DESIGN.md#11-w0-what-the-box-and-the-account-turned-out-to-be-2026-10-16).

### The build, stage by stage

`python -m wiki_mirror build` is `download`, then `parse`, then `index`. Each stage is a separate
command too, for resuming a failed one by hand.

* **One build at a time.** All stages hold a non-blocking `flock` on `state/build.lock`. A second build exits 1
  with "a build is already running" and changes nothing. The nightly update takes the same lock.
* **Checkpointed.** A download resumes from its `.part` file, a parse skips chunks the store already holds, the
  index resumes after the last page id fully loaded (`state/index_lexical_<born>.json`).
* **Failure shows.** Any exception ends with `phase="failed"` and a short, secret-free error in
  `state/build.json`, which health and `wiki-mirror status` read.
* **A damaged chunk is deleted**, with its `.etag`, so the next run downloads it again.
* **Disk floor.** Before creating a store or a collection, the build checks free space against
  `min_free_disk_gb` (20).
* **Cleanup.** Before a build creates its collection, it deletes Qdrant's other keyword collections that are not
  serving (the debris of a failed build, and the previous way back), so Qdrant holds at most two keyword indexes
  ([D11](DECISIONS.md#d11)). It does so only when the alias target is one the API can serve; with the alias missing
  or its target not servable it deletes nothing. The way back a swap keeps is also deleted by the maintenance job 48
  hours after the swap ([D23](DECISIONS.md#d23)). After the alias swap, article stores and index states older than
  the serving snapshot and the one kept as the way back are deleted, and so are Qdrant's superseded collections,
  except the article store the semantic index is paired with (the `applied_snapshot` of the collection behind the
  alias `wikipedia_semantic`, [D13](DECISIONS.md#d13)); if Qdrant cannot say where that alias points, no local file
  is deleted.

### The embedding run

`python -m wiki_mirror embed`, run as `wiki-mirror-embed.service` (user `wikimirror-sync`, started by `wiki-mirror
embed-now` and, with `--catch-up-only`, by `OnSuccess=` of the build unit after each successful build
([D15](DECISIONS.md#d15)); never enabled and with no timer, so a reboot does not restart it). It does not touch
Qdrant's memory cap (28G outside builds, [D17](DECISIONS.md#d17)), and a catch-up's process exits when verify and
settle are done; it does not wait for the collection to be `green`. It reads the store the live keyword
collection serves, and `catchup.choose_mode` decides what that takes. A **full run** (the first run, an unfinished
one, or `embed --full`) writes `wikipedia_semantic_<born>` and `state/index_semantic_<born>.json`, and at the end
switches HNSW on and moves the alias `wikipedia_semantic`. A **catch-up** (every month after the first) changes that
collection in place and moves only its state's `applied_snapshot`, and **nothing** is the answer when the collection
already reflects the served snapshot. `embed --dry-run` plans a catch-up and prints its counts without writing
anything. It is not part of `build`.

* **Same lock, same discipline.** It holds `state/build.lock`, so a build or the nightly update waits. It never
  writes `build.json`, so a failing embedding run does not turn health `degraded`.
* **The checkpoint rule.** Windows are upserted in page-id order; `last_page_id` moves only after Qdrant confirms the
  upsert, and the state file is written atomically. Every article at or below it is fully in Qdrant.
* **A resume is checked twice:** the recorded chunker, model, dimensions and text form against the running ones, and
  the number of points at or below the checkpoint against the state's count. A mismatch (a lost write-ahead log tail
  after a power loss) steps the checkpoint back and rewrites the state before embedding resumes.
* **No state, no deletion.** A collection without a usable state file is refused, never deleted. A state file
  without its collection starts over.
* **A catch-up is checkpointed too, and ends stricter.** Its state records the target, the phase (`apply`, then
  `verify`), the last page applied and the expected point count. Verify has no checkpoint and a 60 s settle precedes
  the final count, so a write lost in a power cut cannot be recorded as done.
* **A refusal is exit 2**, not retried by the unit: the safety valve (more than 40% of the articles changed), the
  embed trip, a point count that is not the state's, a Qdrant older than 1.12.5 ([D18](DECISIONS.md#d18)), a missing
  store of the applied snapshot, settings that differ from the collection's, a keyword index older than the semantic
  one, or a verify that failed twice. The message
  names the way out, usually `embed --full`.
* **Runs unattended** after each successful monthly build ([D15](DECISIONS.md#d15)). Which search mode is the default,
  and how far the catch-up has been exercised on the box: [ROADMAP.md](ROADMAP.md#where-it-is-now) (see also "Search
  modes" below).

The operator's view is in [OPERATIONS.md](OPERATIONS.md#the-semantic-index-w2-the-first-embedding-run); the design in
[DESIGN.md §12.5](DESIGN.md#125-first-semantic-build-w2).

### The pages pass

`python -m wiki_mirror pages`, run as `wiki-mirror-pages.service` (user `wikimirror-sync`, never enabled, no timer),
fills the web reader's pages file for the newest snapshot that has a finished keyword index and a complete article
store ([D21](DECISIONS.md#d21)). It reads that snapshot's chunk archives on the NAS, cleans each record in
`parse_workers` processes and writes from one. The first pass is the operator's (`wiki-mirror pages-now`). After
that, the catch-up's unit starts one when it ends in success or in a refusal, once `state/pages.json` exists, so the
monthly order is build, catch-up, pages. The first pass over a whole snapshot (2026-12-30, 7,272,064 pages) took
4 h 41 min with five workers and left a file of 51.0 GB; two are normally kept (about 100 GB from the second month).

* **Same lock.** It holds `state/build.lock`, so a build and the nightly update wait.
* **Checkpointed per chunk.** The file is written as `.pages.building` and renamed when every chunk is in. A run
  resumes an unfinished file of the same snapshot and cleaner version. A finished file of the same snapshot and
  cleaner version is left untouched.
* **Its own state.** `state/pages.json` says how far it is. It never writes `build.json` or opens the article store,
  so a failed pass leaves search and health as they were and the reader on the text view. It never deletes a chunk
  archive.
* **No network and no credentials.** The unit has a private network namespace, may open only Unix sockets and cannot
  see the two credential files.
* **No automatic retry.** The unit has no `Restart=` and a 12 h start timeout.

The operator's view is in [OPERATIONS.md](OPERATIONS.md#article-pages).

### The maintenance job

`python -m wiki_mirror maintain`, run every 15 minutes by `wiki-mirror-maintain.timer` as the oneshot
`wiki-mirror-maintain.service` (user `wikimirror-sync`, `MemoryMax=256M`, ordered after Qdrant but not requiring it,
no `Restart=`: the timer is the retry). It was added with [D8](DECISIONS.md#d8), after Qdrant was restarted from an
out-of-memory kill and its semantic collection sat paused unnoticed.

* **What a run does.** Reads the previous record and Qdrant's unit (`systemctl show`, and `anon` and `max` from the
  unit's cgroup `memory.stat` and `memory.max`); marks a killed build `failed` (below); lists the `wikipedia_lexical_*` and `wikipedia_semantic_*`
  collections; resumes any that is `grey` with an empty optimizers update; reconciles the collection behind the
  `wikipedia_semantic` alias to `embed`'s constants, sending only what differs; takes the exact counts that are due;
  once the build state has said `serving` for the alias's snapshot for 48 hours, and the serving collection is
  healthy and counted as its state promises, deletes the keyword collections born before it, holding the build lock
  meanwhile (`index.delete_rollback_copies`, [D23](DECISIONS.md#d23)); writes the record.
* **The record.** `state/maintenance.json` (`maintenance_record.py`, schema 3), written atomically, group-readable.
  Reading never fails and never guesses: a missing, malformed or other-schema file reads as no record. Health returns
  it as `maintenance` and turns `degraded` when it is more than 60 minutes old, when Qdrant was restarted after a
  failure within 24 hours, when Qdrant's anonymous memory is above 90% of its cap, or when a `counts` entry (a served
  collection's exact point count beside the number its state promised, schema 3, [D18](DECISIONS.md#d18)) differs. The
  promise is read with `index.recorded_passages` (keyword) and `embed.semantic_recorded_passages` (semantic); health
  never counts itself.
* **Settings wait for a safe moment.** A graph or binary-copy placement change makes Qdrant rebuild every segment's
  graph, and a change of the segment size cap ([D9](DECISIONS.md#d9)) makes it merge and rewrite them, so either is
  sent only when the collection's embedding run is complete, the collection is not `red`, the build lock is free
  (probed, not held) and the disk has its floor plus the room the merges need. Otherwise the record's problems say
  what it waits for.
* **A killed build is marked `failed`.** A build killed by a signal never writes its own failure, so `build.json`
  would say `downloading`, `parsing` or `indexing` for ever (on 2026-11-02 that hid a dead build for 25 days). Only
  in those phases, the job tries the build lock without waiting; if it is free, it rewrites the state as `failed`
  while holding the lock, so a build cannot start between the check and the write. Every other phase costs one file
  read and never touches the lock. A kill in the instant between the alias swap and the `serving` write is marked
  `failed` too, with the new index already serving; the next build's resume clears it. Accepted: that window is a
  few milliseconds.
* **The code is the truth** for the semantic settings: a hand change is put back on the next run.
* **It never stops the record.** A source it cannot read becomes an empty field and a problem sentence; exit 1 only
  when the record cannot be written. It starts no embedding run, build or update; the only build file it writes is
  the state of a killed build.

The operator's view is in [OPERATIONS.md](OPERATIONS.md#the-maintenance-job); the design in
[DESIGN.md §12.5](DESIGN.md#125-first-semantic-build-w2).

## Data layout

Paths are inside the container. The defaults are in `config.py` and can be changed in `mirror.yaml`.

| Path | Holds | Disk | Backed up |
|---|---|---|---|
| `/mnt/wikipedia/snapshots/<identifier>_<yyyymmdd>/` | Downloaded Enterprise chunks (`.tar.gz`, about 151 GB), `.etag` sidecars, `snapshot.json`. Two kept (`retain_snapshots`). | Bulk storage mounted at `/mnt/wikipedia` (NFS from a NAS, bind-mounted by the Proxmox host, or a bind-mounted local directory) | No: re-downloadable |
| `/var/lib/wiki-mirror/articles/<identifier>_<yyyymmdd>.db` | The article store, 25 GB for the 2026-10-01 snapshot | Local (NVMe) | No: rebuildable from the snapshot |
| `/var/lib/wiki-mirror/articles/<identifier>_<yyyymmdd>.pages` | The reader's pages file for that snapshot, 51.0 GB (measured 2026-12-30); `.pages.building` while a pass writes it | Local | No: rebuildable from the chunks |
| `/var/lib/wiki-mirror/media/` | The image cache: `files/<kk>/<key>` (the copies, up to `media_cache_gb`), `index.db` (what the fetcher knows of them, mode 0600), `stats.json` (counts for the settings page). Owned by `wikimirror-media`; the API can read, not write | Local | No: filled again as articles are viewed |
| `/run/wiki-mirror-media/notify.sock` | The fetcher's datagram socket, made while its unit runs | Memory | No |
| `/var/lib/wiki-mirror/qdrant/` | Qdrant storage (37 GB for the keyword index) | Local | No: rebuildable |
| `/var/lib/wiki-mirror/state/` | `build.json`, `build.lock`, `index_lexical_<born>.json` (index state and checkpoint), `index_semantic_<born>.json` (the embedding run's state and checkpoint), `catchup_<born>_<A>_<T>.list` (a catch-up's
change list), `semantic_progress.json` (how far a running embedding run, catch-up or repair has got; advisory, removed when the run completes), `pages.json` (the pages pass's state), `enterprise_budget.json`, `update.json`, `maintenance.json` (the maintenance job's last record) | Local | Should be: losing an index state file takes search down until it is restored (DESIGN.md §12.8) |
| `/var/lib/wiki-mirror/tmp/` | The parse spool | Local | No |
| `/etc/wiki-mirror/` | `mirror.yaml`, `mirror.env` (the primary key), `enterprise.env` (Enterprise sign-in), `clients.json` (key hashes), `qdrant.yaml` | Local | Config only; never in git |
| `/opt/wiki-mirror/` | The git checkout and its venv, root-owned | Local | No |

The article store and Qdrant must stay on local disk, never on the NAS: SQLite locking and Qdrant's memory-mapped
files both misbehave on network filesystems. The NAS holds only the downloaded snapshots, which are read
sequentially once per build.

### The article store

Table `articles`: `page_id` (primary key), `title`, `title_fold`, `revision_id`, `revision_time`, `categories`,
`is_disambiguation`, `license`, `abstract`, `text` (zstd), `chars`, `text_hash` (first 8 bytes of the SHA-256 of
the plain text). Table `redirects` maps folded aliases to page ids, so "Einstein" finds "Albert Einstein". `meta`
holds the snapshot description, the schema version (2) and `parser_version`. The 2026-10-01 snapshot has
7,245,149 articles and 30.0 billion characters of text.

## The index: two collections, shared point ids

The keyword index is a Qdrant collection `wikipedia_lexical_<born>`, where `<born>` is the date of the snapshot
it was first built from, behind the alias `wikipedia_lexical`. The semantic index (W2) is a second collection,
`wikipedia_semantic_<born>`, behind `wikipedia_semantic`, which the `semantic` and `hybrid` search modes read. Reasons for two collections
rather than one with both vectors are in [DESIGN.md §12.2](DESIGN.md#122-the-four-decisions-in-this-plan).

* **Point id** = `page_id * 10000 + chunk`, the same in both collections (`records.passage_point_id`). Re-running
  over an article overwrites its own points, which is what makes resume and in-place updates safe.
* **Payload** has no text: `page_id`, `revision_id`, `chunk`, `section`, `disambiguation`, `text_hash` (semantic points also
  carry `embed_hash`, [D14](DECISIONS.md#d14)). The store
  serves the text, which keeps the index tens of GB smaller. A snippet is made by re-cutting the stored article
  with the same chunker and taking chunk `n`, so the index and the store must describe the same text.
* **Vectors.** The keyword collection has one sparse vector, `lexical`, 2^24 hashed dimensions, with Qdrant's IDF
  modifier. The semantic collection holds bge-m3 vectors (1,024 dimensions, cosine), float16 on disk with
  a binary-quantized copy and rescoring ([D1](DECISIONS.md#d1), [D5](DECISIONS.md#d5)); the copy and the HNSW graph
  are on disk too, not pinned in RAM ([D8](DECISIONS.md#d8)). Its `born` is the tag of
  the store it was embedded from, and its on-disk integer payload index on `page_id` serves both the resume check and
  the catch-up's per-page reads ([D14](DECISIONS.md#d14)).
* **Segments are capped** at 400,000 KB with one optimization at a time, so a merge fits in memory and a rewrite
  never needs a third of the disk free. Both came from OOM kills during the first build (DESIGN.md §12.8). (The
  semantic collection has its own: 10 GB segments, `SEMANTIC_MAX_SEGMENT_KB`, [D9](DECISIONS.md#d9) and DESIGN.md
  §12.5. Its setting allows two optimizations at a time, but Qdrant's CPU budget admits one job at a time on the whole
  node, [D17](DECISIONS.md#d17).)
* **The index state file** `state/index_lexical_<born>.json` records the build checkpoint, the chunker
  fingerprint (`v1:512/50`) and `applied_snapshot`: the snapshot whose store the passages were cut from. Serving
  pairs the collection with that snapshot's store. For the keyword index `applied_snapshot` equals `<born>` today; the planned monthly
  in-place update (W3, [ROADMAP.md](ROADMAP.md)) will move it without moving the alias. The semantic catch-up
  ([D14](DECISIONS.md#d14)) already does so for the semantic collection.
* **The semantic state file** `state/index_semantic_<born>.json` records the embedding run's checkpoint
  (`last_page_id`, with the article and passage counts), what the vectors are made of (chunker fingerprint, model,
  dimensions, text form), whether the run is `complete`, and `applied_snapshot` once it is; during a catch-up it also records the target, the
  phase and the expected point count, and during a repair the `repair_*` fields (phase, checkpoint and counters). A resume refuses to go on
  if the settings differ, and checks the passage count against Qdrant.

### Serving follows the data

`serving.ServedSnapshot` re-checks every 30 seconds where the alias points and what the index state says it
reflects, and opens the matching store read-only. A request holds a lease on one (collection, store) pair for its
whole life, so a swap in the middle of a request is harmless and the old store is closed when its last lease
ends. No restart is needed after a build. If the new store cannot be opened, or the collection has no usable
index state, the old pair keeps serving and health says `degraded`.

A search never mixes snapshots. It queries the concrete collection it was paired with, not the alias, and drops
a hit whose `text_hash` differs from the stored article's (logged with the page id only).

The semantic index is paired with the served store in the same looks, and never raises. It is usable only when its
alias exists, its state is readable and `complete`, no catch-up is pending in it, its `applied_snapshot` is the
served store's, it was cut by this code's chunker, `embedding_url` is set and Qdrant has nothing significant left to index in it: the collection is
`green`, or `yellow` or `grey` with at most 50,000 points in unindexed (`plain`) segments, read from Qdrant's telemetry
(for about 1 to 2 hours after a catch-up there are more; a `red` one is never paired; it is re-judged on every look and
pairs by itself, [D17](DECISIONS.md#d17)). Otherwise `semantic` and `hybrid` are unavailable with one plain reason
(health shows it), and `lexical` carries on. After a monthly build this is the normal state until the semantic
catch-up ([ROADMAP.md](ROADMAP.md#the-semantic-catch-up); it starts by itself after each build, D15): the lexical index moves to the
new snapshot at once, and the semantic one stays on the old. While the catch-up runs the reason says so, whichever
snapshot is served, because its points hold both months.

### Search modes

`POST /v1/wiki/search` and the `wiki_search` tool take `mode` ([D10](DECISIONS.md#d10)): `lexical` (the default),
`semantic` or `hybrid`. All three go through one path in `WikiSearch.search`: get ranked passages (the keyword query,
the dense query for the embedded question, or both), turn them into one best passage per article, then apply the
same exact-title-first rule, disambiguation ordering, store and `text_hash` check, and snippet. So the reply has one
shape in every mode, and only `score` differs in meaning. `hybrid` fuses passages with reciprocal rank fusion (k=60,
equal weights, untuned) keyed on (point id, `text_hash`) before folding. A mode that cannot be served raises, and the
API answers `503 semantic_unavailable`; there is no fallback to keyword results.

The question is embedded by the API process itself (`query_embed.py`): the model and length come from the semantic
index's state, the key is the API's own (`EMBEDDING_API_KEY` in `mirror.env`), and the request goes to
`embedding_url` only.

### What forces a rebuild

The chunker, the store schema, the index format and the parser version are all part of the stored data's
contract. `deploy/FORMAT` records the first three (`store=2 chunker=v1:512/50 index=1`) and a test
keeps it equal to the code. [DESIGN.md §12.7](DESIGN.md#127-what-forces-a-full-rebuild) lists what each change
rebuilds. The `src/wiki_mirror/text/` package (chunker and sparse encoder) must stay
byte-identical, or the keyword index and every snippet cut from it drift apart.

## The API and MCP door

`api.create_app` builds one FastAPI app. The REST routes are `/v1/wiki/search`, `/v1/wiki/article` and
`/v1/wiki/health`; `/mcp` is a plain route to the MCP SDK's ASGI endpoint (not a mount, which would redirect
`/mcp` to `/mcp/`). Both doors call the same `WikiSearch` methods, so a result is the same through either. The
wire contract is in [API.md](API.md) and [MCP.md](MCP.md).

* **`_Guard`** is a pure ASGI middleware, not `BaseHTTPMiddleware`, so it can sit in front of a transport that
  owns its tasks and streaming. It refuses every non-HTTP scope, authenticates before request validation (so an
  unauthenticated caller cannot learn which paths exist), sets the request id, and turns an escaped exception
  into a JSON 500.
* **The MCP endpoint** is stateless, answers with JSON rather than an event stream, accepts POST only (GET gets
  405, so no agent holds a standing stream open across restarts), and has the SDK's DNS-rebinding host check
  switched off on purpose: this service trusts only the key, and a host list would reject legitimate callers
  using a name or address not on it.
* **Health** is computed from the build state, the alias and the open store. `degraded` means a failed last build,
  a snapshot older than 40 days, a differently-chunked index, no usable index state, an unopenable store,
  Qdrant not answering, or one of the six causes the maintenance record adds (a record more than 60 minutes old, a
  Qdrant restart after a failure within 24 hours, Qdrant above 90% of its memory cap, a collection held by the
  crash-loop guard, Qdrant's unit unreadable or not installed, a served collection holding another number of points
  than its state says: count drift, [D18](DECISIONS.md#d18)), or one of the five causes
  the update record and the build state add ([D12](DECISIONS.md#d12): the last code update `held`, `failed` or
  `rolled_back`, updates deferred for more than 4 days, a running build that has not stamped its state for 12
  hours), or a complete semantic index more than 2 days behind the snapshot served ([D15](DECISIONS.md#d15)), or a
  repair left pending with no write for 2 hours ([D18](DECISIONS.md#d18)).
  `reasons` lists them, and `status` is the one field a monitor needs ([OPERATIONS.md](OPERATIONS.md#alerts)).
  The report also carries `semantic` (the semantic collection as Qdrant reports it now, with `searchable_reason`),
  `search_modes` (the modes a search can use now) and `maintenance` (the record); none changes the status by itself.

### The reader

`create_app` includes the reader's two routers (`reader.auth.build_auth_router`, then
`reader.pages.build_pages_router`, whose last route catches unknown reader addresses), so its pages sit behind the same
`_Guard` as the API. There is no second search path: a page leases the served (collection, store) pair and calls the
same `WikiSearch` as REST and MCP, and the settings page shows a selection of the same health report.

* **Automatic search** ([D20](DECISIONS.md#d20)). By default a reader search runs `hybrid` and, when that raises
  `SemanticUnavailableError`, runs `lexical` under the same lease and shows the reason above the results. The
  choice lives in `reader/pages.py` and the `auto` value in `reader/prefs.py`; `search.py` has no such mode, and a
  mode named outright is never replaced.

* **The guard's two doors.** A bearer header works everywhere. On `/reader` paths the key may also come in the
  `wm_reader` cookie; sign-in, sign-out and `/reader/static/` need none; a `GET` or `HEAD` without a key is redirected
  to sign-in; and any other method whose `Origin` is not this service is refused (403) before a key is looked at.
* **Every page is made by `templating.render`**, which adds the security headers. `store.random_title` serves "Random
  article" by primary-key lookups.
* **Two views of an article** ([D21](DECISIONS.md#d21)). The page view sends the stored HTML from the pages file, and
  only when that page is of the revision the article store holds and was written by a cleaner still served. Otherwise,
  and with `?view=text`, the text view is shaped from the stored plain text (`reader/article.py`) into values that the
  templates escape, with a line saying why when there is no page to show.
* **The image route** ([D22](DECISIONS.md#d22)) serves the cache's copy of an image or redirects the browser to
  Wikimedia; the serving process never fetches one. It tells the fetcher about an image load, never about a navigation,
  because another site can cause a navigation (`reader/pages.py`, `_is_image_fetch`).
* **The policy is chosen per page.** Only the page view, and only with the browser's images setting on "on", admits
  `upload.wikimedia.org` and `thumb.wikimedia.org` as image sources. Every other page keeps `img-src 'self'`.
* **Nothing is stored on the box by the API process.** There is no session store (the cookie holds the client key) and
  preferences are in the browser's `wm_prefs` cookie.

The wire contract is in [API.md](API.md#the-reader). The page view and the image fetcher both run on the
maintainer's box since 2026-12-30 ([ROADMAP.md](ROADMAP.md#the-reader)).

## The update path

`wiki-mirror-update.timer` runs `update.sh --unattended` at 02:20 local time ([D4](DECISIONS.md#d4)); the container's time zone decides when that is.
It fetches `main`, defers while a build runs, holds a commit that changes `FORMAT` over built data, fast-forwards,
reinstalls the package under the pins in `constraints.txt`, syncs the systemd units, restarts the API (not Qdrant,
not a build), waits for health, and rolls back if the new commit does not come up. Every run writes
`state/update.json`, shown on health as `update`. The operator's view of this is in
[OPERATIONS.md](OPERATIONS.md#the-nightly-update).

The update installs the pages and image-fetcher units but enables neither and creates no user or firewall rule. It
restarts a running image fetcher (`try-restart`) after a healthy update and after a rollback; a restart that fails is
noted in the record and fails nothing. It never restarts the pages pass. Once `state/pages.json` exists, each monthly catch-up starts the pages pass, so the monthly order is
build, catch-up, pages.

Consequence for developers: **whatever is on `main` reaches the box within a day.** See [CLAUDE.md](../CLAUDE.md).

## Security posture

Details and the reasoning are in [DESIGN.md §6](DESIGN.md#6-security).

* **Egress is per Unix user, not per address.** Enterprise downloads redirect (307) to presigned S3 URLs whose
  addresses rotate, so an address allowlist cannot work. nftables (`deploy/nftables/`) lets only
  `wikimirror-sync` open HTTPS to the internet, plus, when set, the optional embedding server (its address and port come from
  `/etc/wiki-mirror/site.env`) for the semantic index's embedding job (W2). `qdrant` gets nothing. `wikimirror` (the
  API) gets one connection and no more: to that embedding server's host and port, to embed a semantic question
  ([D10](DECISIONS.md#d10)). It still cannot reach the internet, but a flaw in the code that serves untrusted text
  could now reach that one server, which is why the rule is narrow, the key is the API's own and the reply is
  validated (length, finite numbers).
  `root` gets 80/443 and git-over-SSH to GitHub for installs and updates, `_apt` gets 80/443 over IPv4 for
  package fetches, and DNS goes to the LAN resolver only. Refused egress is rejected (fails at once, counted in
  `service_refused` / `out_refused`) rather than dropped, so a block is a fast error, not a hang.
* **The image fetcher is a third identity with egress** ([D22](DECISIONS.md#d22)). `wikimirror-media` may open tcp
  443 to Wikimedia's public IPv4 networks without the Cloud Services half-prefix (`185.15.56.0/23`), beside the DNS,
  NTP and LAN ping every user has. On loopback it may reach only DNS (port 53), so neither Qdrant (which has no
  authentication) nor the API port; those refusals are counted in `service_refused`. It holds no key and
  reads no credentials file. Through the group `wikimirror` it can read the settings file, the key hashes and the
  article data. The API tells it what to fetch over a local socket, which is not network egress, and reads its cache
  without following links.
* **The pages pass has no network.** It parses HTML anyone can edit as `wikimirror-sync`, the identity that may reach
  the internet, so its unit has a private network namespace and hides the credential files
  ([D21](DECISIONS.md#d21)).
* **One value reaches a template as markup:** an article's stored page, which `pagehtml.py` wrote from an allow-list.
  Everything else is autoescaped.
* **Input** is SSH and :8300 from the site's LAN (`LAN_CIDR` in `site.env`), nothing else. Qdrant listens on
  loopback only, and the config validator refuses any other URL.
* **The ruleset is a template; the site's addresses are not in the repository.** `deploy/nftables/wiki-mirror.nft`
  has three placeholders in its `define` lines. `install.sh` reads `/etc/wiki-mirror/site.env` as data (never
  sourced), accepts only a valid IPv4 network, an IPv4 address and a port, substitutes them, and checks the whole
  ruleset with `nft -c` before applying it. `update.sh` renders the same way to report a firewall change
  ([D6](DECISIONS.md#d6)).
* **Bearer keys, one per client.** The primary key (client name `primary`) is `WIKI_MIRROR_API_KEY` in `mirror.env`
  (root, 0600, read by systemd). Every other client's key is a SHA-256 hash in `clients.json` (root:wikimirror 0640), so the API can
  check keys and cannot learn one. Keys are 48 random bytes (288 bits), so a plain hash is enough; the check
  compares the presented hash against every stored hash without stopping at the first match. The file is
  re-read when it changes, so a key added or revoked takes effect within about five seconds. See
  [API.md](API.md#client-keys).
* **The reader's cookie** ([D19](DECISIONS.md#d19)). A browser holds a client key in `wm_reader` (`HttpOnly`,
  `SameSite=Lax`, `Path=/reader`, `Secure` only over https), accepted on `/reader` paths only. The primary key is
  refused, at sign-in and in a cookie. Only sign-in, sign-out and the static files are public. Cross-origin form posts
  are refused, and `next` after sign-in stays inside `/reader/`. Every page carries a `Content-Security-Policy` that
  allows no script (`default-src 'none'`), `nosniff`, `Referrer-Policy: same-origin` and `no-store`. Wikipedia text
  reaches a page only through autoescaped templates, or as the cleaned page above. Accepted: over plain HTTP the cookie crosses the LAN in clear;
  it is a full client key; and browsers do not separate cookies by port.
* **The Enterprise sign-in** (`enterprise.env`) is readable by `wikimirror-sync` only. The API process never holds it.
  The access token is never sent to the presigned S3 URL (S3 answers 400), and the presigned URL is never logged:
  its query string is a credential.
* **No secrets in logs.** Query text is never logged, only its length and the result count; the uvicorn access
  log is off because it would print the query string of article reads; errors carry field names, never values.
  No key or hash is printed except the new key from `wiki-mirror key add`, once.
* **Process isolation.** Both services run `python -I` (no environment variables, user site or working directory
  on `sys.path`), the API from `/`. The checkout is root-owned, so no service account can change the code it runs.
* **Wikipedia text is untrusted.** Anyone can edit it. Replies and MCP tool descriptions say so, and say to cite
  the revision link and keep the CC BY-SA 4.0 attribution.
