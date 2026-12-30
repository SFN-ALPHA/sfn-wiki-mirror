# Changelog

All notable changes are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- **The keyword rollback copy is deleted 48 hours after a new index starts serving**, by the maintenance job, instead
  of staying loaded until the next monthly build. Loaded, it took the semantic index's cache: on the reference box on
  2026-12-30 a semantic search took a median 2.76 s with it and 272 ms without
  ([D23](docs/DECISIONS.md#d23)). Qdrant was restarted after the deletion that day, so whether it frees a deleted
  collection's memory without a restart is not measured yet. The copy is kept while the serving index is in doubt.
  After the 48 hours there is no instant way back from a bad keyword index.
- **The maintenance unit's time limit is 10 minutes**, up from 5.

### Fixed

- **A snapshot indexed again after its collection was deleted could go live empty.** A build that died before its first
  checkpoint was resumed from the old, `complete` index state and swapped the new collection in with no points. The
  state is now removed before the collection is created.
- **Search refuses overload instead of collapsing under it.** At most 16 index queries of searches run at once; a
  search that gets no slot within 2 seconds is `503 search_busy` (a tool error over MCP, a busy page in the reader),
  and Qdrant is told to give up on a query after 5 seconds, so it stops working on answers nobody waits for. In a load
  test on the reference box on 2026-12-30, with two Qdrant search threads, 16 keyword searches in flight all
  succeeded, while 32 failed 56% and 128 failed them all, with queries queued for 17 to 31 seconds inside Qdrant
  ([docs/API.md](docs/API.md#limits-and-logging)).
- **Qdrant searches on 8 threads, not 2** (`deploy/qdrant.yaml`). With 2, keyword search on the 6-core reference box
  levelled off at 6.7 a second with four cores idle; with 8 it reached 27 to 31 a second
  ([docs/BENCHMARKS.md](docs/BENCHMARKS.md)). An installed box keeps the `qdrant.yaml` it has: edit
  `max_search_threads` there and restart Qdrant, or run the installer with `--adopt-config`.

### Added

- **`tools/wiki_bench.py`, a load benchmark** over the HTTP API: searches one at a time and at rising numbers in
  flight, article reads and three multi-call tasks, always with queries the index has not seen. Its results hold no
  query text, title, page id, key or address.

### Documented

- **[docs/BENCHMARKS.md](docs/BENCHMARKS.md): how fast the mirror answers**, measured on the reference box on
  2026-12-30, with the comparison against the limits Wikipedia publishes for its own API: about 30 keyword searches,
  23 semantic searches or 500 whole articles a second, against 200 requests a minute. The "27 ms per keyword search"
  the docs used to quote was a repeated query's time; a new one takes 60 to 90 ms.
- **The reference box has 6 cores, not 24.** The container has had a hard limit of 6 since 2026-12-17 and reports 36
  threads from inside; the docs' "24 vCPU" was never its limit.

- **The first pages pass ran on the reference box on 2026-12-30**, and its measurements replace the estimates of
  0.4.0 throughout the docs: 4 h 41 min with five workers (estimated at 3 hours), 7,272,064 pages, and a pages file
  of 51.0 GB (estimated at 60), so about 100 GB for the two snapshots normally kept. The pass is limited by CPU, not
  memory ([docs/OPERATIONS.md](docs/OPERATIONS.md#article-pages), [D21](docs/DECISIONS.md#d21)).
- **The image fetcher runs there since 2026-12-30.** Its firewall rule was checked first: as the fetcher's user,
  Qdrant on loopback and an outside host were refused and Wikimedia's image host was reached. Then, with a contact
  set, the first image asked for was redirected to Wikimedia and the same request eight seconds later was answered
  from the box's copy; 20 files in the first four minutes, with no failure and no throttling
  ([D22](docs/DECISIONS.md#d22)).
- **The README's "Is it for you?" section is rewritten** around what the mirror does well, with one comparison
  against a live-API MCP server and Kiwix in place of the decision chart and the separate "How it compares" table.

## [0.4.0] - 2026-12-29

The reader shows real article pages and their images. Built and tested off the box only: no pages pass has run over a
whole snapshot, and the image fetcher has only talked to a test stand-in.

### Added

- **The page view** ([D21](docs/DECISIONS.md#d21), [docs/OPERATIONS.md](docs/OPERATIONS.md#article-pages)): the
  reader shows the article as Wikipedia renders it, with local links, tables, infobox and references, from a pages file
  of HTML cleaned through an allow-list, one per snapshot (about 60 GB each, an estimate; two snapshots are normally
  kept, so about 120 GB from the second month, and a third while the semantic index needs an older store).
  `?view=text` keeps the stored-text view. Not a `deploy/FORMAT` change.
- **`wiki-mirror pages-now` and `wiki-mirror-pages.service`**: the pass that builds the pages file (about 3 hours, an
  estimate), with no network and no credentials, resumable per chunk. The first pass is the operator's.
- **Images** ([D22](docs/DECISIONS.md#d22), [docs/OPERATIONS.md](docs/OPERATIONS.md#images)): the browser loads them
  from Wikimedia, and `wiki-mirror-media.service` keeps copies of the ones viewed, at one request a second. A browser
  setting ("Images": local and Wikimedia, local only, none), two tools (refresh an article's images, re-check all) and
  counts on the settings page. `wiki-mirror logs pages|media` and two new lines in `wiki-mirror status`.
- **Three settings**: `media_contact` (unset keeps the fetcher off), `media_cache_gb` (20) and `media_socket`.

### Changed

- **The monthly order is build, semantic catch-up, pages pass** (the pages pass only once a first one has been run).
  `build-now` and `embed-now` refuse while a pages pass runs.
- **A box installed earlier must re-run `install.sh`** for the image fetcher: the nightly update brings the code and
  units, not the user, directory or firewall rule.
- **The nightly update restarts a running image fetcher**, after a healthy update and after a rollback; a restart that
  fails is noted in the update record and fails nothing.

### Security

- **A new identity with egress**, `wikimirror-media`: tcp 443 to Wikimedia's public IPv4 networks, without the half of
  `185.15.56.0/22` that holds Wikimedia Cloud Services; on loopback only DNS.
- **The cleaner, the page view, the image route, the fetcher and the firewall rule** were each reviewed independently
  before merging.

### Documented

- **The README shows how an article reaches the browser**: a diagram of the page view and the image route, the three
  image settings, and the pages pass in the monthly cycle. Its screenshots show the page view with an image loaded
  from Wikimedia.
- Decisions [D21](docs/DECISIONS.md#d21) and [D22](docs/DECISIONS.md#d22), the operator's steps for pages and images
  ([docs/OPERATIONS.md](docs/OPERATIONS.md#the-reader)), the reader's routes ([docs/API.md](docs/API.md#the-reader)),
  the disk figures ([docs/SIZING.md](docs/SIZING.md)) and what is left to do on a box
  ([docs/ROADMAP.md](docs/ROADMAP.md#what-is-left-on-the-box)).

### Upgrading

`wiki-mirror update`, or the nightly update if you enabled it. Not a format change: no rebuild, and the reader works
as before until you do the rest. For real pages and local image copies: run `deploy/install.sh` again, set
`media_contact` in `/etc/wiki-mirror/mirror.yaml`, restart `wiki-mirror-media`, and start the first pages pass with
`wiki-mirror pages-now` ([docs/OPERATIONS.md](docs/OPERATIONS.md#article-pages)).

## [0.3.0] - 2026-12-29

Semantic and hybrid search, a monthly catch-up that keeps the semantic index current by itself, and a web reader for
people. The first full embedding run finished on 2026-10-22, and Qdrant was killed for memory the next night while
building the semantic index's graphs. The index now lives on disk, and a maintenance job keeps it healthy. The API
and MCP answer from the keyword index by default, with semantic and hybrid search as opt-in modes; the reader
searches automatically.

### Added

- **A web reader** at `http://<mirror-host>:8300/reader/` ([docs/OPERATIONS.md](docs/OPERATIONS.md#the-reader),
  [docs/API.md](docs/API.md#the-reader)): search, article pages from the stored text (infobox, data tables, contents
  sidebar), a search lab that runs one question through all three modes side by side, "Random article", and a settings
  page with per-browser preferences and the mirror's status. No JavaScript; nothing is written on the box. Links,
  references and images are planned ([docs/ROADMAP.md](docs/ROADMAP.md#the-reader)).
- **Automatic search in the reader** ([D20](docs/DECISIONS.md#d20)): one box and one button. A search runs `hybrid`
  and, when that cannot be served, shows keyword results under a line that says so and why. The mode radios, the mode
  tabs and the separate "Go" button are gone; a browser can still fix one method on the settings page, and a method
  fixed there is never replaced. The HTTP API and MCP are unchanged: their default stays `lexical` and they never fall
  back.
- **The semantic index's status, with percent complete and time remaining**, on the reader's settings page
  ([docs/OPERATIONS.md](docs/OPERATIONS.md#the-reader)) and in health as `semantic_progress`
  ([docs/API.md](docs/API.md#get-v1wikihealth)). The embedding run, the catch-up (apply and verify) and the repair
  now publish the figures of their progress line to `state/semantic_progress.json`: advisory, never able to fail a
  run, removed when the run completes, and reported as `stalled` when a run stops publishing for 10 minutes. It does
  not change `status`. Not a `deploy/FORMAT` change.
- **Browser sign-in with a dedicated key** ([D19](docs/DECISIONS.md#d19)): `wiki-mirror key add reader`, paste it at
  `/reader/sign-in`. The key is kept in a cookie honoured on `/reader` paths only; the primary key is refused.
  Sign-in, sign-out and the static files are the only paths open without a key.
- **A new error code, `forbidden`** (403): a form post to the reader from another origin
  ([docs/API.md](docs/API.md#errors)).
- **A new dependency, Jinja2** (with MarkupSafe), pinned in `deploy/constraints.txt`, for the reader's pages.
- **`wiki-mirror embed-now --repair [--dry-run]`** ([D18](docs/DECISIONS.md#d18),
  [docs/OPERATIONS.md](docs/OPERATIONS.md#a-point-count-that-differs-from-its-state)): brings the semantic collection
  back, in place and in hours, to exactly the points the article store of its `applied_snapshot` gives. It sweeps every
  point by id (a point's page is read from its id, never its payload), deletes what should not exist, rewrites what is not
  provably made from the passage's text, and ends on the exact count, which it records. It is checkpointed (`repair_*`
  state fields) and idempotent, refuses on a store whose article count is off by more than 1% and stops past 500,000
  embeddings or deletions. `--repair --dry-run` writes nothing and says what is wrong. Measured on the box on 2026-12-09
  (after Qdrant was moved to 1.12.6 by hand): about 2 hours (about 1,000 pages/s), 3,771 points deleted and 2,345
  re-embedded, ending on the expected count of 41,848,746, with health back to `ok`.
- **Count drift shows in health within the day** ([D18](docs/DECISIONS.md#d18)). The maintenance job takes the exact
  point count of the two served collections (every 12 hours, after each start of Qdrant, and when a state's promise
  changes), and health turns `degraded` with a fixed sentence when one differs from what its state says; the semantic
  sentence names `wiki-mirror embed-now --repair`. The maintenance record is schema 3 and carries `counts`
  ([docs/API.md](docs/API.md#get-v1wikihealth)). Health compares and never counts.
- **A repair that stopped shows in health** ([docs/API.md](docs/API.md#get-v1wikihealth)). While a repair is pending the
  state promises no count, so the count check cannot see the collection and a refused or killed repair would have left
  health `ok` for good. Health now turns `degraded` ("a repair of the semantic index was started and has written
  nothing for N hours ...") when the semantic state has `repair_phase` set and was last written more than
  `REPAIR_STALLED_HOURS` (2) ago; a running repair writes it every window.
- **The repair and the catch-up refuse a Qdrant older than 1.12.5** ([D18](docs/DECISIONS.md#d18)): exit 2, nothing
  written, with the version in the message; a version that is not `major.minor.patch` is refused too, and a dry run only
  warns. Qdrant 1.12.4 loses deletes and writes applied while a segment is optimized, so a run written into it would
  be exposed to the damage it repairs: upgrade first. Until the box is upgraded the catch-up after a monthly build
  refuses.
- **`wiki-mirror` is found from `pct enter`.** The installer and every update now also link the command at
  `/usr/sbin/wiki-mirror`, which is on the PATH of that shell (`/usr/local/bin` is not); an existing box gets the link
  at its next update. The `exec bash -l` workaround is gone from the docs.
- **The semantic catch-up** ([D14](docs/DECISIONS.md#d14), `catchup.py`,
  [docs/OPERATIONS.md](docs/OPERATIONS.md#the-monthly-catch-up)): `wiki-mirror embed` now decides by itself between a
  full run (the first run, an unfinished one, or `--full`), a catch-up and nothing, and a catch-up brings the existing
  semantic collection to the served snapshot **in place**, embedding only text that is new. Measured October to
  November: 12.25% of the articles changed, and of a changed page's new passages 76% keep their point, 4% move to
  another id and 20% need an embedding, so about 1.6 million embeddings and 2.6 hours a month instead of about 9.4
  million and 15. The diff reads the two article stores, Qdrant only per changed page; every point written carries a
  new payload field, `embed_hash` (not a `deploy/FORMAT` change). A safety valve (more than 40% of the articles
  changed) and an embed trip refuse, with exit 2 (`EmbedRefused`; the unit does not retry it) and no write; verify
  restarts from its first page and a 60 s settle precedes the final count. `wiki-mirror embed-now --dry-run` plans in
  the foreground, as the unit's user, and prints its counts only; `embed-now --full` passes `--full` to the unit through
  `/run/wiki-mirror/embed.args` (the unit gains `EnvironmentFile=-/run/wiki-mirror/embed.args` and `$EMBED_ARGS` in its
  `ExecStart`; an `ExecStopPost` removes the file after a successful run), and `embed-now` refuses while a build is running. `wiki-mirror update` copies the changed unit and
  reloads systemd. While a catch-up is pending, `semantic` and `hybrid`
  answer 503 with a reason that names the target, even if the keyword index is rolled back to the old snapshot.
- **The catch-up runs by itself after each successful build** ([D15](docs/DECISIONS.md#d15),
  [docs/OPERATIONS.md](docs/OPERATIONS.md#the-monthly-catch-up)). `wiki-mirror-build.service` has
  `OnSuccess=wiki-mirror-embed.service`, and the embed unit's default is the new `wiki-mirror embed --catch-up-only`: a
  catch-up if one is due, otherwise exit 0 having started nothing (no semantic index, an unfinished first run, nothing
  to do, no `embedding_url`). It never starts a full run; `embed-now` writes `/run/wiki-mirror/embed.args` on every
  start, and the build's ExecStartPre removes a stale one. Health turns `degraded` when a complete semantic index is
  more than 2 days (`SEMANTIC_BEHIND_DAYS`) behind the served snapshot with the build in phase `serving`; a box with no
  semantic index is never degraded by it. Untested on the box's systemd 252 until the build of 2027-01-02.
- `ArticleStore.iter_signatures`: every article's page id, title, revision id, stored `text_hash` and disambiguation
  flag in page-id order, without reading or decompressing its text, for the coming semantic catch-up's diff.
- **Search modes** ([D10](docs/DECISIONS.md#d10), [docs/API.md](docs/API.md#post-v1wikisearch)):
  `POST /v1/wiki/search` and the MCP `wiki_search` tool take `mode`: `lexical` (the default, unchanged), `semantic` or
  `hybrid`. Every mode returns the same reply and result shape; the reply's `mode` names the one that answered, and
  `score` is the mode's own (BM25, cosine similarity or the RRF sum). Hybrid fuses the two rankings with reciprocal
  rank fusion (k=60, equal untuned weights) on (point id, `text_hash`). A semantic or hybrid request that cannot be
  served is `503 semantic_unavailable` with a plain reason, never keyword results under another mode's name: this is
  also what it answers after each monthly build until the semantic index is caught up to the new snapshot. The
  MCP tool gives a fixed sentence the model can act on. The default stays `lexical` until the golden set and the
  fusion-weight check pass.
- **The API embeds each semantic question itself**, with a new synchronous client (`query_embed.py`): the model and
  vector length come from the semantic index's state (not from `embedding_model`), no retries, a 3 s connect and 15 s
  read timeout, and the API's own key, `EMBEDDING_API_KEY` in its environment (`mirror.env`), a different key from the
  embed run's. One client is shared by all threads. At most four questions are embedded at once (the fifth gets
  `busy`), and three timeouts or unreachable errors in a row pause semantic search for 30 s (`breaker_open`), so a
  stalled embedding server cannot take the threads keyword search and health need. Every embedding failure is a 503,
  including a compressed reply that does not decompress, a vector element too big for a float, and a key that is not
  printable ASCII (health then says so); `embedding_headers` and `query_embedding_headers` values must be printable
  ASCII, refused at startup. The dense query sends its quantization search parameters explicitly (rescore on,
  oversampling 1.0). A semantic look that fails is logged once, by exception type. A new
  setting, `query_embedding_headers`, is separate from `embedding_headers` so a person waiting on a search does not get
  the bulk run's background priority. **This gives the API user its first outbound connection**, to the embedding
  server's host and port only.
- `/v1/wiki/health` gains `search_modes` (the modes a search can use now) and `semantic.searchable_reason` (why
  semantic and hybrid are off, or `null`). An unpaired semantic index does not make the status `degraded`.
- **Security: the firewall admits the API user to the embedding server, and to nothing else**
  ([D10](docs/DECISIONS.md#d10), [SECURITY.md](SECURITY.md)). One new rule, `meta skuid "wikimirror" ip daddr
  $EMBEDDING_V4 tcp dport $EMBEDDING_PORT accept`, sits in the output chain above the refusals that still cover the
  API user and Qdrant, between the `embedding-server` markers, so a site with no `EMBEDDING_HOST` and `EMBEDDING_PORT`
  in `site.env` gets no such rule and the API user stays refused everything, as before. Qdrant gets no exception.
  Anything else the API user tries, DNS included, is still counted in `service_refused` and logged. **A box applies
  the rule only when `install.sh` is run again** (the update path reports a changed firewall but never applies it).
  The API's `embedding_url` must therefore name the server by its IPv4 address and port, as the site file does.
- Turning semantic and hybrid search on is one documented procedure
  ([docs/OPERATIONS.md](docs/OPERATIONS.md#turning-on-semantic-and-hybrid-search)): a key of its own on the embedding
  server, `EMBEDDING_API_KEY=` in `mirror.env`, `install.sh`, a restart, then
  `wiki-mirror search --mode semantic "<question>"` and `wiki-mirror status`. `install.sh` says once, and fails
  nothing, when `site.env` names an embedding server and `mirror.yaml` an `embedding_url` but `mirror.env` has no
  `EMBEDDING_API_KEY` line (a keyless local Ollama is valid); it never writes, rewrites or prints that line.
  `query_embedding_headers` is in the example `mirror.yaml`, commented out, beside the `embedding_*` lines.
- `wiki-mirror search "<query>" [limit] [--mode lexical|semantic|hybrid]`: the mode is checked before anything is
  sent, a `503 semantic_unavailable` prints its reason and exits 1, and the score is printed with `%.4g` (a hybrid
  RRF score of about 0.03 read as `0.03` for every hit at two decimals), and a lone `--` ends the options, so
  `wiki-mirror search -- "--odd query"` works. `wiki-mirror status` shows `search_modes` and, when a semantic index
  exists but cannot be searched, the reason, and warns when the installed firewall differs from the one this checkout
  would install (`update.sh` never applies a firewall change; run `install.sh`).

- A maintenance job ([D8](docs/DECISIONS.md#d8), [docs/OPERATIONS.md](docs/OPERATIONS.md#the-maintenance-job)):
  `python -m wiki_mirror maintain`, run every 15 minutes by `wiki-mirror-maintain.timer`. It resumes a mirror
  collection that Qdrant left paused after a restart, keeps the semantic collection's live settings equal to the
  constants in `embed.py`, and writes `state/maintenance.json`. A box that updates itself gets the units but must
  enable the timer once: `systemctl enable --now wiki-mirror-maintain.timer`.
- `/v1/wiki/health` gains `reasons` (why the status is `degraded`), `semantic` (the collection behind the
  `wikipedia_semantic` alias, asked live) and `maintenance` (the job's last record). It turns `degraded` when the
  record is more than 60 minutes old, when Qdrant was restarted after a failure within 24 hours, and when Qdrant's
  anonymous memory is above 90% of its cap. Nothing is renamed.
- A crash-loop guard in the maintenance job ([D8](docs/DECISIONS.md#d8),
  [docs/OPERATIONS.md](docs/OPERATIONS.md#the-crash-loop-guard)). Qdrant leaves a collection paused after a restart on
  purpose, so the job no longer resumes it blindly. It reads systemd's `NRestarts` and resumes a paused collection by
  itself only while Qdrant has restarted itself after a failure at most once since it was last started by hand. Above
  that, or when the count cannot be read, or when Qdrant holds over 90% of its memory cap, or when the disk is under
  its floor, the collection is held (no resume, no settings change). At most two crashes follow a start by hand. A
  hold turns health `degraded`, and `wiki-mirror status` shows the command to resume by hand. The record is now
  schema 2. Health is also `degraded` when Qdrant's unit is not installed.
- A settings change that rebuilds also waits while Qdrant holds over 90% of its memory cap or its restart count is
  2 or more or unreadable, and a change of the
  optimizer thread count alone waits until the collection is `green`, because any collection update stops the
  optimizations in flight. A changed layout constant in `embed.py` is a rebuild on every box that runs the code.
- `wiki-mirror status` shows each reason, a Semantic index section and a Maintenance section, and warns when the
  maintenance timer is off. `wiki-mirror logs maintain` follows the job.
- **Alerts by pull** ([D12](docs/DECISIONS.md#d12), [docs/OPERATIONS.md](docs/OPERATIONS.md#alerts)): a monitor of
  your own polls `GET /v1/wiki/health` every 5 minutes with a key of its own and alerts when `status` is not `ok`, or
  when there is no answer. Health's `status` now also turns `degraded`, with a fixed sentence in `reasons`, when the
  last code update was `held`, `failed` or `rolled_back`, when code updates have been `deferred` for more than 4 days
  (`UPDATE_DEFERRED_DAYS`), and when a running build has not stamped its state for 12 hours (`BUILD_STALLED_HOURS`);
  each is logged once when it starts and once when it clears, and none overrides `building` or `empty`.
  `deploy/update.sh` records `deferred_since` in `state/update.json`, when the current run of deferrals began (null
  for any other outcome); a record without it reads as unknown and raises nothing. The mirror makes no new outbound
  connection and the firewall is unchanged.

### Changed

- **Qdrant 1.12.6 replaces 1.12.4** ([D18](docs/DECISIONS.md#d18), `deploy/install.sh`). Qdrant 1.12.4 loses the
  deletes (and the writes that delete a point's old copy) made to a segment while it is optimized: they are never
  flushed, so a restart brings the points back, and its de-duplication at load can drop the newest copy of a point. It
  cost the box 3,771 resurrected points and 2,367 missing ones on 2026-12-04. 1.12.5 fixed both; 1.12.6 is the last
  patch of 1.12, with the same storage format and client. The installer does not replace another version it finds, so
  an existing box is moved by hand ([docs/OPERATIONS.md](docs/OPERATIONS.md#changing-qdrants-version)); until it is,
  run `embed-now --repair --dry-run` after a Qdrant restart that follows a write run.
- **Semantic search is ready when nothing significant is left to index** ([D17](docs/DECISIONS.md#d17)), not when
  Qdrant reports `green`. After the November to December catch-up every point was indexed within the hour, but the
  collection stayed `yellow` for about 5 more hours while Qdrant vacuumed old segments (rewriting those with over 20%
  deleted points, 34 to 77 minutes each), and D15's rule kept semantic search off for all of it. Serving now pairs the
  index at `green`, or at `yellow` or `grey` when at most 50,000 points are in unindexed (`plain`) segments, read from
  `GET /telemetry?details_level=3`; `red` never pairs. The 503 reasons are new: "still being indexed (<n> passages not
  yet indexed)" and "Qdrant reports the semantic index <name> failed (status red)".
- **Qdrant keeps 28G outside builds, and the catch-up no longer waits** ([D17](docs/DECISIONS.md#d17)). `MemoryMax` of
  `wiki-mirror-qdrant.service` is 28G, which gives semantic search about 4 GB more page cache all month; the build
  unit lowers it to 24G at runtime for its own run and restores 28G on every stop. The embed unit no longer touches the
  cap, and `catchup.wait_for_green` is gone (D15's borrow and its 6-hour wait are superseded). A box that ran D15's unit
  needs `systemctl set-property --runtime wiki-mirror-qdrant.service MemoryMax=28G` once after the update.
- **Qdrant's optimizer CPU budget goes from 3 to 8** ([D17](docs/DECISIONS.md#d17), `deploy/qdrant.yaml`): it was sized
  for 6 cores and the box has 24. From Qdrant 1.12.4's source, both values admit one optimization job at a time across
  the node (the memory guard for the keyword merges; 12 or auto would admit two or three, the 2026-10-17 kill), and one
  HNSW build now gets 8 threads instead of 3: measured locally, 375 s down to 210 s for one segment of 800,000 vectors.
  Reaching a box needs a hand edit of `/etc/wiki-mirror/qdrant.yaml` and a Qdrant restart
  ([docs/OPERATIONS.md](docs/OPERATIONS.md#the-monthly-catch-up)). `SEMANTIC_OPTIMIZATION_THREADS = 2` never ran two
  merges at once; the docs that said so are corrected.
- **The catch-up writes less, and faster** ([D16](docs/DECISIONS.md#d16)). A kept point is written by the payload keys
  that differ, one set-payload operation for the points of a page that need the same ones, and a point written by the
  first full run (81% of the collection) stays without `embed_hash` and keeps deriving it; four threads prepare pages
  ahead of the window being assembled, with commits still in window order. Not a `deploy/FORMAT` change. Measured on
  the box (2026-12-03 to 2026-12-04): 1,470-1,660 passages/s written against 500-980 before, about 2.5 times, so the
  embedding cluster (about 240 passages/s) now paces the run. Because the keep updates no longer touch the indexed
  `page_id`, Qdrant applies them in place instead of copying the point; monthly churn should fall from about 19% to
  about 5% of the collection (predicted from Qdrant's source, to be measured in January).
- The catch-up's windows are bigger, and its progress line says where the time goes. The first catch-up (2026-11-29)
  took about 3.5 hours and was latency-bound: it used about half a core and built some 65,000 windows of at most 32
  vectors, about 0.2 s each, which kept at most 16 embedding requests open while the embedding cluster takes 20 at once
  (measured 2026-12-01). A window now closes at 1,024 vectors or 1,024 pages (it was 32 vectors or 256 pages), about
  130 MB for the four windows in flight; the commit order, the write order and the checkpoint are unchanged. The
  apply and verify progress lines now end with the busy seconds of the last interval spent building windows, waiting
  for embeddings and writing to Qdrant (the stages overlap, so they are not shares), so the next run shows what bounds
  it. A load test of the embedding cluster (five bge-m3 nodes) measured 45-50k tokens/s, about 210-240 real passages a
  second; OPERATIONS records it and the settings that use it.
- Documentation brought up to date after the first semantic catch-up (October to November, 2026-11-29): the README
  says plainly what the project is for and where it stands, and the other docs drop statements the catch-up, the
  November snapshot and the measured figures had made stale. OPERATIONS adds Qdrant's storage on its own 16K ZFS
  dataset (3 to 3.5 times fewer disk reads, measured) and the memory squeeze after a catch-up (every search timed out
  under the 24G cap until Qdrant's optimizer finished, so raise the cap for a while). It also records the two
  stages after a catch-up, before semantic search is ready again: about 2 hours of indexing (`yellow`, semantic and
  hybrid 503) and a cold cache (2.4 to 3.2 s for a new question until about a hundred searches have warmed it).
- `ArticleStore.iter_signatures`, the scan behind the catch-up's plan, now reads a read-only store on several threads
  (own immutable connections, disjoint page-id segments, yielded in page-id order with a bounded read-ahead), because
  the one-thread scan was bound by the latency of one page read at a time (28 minutes for 7.3 million articles). The
  output and the `after` resume are unchanged; a writable store still reads inline. Four workers, measured on the
  box: 451-456 MB/s against 122-131 MB/s for one thread, the same as eight, and slower past that (the GIL). No
  `deploy/FORMAT` change.
- A keyword build's prune now also keeps the article store the semantic index is paired with
  ([D13](docs/DECISIONS.md#d13)): the store named by the `applied_snapshot` of the collection behind the alias
  `wikipedia_semantic` (its born tag's store when that state is unreadable). The coming in-place catch-up needs it to
  detect renamed pages, and the build of 2026-12-01 would otherwise have deleted the store of 2026-10-01. When Qdrant
  cannot say where that alias points, the build deletes no store or index state, logs a warning
  (`prune_skipped_semantic_alias_unknown`) and still succeeds. No `deploy/FORMAT` change.
- A `held`, `failed` or `rolled_back` update now turns health `degraded` (it was reporting only before); a `held` one
  stays so until a person accepts it. The `update` object of the health body gains `deferred_since`.
- The operator command's API calls use `curl --fail-with-body` (curl 7.76 or newer; Debian 12 has 7.88) in place of
  `-f`, so a command can show the service's own error reason (`semantic_unavailable`) instead of curl's bare status
  line. `wiki-mirror status` still exits 1 when the API does not answer.
- The installer's check of the API user says "refused outbound connections other than to the embedding server" on a
  site that names one. It still probes a public host only and never connects to the embedding server as that user.
- Fewer, larger semantic segments ([D9](docs/DECISIONS.md#d9)): the semantic collection's segment size cap goes from
  1 GB to 10 GB of vector data (`SEMANTIC_MAX_SEGMENT_KB` in `embed.py`, new), measured on 2026-10-23 as the cause of
  most of a first-time search's page faults (about 1,370 a query, about 1,230 of them from rescoring each of 85
  segments). The maintenance job applies it to the live collection as a rebuilding change, and Qdrant then merges the
  85 segments into about 10 or 11 in the background: one rewrite of about 100 GB, likely hours, with search answering
  throughout and the collection `yellow` while it runs. Expected to cut the reads per query about eight times; that
  is measured after the merge, not asserted. Every box that runs the code applies it on its next maintenance run.
- A rebuilding settings change now waits for free disk of `min_free_disk_gb` plus the room the merges need (25 GB for
  two merges of 10 GB segments at 1.27 times the cap on disk, in Qdrant's 1024-byte KB), not the floor alone; the problem sentence names both.
  `build.ensure_free_space` takes an optional `room_gb` for it; its other callers are unchanged. A resume and a
  threads-only change still ask for the floor or nothing, as before.
- The semantic index lives on disk ([D8](docs/DECISIONS.md#d8)): the HNSW graph (`on_disk`) and the binary-quantized
  copy (`always_ram: false`) join the float16 vectors there, and the semantic collection's optimizer threads go
  from 1 to 2. The goal is under 10 GB of pinned memory; measured after the rebuild (2026-10-23), Qdrant rests at
  7.4-7.5 GB. Qdrant rebuilds every segment's graph in the background when the placement changes (about 5 h 40 min
  here, limited by disk; the keyword index keeps serving). Qdrant's memory cap is now 24G (was 20G), because under
  cgroup v2 the page cache of its memory-mapped files counts against it; a box that set a cap at runtime keeps it until
  reboot, and the unit's value applies after the next `install.sh` run or reboot. Semantic search latency on this
  layout, measured: about 45 ms cached, about half a second the first time, seconds to tens of seconds after a
  restart. The pinned peak during a monthly build, estimated at 12 GB, measured 13.7 GB on 2026-11-27.
- The code is the truth for the semantic collection's settings: a setting changed by hand on the box is put back by
  the next maintenance run. To change the layout, change `SEMANTIC_HNSW`, `SEMANTIC_QUANTIZATION`,
  `SEMANTIC_OPTIMIZATION_THREADS` and `SEMANTIC_MAX_SEGMENT_KB` in `embed.py`.

### Fixed

- **`semantic` and `hybrid` search no longer fail with `500 internal` on a point with an empty or partial payload**
  (found in review, 2026-12-04; [D18](docs/DECISIONS.md#d18)). Qdrant 1.12.4 gave deleted points back with no
  payload, and one of them among a query's top passages raised `KeyError` for the whole query. A point without an
  integer `page_id`, `chunk` or `text_hash` is now dropped before ranking, in every mode, and the query answers from the
  rest with one warning per query that counts them (never a query or text). `embed-now --repair` removes the points.
- The maintenance job's exact counts wait up to 120 s instead of 60 s (`QDRANT_TIMEOUT_SECONDS`): the count of the
  keyword collection took 26 s warm, and the job counts right after Qdrant starts, with its caches cold.
- The maintenance job's tests set their own free-disk floor instead of reading the machine's, so they no longer fail
  on a host with little free disk.
- Opening a file that is not a SQLite database as a read-only article store now fails with `StoreError` ("is not an
  article store") and closes its connection, instead of raising a raw SQLite error and leaking the handle.
- **A monthly build survives a Qdrant crash, and a failed one is reported** (the 2026-11-02 build was lost and went
  unseen for 25 days; [docs/OPERATIONS.md](docs/OPERATIONS.md#the-monthly-build)). The build and embed units have
  `Wants=` on Qdrant instead of `Requires=`, so a Qdrant restart no longer restarts the build at once and spends its
  start limit. The maintenance job marks a build killed by a signal as `failed`, so health says "the last build
  failed"; a stage records its own failure before it releases the build lock. `wiki-mirror status` reads the
  build's own state as well as systemd's, which forgets a failure on reboot, and flags an in-progress state that no
  process holds the build lock for.
- **A build makes room before it starts** ([D11](docs/DECISIONS.md#d11)): it deletes the keyword collections that
  are not serving (a failed build's leftovers, and the previous rollback copy) before it creates its own, so Qdrant
  holds at most two keyword indexes. Nothing is deleted when the alias is missing or the collection it names cannot
  be served.

- A semantic collection left paused (`grey`) when Qdrant restarted after an out-of-memory kill is resumed by the
  maintenance job within 15 minutes; before, it stayed paused and nothing showed it.
- `wiki-mirror status` no longer prints a comment fragment as a firewall counter (`in_invalid "Inbound packets`).
- `wiki-mirror status` shows when each timer fires next, `wiki-mirror-maintain.timer` included. The line read
  `NextElapseUSecRealtime`, which systemd leaves empty for a timer on the monotonic clock, so the maintenance
  timer's "next" was blank. It now reads `systemctl list-timers`, which answers for both kinds.
- The Qdrant client is pinned to the server's minor version (`qdrant-client` 1.12.2 for the 1.12.4 server;
  was 1.19.1). Qdrant supports a client at most one minor version from its server, and the 1.19 client warned
  "incompatible with server version 1.12.4" every time it was constructed, which is every 15 minutes from the
  maintenance job, and could send request fields the server does not know. `portalocker` moves back to 2.10.1 and
  `grpcio-tools` 1.84.0 and `setuptools` join the pins, because that client needs them. A test keeps the pin's
  minor version equal to `QDRANT_VERSION` in `deploy/install.sh`, so upgrading the server and the client is one
  change.

### Documented

- **The README is rewritten** to say what the project is for, how it works and where it stands, with diagrams of
  the architecture, the build, the monthly cycle, the search modes, health, the update path and the security zones,
  and screenshots of the reader. [docs/PERFORMANCE.md](docs/PERFORMANCE.md) is new: where the time goes on the
  reference box, with every figure marked measured or estimated, what to tune first, and how to estimate your own
  embedding run (days = about 480 / passages per second).
- How to change Qdrant's version, the repair, and the exact counts ([docs/OPERATIONS.md](docs/OPERATIONS.md#changing-qdrants-version),
  [D18](docs/DECISIONS.md#d18)).
- The measured memory breakdown of the in-RAM layout, the 2026-10-23 incident, the alternatives and the order of
  fallbacks if cold semantic search is too slow ([D8](docs/DECISIONS.md#d8)).
- The measurement behind the 10 GB segment cap, Qdrant 1.12.4's merge rule, the transient disk and heap of the merge,
  the plan for measuring its effect, and what an operator sees while it runs ([D9](docs/DECISIONS.md#d9),
  [OPERATIONS.md](docs/OPERATIONS.md#the-merge-of-the-semantic-segments), [SIZING.md](docs/SIZING.md)).

## [0.2.0] - 2026-10-20

The embedding run for the semantic index. Search still answers from the keyword index alone; hybrid search comes
when the first full run has finished and been checked.

### Added

- The semantic index's embedding run (W2, [D7](docs/DECISIONS.md#d7)): `wiki-mirror embed-now` embeds every
  passage into `wikipedia_semantic_<born>` through an Ollama-compatible server, resumably. Search does not use it
  yet.
- A resumed embedding run now checks its checkpoint against Qdrant: if a power loss cost Qdrant the tail of its
  write-ahead log, the checkpoint steps back and the lost windows are embedded again instead of skipped.

### Changed

- Qdrant's memory cap is 20G (the semantic index needs a 32 GB box). Superseded by D8: it is 24G now.
- The README leads with what the project is for, and compares it with live-API MCP servers and Kiwix.

### Documented

- How to set up the embedding server: one Ollama node, Ollama on the mirror box itself, or an Ollama-compatible
  cluster. OpenAI-style `/v1/embeddings` servers and hosted embedding APIs are not supported.
- What each interruption of an embedding run does, and how a run resumes.
- The plan for the semantic catch-up: after a monthly build, embed only the passages whose text changed
  ([docs/ROADMAP.md](docs/ROADMAP.md#the-semantic-catch-up)).

## [0.1.0] - 2026-10-19

Initial public release.

### What works today

- **Keyword passage search** over 41.6M passages of 7.2M English Wikipedia articles (snapshot 2026-10-01), one result
  per article with a snippet, the section and an exact-revision citation.
- **Article read:** the text of any article by title or page id, in pageable windows.
- **MCP server** at `/mcp` (Streamable HTTP) with two read-only tools, `wiki_search` and `wiki_read`, and a **REST
  API** (`POST /v1/wiki/search`, `GET /v1/wiki/article`, `GET /v1/wiki/health`).
- **Keys:** one bearer key per client, stored as a hash, issued and revoked with `wiki-mirror key`.
- **Installer** (`deploy/install.sh`) for a dedicated Debian 12 or 13 container or VM: users, pinned Python and
  Qdrant, systemd units, a default-deny nftables firewall built from a site file, and a `wiki-mirror` operator
  command. It clones over anonymous HTTPS by default.
- **Monthly build timer** that downloads the Wikimedia Enterprise snapshot, parses it and builds a new index beside
  the serving one. The first build was started by hand; the timer's first unattended run is due 2026-11-02, so
  unattended operation is scheduled and not yet proven.
- **Opt-in nightly update** (`install.sh --auto-update`, or `systemctl enable --now wiki-mirror-update.timer`) with a
  format guard and rollback. Without it, update with `wiki-mirror update`.

### Planned

- **W2:** a semantic (embedding) index and hybrid search. The optional `EMBEDDING_HOST` and `EMBEDDING_PORT` in
  `site.env` open one egress rule for it; nothing uses an embedding server yet.
- **W3:** in-place monthly updates that reuse unchanged work, instead of a full rebuild each month.

See [docs/ROADMAP.md](docs/ROADMAP.md).

[Unreleased]: https://github.com/SFN-ALPHA/sfn-wiki-mirror/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/SFN-ALPHA/sfn-wiki-mirror/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/SFN-ALPHA/sfn-wiki-mirror/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/SFN-ALPHA/sfn-wiki-mirror/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/SFN-ALPHA/sfn-wiki-mirror/releases/tag/v0.1.0
