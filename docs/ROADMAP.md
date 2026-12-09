# Roadmap

**Audience:** whoever plans the next piece of work. This is the one place that says where the build is now; the other
documents link here and do not restate it. The phase names (W0 to W3) come from
[DESIGN.md §7](DESIGN.md#7-phases) and [§12.8](DESIGN.md#128-phases-and-measurements); the decisions are in
[DECISIONS.md](DECISIONS.md).

## Where it is now

As of 2026-12-09.

* **Served:** the snapshot of 2026-12-01, built unattended and served since 2026-12-02: about 7.27M articles
  (7,270,257) and 41,848,744 passages. The semantic collection holds 41,848,746 points.
* **Search:** keyword (`lexical`) search is live and the default. `semantic` and `hybrid` are built and opt-in
  ([D10](DECISIONS.md#d10)); hybrid becomes the default after the golden-set fusion check.
* **Catch-up:** the semantic catch-up ([D14](DECISIONS.md#d14)) starts by itself after each successful build
  ([D15](DECISIONS.md#d15)); that automatic start is first exercised by the 2027-01-02 build. The build lowers
  Qdrant's memory cap for its run and restores it afterwards ([D17](DECISIONS.md#d17)).
* **Qdrant:** 1.12.6 since 2026-12-09. The repair (`embed-now --repair`, [D18](DECISIONS.md#d18)) ran about 2 hours
  the same day; the count is back to the expected one and health is `ok`.
* **Not built:** the rest of W3 (carry-forward parse, validation, the keyword in-place apply, the audit), the
  golden-set check at full scale, the fusion-weight check and the focused snippet.
* **Next:** the web reader with a search lab, then article annotations (the table and sections below).

| Phase | What | Status |
|---|---|---|
| W0 | The LXC, storage, Enterprise account | Done 2026-10-16 |
| W1 | Download, parse, article store, keyword search, REST, MCP | Done; installed 2026-10-17 |
| W1.5 | Store schema 2, `text_hash`, collections not named after a snapshot, segment cap | Done 2026-10-17 |
| First keyword build | 7,245,149 articles, 41,590,915 passages (snapshot 2026-10-01) | Done 2026-10-18; moved to NVMe the same day |
| Nightly self-update | `update.sh` with deferral, format guard, rollback ([D4](DECISIONS.md#d4)) | Built 2026-10-17; opt-in for an installation (`--auto-update`), on for the maintainer's |
| Monthly build | The timer's full build beside the live collection, then the alias swap | **The first unattended run (2026-11-02) failed** on Qdrant out-of-memory kills and went unseen for 25 days ([OPERATIONS.md](OPERATIONS.md#the-monthly-build)); fixed 2026-11-27 ([D11](DECISIONS.md#d11), `Wants=` on Qdrant, killed builds marked `failed`) and the November build resumed by hand on a 32 GB container; it finished and swapped in on 2026-11-27 (7,256,393 articles, 41,709,533 passages, no OOM kill). The build of the 2026-12-01 snapshot, the first test of the fix, ran unattended and passed: timer 2026-12-01 23:40 CST, serving 2026-12-02 09:22 (download about 40 min, parse 1 h 46 min, index 7 h 16 min; 7,270,257 articles, 41,848,744 passages; no OOM kill, no Qdrant restart) |
| **Alerts** | Health's `status` is the one signal: it turns `degraded` on a failed build, a stale snapshot, a held, failed or rolled-back update, a long deferral, a stalled build and the maintenance causes, and an external monitor polls it ([D12](DECISIONS.md#d12), [OPERATIONS.md](OPERATIONS.md#alerts)) | **Built 2026-11-28** (pull, not push). The operator points a monitor at health with `wiki-mirror key add monitor`. Moved up from "later" by the November failure |
| **Annotations** | What the parser drops today, kept beside the text: links, images, references, infobox fields, tables, math, quality signals and more; article reads return them | **Planned 2026-10-19**, [below](#article-annotations-and-the-reader); missed the 2026-11-02 build, target the 2027-01-02 build (or a hand-started rebuild) |
| **Reader** | A web portal on the LAN: search, results, article text with clickable links, and a search lab that runs one question through `lexical`, `semantic` and `hybrid` side by side | **Next** (the operator's priority, 2026-11-28). Planned 2026-10-19, [below](#part-3-the-reader); it can start against today's article reads |
| **W2** | Semantic index, hybrid search, query-focused snippet | **In progress.** Built: the embedding run ([D7](DECISIONS.md#d7)), the `semantic` and `hybrid` search modes, opt-in with the default still `lexical` ([D10](DECISIONS.md#d10)), and the [semantic catch-up](#the-semantic-catch-up) ([D14](DECISIONS.md#d14)); the first catch-up, October to November, ran on 2026-11-29, and until a catch-up completes (and Qdrant has indexed it, [D17](DECISIONS.md#d17)) `semantic` and `hybrid` answer 503, which is the case from each monthly swap on. Not done: the golden-set check at full scale, the fusion-weight check, the focused snippet, and making hybrid the default. History: the cut was decided 2026-10-19 ([D5](DECISIONS.md#d5)), the first full run finished 2026-10-22, and the index moved to disk with a 24G cap on 2026-10-23 ([D8](DECISIONS.md#d8)) |
| **W3** | Monthly in-place updates | Designed ([DESIGN.md §12.6](DESIGN.md#126-the-monthly-update-w3)). Partly built: the semantic half, the in-place catch-up ([D14](DECISIONS.md#d14)), started by itself after each successful build since 2026-12-03 ([D15](DECISIONS.md#d15); untested on the box until the 2027-01-02 build). Not started: carry-forward parse, validation, the keyword in-place apply and the audit |

Until W3 lands the monthly timer runs a full keyword build beside the live collection and swaps the alias, which
redoes everything each month. The first build was started by hand; the timer's first unattended run, on 2026-11-02,
failed (the Monthly build row above), so the unattended monthly rebuild is still not proven. The semantic index is
never rebuilt by the monthly job: the [catch-up](#the-semantic-catch-up) brings it up to the new month by embedding
only the text that changed.

**The order, and why (revised 2026-11-28).** Neither annotations nor the catch-up was built before the November
build, which then failed. The order now: (1) the monthly build made safe and its failures visible (done
2026-11-27); (2) alerts, so a failure is seen in hours, not weeks (built 2026-11-28, [D12](DECISIONS.md#d12); the
operator has put setting up the monitor aside for now); (3) **the [reader](#part-3-the-reader), next, by the
operator's choice**: a web portal to browse the library and to try keyword, semantic and hybrid search by hand
(the search lab); it needs neither annotations nor the catch-up to start; (4) the semantic catch-up, bringing the semantic index from 2026-10-01 to 2026-11-01 (its first increment, the
store it needs, shipped 2026-11-28 as [D13](DECISIONS.md#d13); the engine and the `embed` command that calls it were
built 2026-11-29, [D14](DECISIONS.md#d14), and its first run, October to November, ran on 2026-11-29); the next one
follows the build of the 2026-12-01 snapshot (the timer fired 2026-12-02 05:00 UTC; that build passed, and its catch-up was started by hand on 2026-12-03; from the next build it starts by itself, [D15](DECISIONS.md#d15)); while a catch-up is pending,
`semantic` and `hybrid` answer 503, so the search lab can try them only after it; (5) annotations, for the 2027-01-02 build, since they change the
parser and so need a full parse; (6) the rest of W3.

## Article annotations and the reader

**Goal.** An article read gives the full picture, not just the prose: an agent can follow its links and its
editors' "main article" pointers without a new search, check which source backs a sentence, read infobox facts
and table data as structure, see which images the article shows, and judge how far to trust what it read. A
person on the LAN can search and read the mirror in a browser with the same links. **Done when** a `wiki_read`
reply carries the window's annotations (bounded), following a link is a plain `wiki_read` of its target, and the
reader shows a searched article with working local links.

**Why now.** The parser keeps clean text only (`src/wiki_mirror/parse.py`): it drops link targets, references,
hatnotes, "See also", cleanup banners and `[citation needed]`, flattens infoboxes and tables, and ignores record
fields such as the Wikidata id. All of it can only be captured when an article is parsed, which happens in a
build. The monthly timer runs a full build on the 2nd of each month at 05:00 UTC (until W3, every monthly job is a
full build), so whatever capture is installed on the box before a build arrives with that build at no extra cost.
Missing a build means a hand-started rebuild (about 14 hours) or waiting for the next one. The first target, the
2026-11-02 build, was missed; **the target is now the 2027-01-02 build.**

### Part 1: capture (parser and store)

**One mechanism.** The parser emits **typed annotations** beside the text: a kind, a position in the final clean
text (a start and end offset for a span, or a single offset for something that sits at a point, such as a figure
or a footnote marker), and a small structured payload. The store keeps them per article in one place, and reads
return them through one path. A kind added later is a parser change, not a new table, a new read path or a new
reply field. Every kind has a typed model (a Pydantic model or dataclass) that the parser produces, the store
encodes and the API serializes, so the agent-facing shape and the stored shape cannot drift apart.

**The text stays byte-identical.** The chunker, the keyword encoder and every stored text must not change
(constraint 1 in [CLAUDE.md](../CLAUDE.md)): annotations sit beside the text, never inside it. Offsets must
survive `sanitize(untrusted=True)`, which runs after `html_to_text`; compute them against the sanitized text and
prove it on the golden fixtures (the text is identical to today's; every span's slice equals the text it came
from).

**Kinds**, all approved 2026-10-19. Fixture counts are from the eight records in `tests/fixtures/wme/`.

| Kind | Source | Payload | Fixtures |
|---|---|---|---|
| `link` | `a[rel="mw:WikiLink"]` in kept content | target title (percent-decoded, underscores to spaces), fragment | 651 |
| `related` | hatnotes ("Main article: X", "Further information", "For other uses, see Y") and the "See also" section, both dropped from the text today | relation (`main`, `further`, `see_also`, `other_uses`), target titles, the section it belongs to | 4 hatnotes |
| `image` | `typeof="mw:File/..."` figures and inline images, including the infobox image | file title, caption, alt text; icons, flags and decorative images under a size threshold are skipped (threshold set on the fixtures) | 22 |
| `ref` | footnote markers (`mw:Extension/ref`) and the reference list (`mw:Extension/references`, with its `cite` elements and COinS `Z3988` metadata) | per marker: its position and footnote id; per footnote: citation type, title, authors, date, publisher or journal, URL, DOI, ISBN and the plain citation text | 44 markers, 23 citations |
| `infobox` | the infobox table | its type (from the class or template) and its rows as label and value fields, in order, values with their links; not capped at 40 rows like the flattened text | 18 |
| `table` | `wikitable`s | caption, header rows, cells as rows of strings (with row and column spans resolved), and position | 5 |
| `math` | `mw:Extension/math` | the LaTeX source (the annotation's `alttext`), display or inline, and position | 0 (check what the parser emits for formulas today) |
| `coordinates` | the `geo` microformat | latitude, longitude, and whether it is the article's own location (title coordinates) or one in the text | 0 |
| `quality` | cleanup banners (ambox and similar), `[citation needed]` and similar inline tags, `templates[]` (Featured or Good article status), and `version.scores.revertrisk` | banner kinds with their section, inline-tag positions and counts, article status, revert-risk probability | present |
| `section` | the headings | anchor id per section (as Wikipedia builds it), so `#Section` links land in the right place | all |

**Article-level fields**, from the Enterprise record and the HTML, stored with the article row rather than as
annotations: the **Wikidata id** (`main_entity.identifier`, in every record) and the **short description**
(in the HTML; 5 of 8 fixtures). Not kept: navboxes (41 in the eight fixtures: large, repetitive, and their links
duplicate the article's), editor names, interlanguage links and page furniture.

**Images are references only.** The mirror never downloads one. The file page URL
(`https://commons.wikimedia.org/wiki/File:<Name>`, or the English Wikipedia file page for a local, non-Commons
file) is derived at read time; it carries the image's own licence and author, which differ from the article's.

**Store: the engines stay; the layout is new** (reviewed 2026-10-19). The data is written once a month by one
build, in page-id order, into a new file per snapshot, and read by point lookups (an article by id, title or
redirect, then a window of it) from many concurrent readers while nothing writes. **SQLite** fits that exactly:
embedded, no server to run, concurrent readers, terabyte limits, and a file per snapshot that is built beside the
live one and swapped. **Qdrant** stays for vectors only. Considered and rejected: PostgreSQL (solves concurrent
writers and network clients, which this does not have, and adds a server to run and back up; a whole-snapshot
swap gets harder), RocksDB or LMDB (marginally faster point reads, at the cost of the title and redirect
indexes), DuckDB or Parquet as the store (strong for corpus-wide analysis, weak for fetching one article; if
analysis is wanted, export Parquet beside the store), and Qdrant payloads (per passage; annotations there would
bloat the index). Recommended layout:

1. **A separate annotations file per snapshot** (`annotations-<snapshot>.sqlite` beside the article store),
   built in the same pass and sharing the store's lifecycle: built beside, swapped together, deleted together,
   carried forward together in W3. The text store stays at schema 2, so `deploy/FORMAT` does not change, the
   nightly update is not held, and today's snapshot keeps serving untouched. A snapshot without the file has no
   annotations, and reads say so rather than pretend an article has none. The file carries its own schema
   version and the parser version that wrote it.
2. **One compressed blob per article for the bulk** (references, infobox, tables, images, math, quality, links):
   a compact binary encoding (decide between MessagePack and compact JSON on the chunk), in text order, so a read
   is one row fetch, matching how reads work. Fields that a reply filters on (kind, offsets) sit at the front of
   each record so a window can be cut without decoding every payload.
3. **Small indexed tables only for lookups across articles:**
   * **Wikidata id to page id** (and the short description) on every article: cheap, and the join key for
     Wikidata later.
   * **"What links here"** (reverse links: target to source pages), if the measurement allows. An agent
     browsing related topics, and the reader's related panel, both want it; it could be hundreds of millions of
     rows, so store it compactly (target page id and source page id as integers, `WITHOUT ROWID`) and decide on
     its measured size.
4. **zstd with trained dictionaries.** Small, repetitive records compress far better with a dictionary trained
   on a sample of the corpus: one for annotation blobs, and measure whether one for article text shrinks the
   existing 25 GB enough to justify it (that one would change the text store, so it would wait for a planned
   format change). Each dictionary is stored in its file's `meta` table with its id, so a file always decodes on
   its own.
5. **Read-side settings for files that never change while served:** opened read-only and immutable, a page size
   chosen on the measurement, memory-mapped I/O sized to the box, and `ANALYZE` run once at the end of the build
   so the query planner has statistics.

**Measure before committing**, on one snapshot chunk (about 100,000 articles): bytes per article per kind, blob
encoding and dictionary gains, the reverse-link table's size, read latency for a window with annotations, and
the parse stage's slowdown so the monthly build still fits its window. References are a large share of each
page's HTML, so the total could be several GB to tens of GB for about 7.2M articles; 206 GB was free on
2026-10-18. The measurement and the chosen layout go into [DECISIONS.md](DECISIONS.md) as the next decision.

**No outage on upgrade.** Because the text store is untouched, the API serves today's snapshot exactly as now
until the 2026-11-02 build produces a snapshot with an annotations file. Code that reads annotations must treat
a missing file as "none for this snapshot", tested.

**If time runs short.** Capture is in this priority order: `link`, `section`, the article-level fields,
`related`, `quality`, `image`, `ref`, `infobox`, `table`, `math`, `coordinates`. A kind not ready
by the 2027-01-02 build waits for the one after it. That cut is decided and written down, not left to chance.

**Tests.** The golden fixtures pin every kind. Named tests for at least: a redirect target, a section link, a red
link, a link inside a dropped reference (not recorded), a link inside a table cell, each hatnote relation, a
captioned figure, an infobox image, a skipped icon, a footnote marker resolved to its structured citation, an
infobox field with a link in its value, a table with merged cells, a math formula, title coordinates, a cleanup
banner and a `[citation needed]` position.

### Part 2: annotations in the API and MCP replies

* `GET /v1/wiki/article` and the `wiki_read` MCP tool return the annotations that fall inside the returned
  window, grouped by kind, plus the article-level fields (Wikidata id, short description, quality summary) on
  every read. Bounded: a cap per kind per reply, links deduplicated by target, so a dense window stays small;
  a parameter selects kinds. Following a link or a `related` pointer is an ordinary `wiki_read` of its title; no
  new tool.
* A footnote marker in the window comes with its citation, so an agent can see which source backs the sentence.
* Images: caption, alt text, file title and the file page URL, so an agent that needs the diagram can open it
  with its own web access. The reply says plainly that the image is not in the mirror and has its own licence.
* If the reverse-link table is built, a read can ask for the pages that link here (bounded and paged), so an
  agent can explore outward and inward from an article.
* Search replies gain the short description only.
* A schema-2 store returns no annotations and says they are unavailable for this snapshot, rather than pretending
  the article has none.
* [API.md](API.md) and [MCP.md](MCP.md) document every kind; the MCP tool description tells the agent the links
  are there to follow and the quality signals are there to weigh.

### Part 3: the reader

A few server-rendered pages served by the existing API process on the same port; no JavaScript, no new
service, no firewall change.

**Next, by the operator's choice (2026-11-28):** the operator wants a clean, intelligent portal to browse the
library and to try keyword and semantic search directly, ahead of alerts and monitoring. It starts against today's
article reads (headings, paragraphs, lists and lead from the stored text), and gains links, infobox, references and
the rest when annotations land.

* **The search lab** (added 2026-11-28): `/reader/lab?q=` runs one question through `lexical`, `semantic` and
  `hybrid` side by side, each column showing rank, title, section, snippet, score and the mode's own latency, with
  hits that appear in more than one column marked, so a person can see what each mode finds and misses. It calls
  the same search path as the API and MCP (one path behind every door). When `semantic` and `hybrid` are
  unavailable it shows their plain reason (for example that the semantic index is of an earlier snapshot, or that a catch-up is in
  progress).
  A semantic or hybrid query embeds the question through the API's existing egress to the embedding server
  ([D10](DECISIONS.md#d10)); nothing new opens. The ordinary search page takes a mode too, `lexical` by default.
* **Existing tools considered (2026-11-28); none fits, so the reader is built:**
  * **Kiwix** (`kiwix-serve`) serves ZIM files: the HTML and images of a separate Wikipedia export, of its own date.
    It is a different library, not a browser for this one, and cannot call this search. It can sit beside the
    mirror in its own container for illustrated reading, and the reader can link to it; that is an option, not a
    dependency. zim-pro is a front end over `kiwix-serve`, so the same applies.
  * **Qdrant's built-in dashboard** inspects collections and points, but it cannot embed a question or show an
    article's text. It is reachable today, read-only, through an SSH tunnel to the loopback port
    (`ssh -L 6333:localhost:6333 <box>`, then `http://localhost:6333/dashboard`); never open Qdrant's port.
  * **Meilisearch and Manticore** are other search engines, not a UI for this one.
  * What is borrowed instead: a small classless stylesheet (for example Pico CSS, MIT), vendored and served from
    `'self'`, so the pages look clean without hand-written CSS; decide in review.

* **Pages:** `/reader/` (a search box), `/reader/search?q=` (results: title, section, snippet, snapshot date),
  `/reader/wiki/<Title>` (the article: headings from the stored `##` lines, paragraphs, lists, the flattened
  infobox, links from Part 1 as local `/reader/wiki/` links, unresolved ones as plain text; each image as a
  captioned placeholder with an "open on Wikimedia Commons" link, never loaded automatically, so a page view
  sends nothing to Wikimedia and `img-src 'self'` holds; loading thumbnails inline could be a later opt-in
  setting). With Part 1's data the article page also shows: the short description under the title, cleanup
  banners and the article's status at the top, "Main article" pointers under their headings, the infobox as a
  table of its fields, wikitables as tables, footnote markers linking to a reference list at the end with each
  citation's DOI or URL, math as its LaTeX source, and the coordinates. The page footer
  carries the snapshot date, the `?oldid=` link to the exact revision on Wikipedia and the CC BY-SA 4.0 licence
  line. Long articles page by section or by window, using the existing windowed read.
* **Clean and easy to navigate.** A readable single column (comfortable line length, system fonts, light and
  dark following the device), usable on a phone. A persistent search box on every page; results with title,
  short description, section and snippet. On the article page: a table of contents from the section anchors
  (a sidebar on wide screens, a collapsible list on narrow ones), the infobox beside the lead on wide screens,
  "Main article" and "See also" pointers where the editors put them, and a related panel at the end (See also,
  then the pages that link here when that table exists). A redirect lands on the target with "redirected from"
  shown; a disambiguation page renders as a list of choices with their short descriptions. Every page is a
  plain link-addressable URL, so the browser's back button, bookmarks and new tabs just work. Keyboard focus is
  visible and the markup is semantic (headings, lists, `<table>`, `<nav>`) so screen readers work too.
* **Untrusted text.** Everything from Wikipedia is HTML-escaped on output; a strict `Content-Security-Policy`
  (`default-src 'self'`, no scripts) and `X-Content-Type-Options: nosniff` on every reader page. One small
  stylesheet, light and dark. Pages are rendered from templates with autoescaping on by default (Jinja2, a new
  dependency to pin, or the standard library's `html.escape` behind one small rendering helper; decide in
  review), never by string concatenation of untrusted text.
* **Login.** A browser cannot send a bearer header on a click, so the reader gets a sign-in page: the person
  pastes a client key (best: one issued for the reader with `wiki-mirror key add reader`), and the response sets
  an `HttpOnly`, `SameSite=Strict` cookie limited to `/reader`. The guard (`_Guard` in `api.py`) accepts that
  cookie on `/reader/*` routes only; the sign-in page and its form are the only unauthenticated paths, they leak
  nothing about other paths, and every other route keeps requiring the bearer header. Revoking the key signs
  the browser out at once. Sign-out clears the cookie. Decide in review whether the cookie holds the key itself
  or a signed session token (the trade is a server secret to manage against a key at rest in the browser).
* **Privacy, as for the API.** Query text and titles are never logged; a reader request logs its route, client
  name and result count only.
* **Out of scope:** image files, rendered math, full Wikipedia styling (Kiwix does that well; see the README),
  editing, and any route that writes.

### Order and ownership

Part 1 first, because of the build date, and it starts with the measurement on one snapshot chunk (annotation
size, parse slowdown) that settles the store design. Part 1 is large enough to split between coders by kind once
the mechanism and the store exist: the mechanism, `link`, `section` and the article fields first, then the other
kinds in parallel. Part 3 can be built at the same time in separate files (a new `reader` module and its
templates, against today's article reads, with annotations switched on when Parts 1 and 2 land); Part 2 after
Part 1. Parts 1 and 2 touch the parser, the store and the API's read path, so they get a reviewer; Part 3 gets
one for the sign-in and the guard change.

## W2: the semantic build

**Goal.** Hybrid search (keyword and bge-m3 meaning, fused) live over all articles. **Done when** the golden set
([EVALUATION.md](EVALUATION.md)) shows the answer article in the top five for at least 90% of its questions,
with hybrid on.

**Decided** ([D5](DECISIONS.md#d5), [DESIGN.md §12.8](DESIGN.md#128-phases-and-measurements)):

* Embed the **live passage cut**: 41.5M passages, sections never merge. No keyword re-index.
* Model **bge-m3** (1,024 dimensions, cosine), so a query is embedded once for both indexes. Newer open
  models scored higher on public benchmarks but were not worth a different model now; a model change stays
  possible at any later full rebuild.
* **Float16 originals on disk** (about 85 GB) with a **binary-quantized copy** (5.3 GB) and rescoring; the copy and
  the HNSW graph live on disk too ([D8](DECISIONS.md#d8)). Binary against int8 is not measured separately at full scale; the golden check is the guard.
* A second Qdrant collection, `wikipedia_semantic_<born>` behind the alias `wikipedia_semantic`, with the same
  point ids and payload as the keyword collection ([ARCHITECTURE.md](ARCHITECTURE.md#the-index-two-collections-shared-point-ids)).

**What it needs.**

1. **Egress from the container to an Ollama-compatible embedding server** (configured by URL). The firewall
   ruleset admits `wikimirror-sync` to the embedding server set in `/etc/wiki-mirror/site.env` when you give it
   (`EMBEDDING_HOST` and `EMBEDDING_PORT`, both or neither; optional, because only the embedding run uses them, and
   Ollama on the box itself needs neither; rendered into `deploy/nftables/` by the installer; check the installed ruleset has the rule with
   `nft list ruleset`, and apply a change with `install.sh`). The embedding job runs as
   `wikimirror-sync`, like the other build stages.
2. **An embedding-server key** for the mirror, with no other use (if the server requires one). It lives in a 0600 file readable by `wikimirror-sync` alone
   (like `enterprise.env`), never in `mirror.yaml`, a log or model context: `EMBEDDING_API_KEY` in
   `/etc/wiki-mirror/embedding.env` ([D7](DECISIONS.md#d7)). The API has its own key of the same name in `mirror.env`
   ([D10](DECISIONS.md#d10)).
3. **Memory.** **Decided and measured 2026-10-23 ([D8](DECISIONS.md#d8)); the cap was 24G, and is 28G outside builds
   since 2026-12-04 ([D17](DECISIONS.md#d17)): the build unit lowers it to 24G for its own run.** The cap was
   raised from 12G to 20G for a semantic index held in RAM (`MemoryMax` in `systemd/wiki-mirror-qdrant.service`;
   the box has 32 GB), and Qdrant was killed at 20G on 2026-10-23 with the graph 62% built: that layout needed about
   22.7 GB at rest. The graph and the binary copy now live on disk, and after the rebuild Qdrant's pinned memory
   rests at 7.4-7.5 GB (the estimate was 7.0 GB). The cap is 24G (during a build), not the 14G first planned, because under cgroup v2
   the page cache of Qdrant's memory-mapped files is charged to its cgroup, so the cap is also its cache budget; 24G
   is what the API (1.5 GB), a build (5 GB), the maintenance job and the system leave on a 32 GB box. Qdrant's pinned
   memory during a monthly build, with two keyword indexes side by side, measured 13.7 GB on 2026-11-27 (the
   estimate was 12 GB). Also check `vm.max_map_count` on the Proxmox host (`sysctl -w vm.max_map_count=1048576`).
4. **The indexer.** **Built 2026-10-19** as the `embed` stage ([D7](DECISIONS.md#d7); how to run it, and how it
   resumes and verifies its checkpoint: [OPERATIONS.md](OPERATIONS.md)). Its first full run finished on 2026-10-22.
   The health route's progress, once a gap (the stage logs a line a minute), is covered by the `semantic` block of
   `/v1/wiki/health` (the collection's status, points, indexed vectors and whether the run completed) and by the
   Semantic index section of `wiki-mirror status`, kept honest by the maintenance job ([OPERATIONS.md](OPERATIONS.md#the-maintenance-job)).
   As planned: a build stage after `index`, or a mode of it, that makes one pass over
   the article store in page-id order:
   * cut each article with the same chunker, and embed through the embedding server's `/api/embed`;
   * **16 requests in flight** (the knee measured on the maintainer's embedding router; tune it to your server),
     **8 texts per request**, and a background-priority header where the server has one (`X-Priority: 3` on that
     router);
   * retry a 503 honouring `Retry-After`, and retry a timeout;
   * upsert into the new collection with HNSW indexing off during the load and switched on at the end;
   * checkpoint the last page id fully embedded, so a resume repeats only the windows in flight, and verify it
     against Qdrant on resume; write it into an index state file like the keyword collection's;
   * show progress on `/v1/wiki/health` (built as the `semantic` block; the ETA stays in the log);
   * stay within the existing rules: one build at a time (the build lock), the disk-floor check before creating
     a collection, and no secrets in logs.
5. **Hybrid search.** *Built 2026-10-23 ([D10](DECISIONS.md#d10)); not the default.* `POST /v1/wiki/search` and the
   MCP tool take `mode`: `lexical` (the default), `semantic` or `hybrid`, all with one result shape. Hybrid queries
   both collections and fuses with RRF (k=60) on (point id, `text_hash`), so a passage already updated in one index
   is never merged with the other index's older version of it, with equal untuned weights (item 6). The semantic
   index is used only when it covers the snapshot being served (`applied_snapshot`) and is complete; otherwise those
   modes answer `503 semantic_unavailable`, never keyword results. **Making hybrid the default is still to do:**
   do it only when the semantic collection covers every page in `applied_snapshot` and the golden set passes; until
   then keyword search answers by default and `mode` is `lexical` unless asked otherwise
   ([API.md](API.md#post-v1wikisearch)). **Semantic search latency on the on-disk layout
   was measured on 2026-10-23:** about 45 ms once cached, about half a second the first time, and seconds to tens
   of seconds right after a restart or a cold cache; a first-time query reads about 290 MB, because it walks all 85
   segments ([D8](DECISIONS.md#d8) has the table). Before hybrid search is switched on, try the levers, each still
   to be measured, in this order: fewer, larger segments (done, [D9](DECISIONS.md#d9): the collection has 10
   segments; the latency after the merge is not yet recorded); a smaller ZFS
   `recordsize` for Qdrant's dataset; lower rescoring and oversampling, checked on the golden set; pre-warming the
   graph and binary files after Qdrant starts; and last, pinning the binary copy (+5.3 GB, about 12.8 GB pinned,
   which misses the 10 GB goal).
6. **A fusion-weight check.** On the evaluation sample, equal-weight fusion's hit@1 (0.713) trailed dense alone
   (0.823) with hard negatives. Before switching hybrid on, try weights on the golden set at full scale and keep
   equal weights only if they hold up. Run it alongside the latency measurement in the previous item, on the same
   layout. *The weights are the named constants `_LEXICAL_WEIGHT` and `_SEMANTIC_WEIGHT` in `search.py`, at 1.0 and
   1.0 and not tuned; this item is why hybrid is not the default yet.*
7. **A query-focused snippet.** Show the best 320-character window of the matching passage, chosen by overlap
   with the query terms, instead of the start of the passage. It held the answer 8 to 12 points more often on
   the live cut ([EVALUATION.md](EVALUATION.md)). It is a change to the snippet alone and can ship before the
   semantic index; it changes no stored data.

**Cost.** About two days of embedding for the live cut (about three with Qdrant's search-graph build; measured 145 passages/s on the evaluation sample, about
0.17M characters/s, roughly 31 billion characters), at background priority against the embedding server. It runs best in a
bulk window the operator picks, with the server's nodes awake and the server otherwise quiet. A pause longer than
five minutes can unload bge-m3 and let small GPUs sleep, so a resume may wait a minute or two.

**Before the run starts.**

* Check that the embedding server's `/api/embed` returns one vector per text of a batched request (the evaluation's
  canary fails otherwise). A server that answered only the first vector needed a fix, and applying one restarts it.
* Check any per-request logging or quota limits on the embedding server. Batching cuts the request count sixteen-fold
  or more.
* If the server fronts several nodes, align their Ollama versions if practicable. The 2026-10-19 canary showed
  identical vectors across versions 0.35.1 to 0.40.3 on one such server, so this is hygiene, not a blocker. Rerun
  the canary after any node upgrade.
* The nightly update defers while a build holds the lock, so a multi-day embed delays code updates; that is by
  design ([D4](DECISIONS.md#d4)).
* If a monthly snapshot arrives mid-build, the build lock holds the monthly job until the embed is done.

**Disk.** 206 GB free on NVMe (2026-10-18) against about 85 GB of new float16 vectors: it fits.

### The semantic catch-up

This is the semantic half of W3 (the in-place monthly update), built early; run by hand until 2026-12-03, then started by itself after each build ([D15](DECISIONS.md#d15)).

**Goal.** After a monthly keyword build, bring the existing semantic collection up to the new month in place,
embedding only passages whose text changed. **Done when** the snapshot served is applied to
`wikipedia_semantic_20261001` in hours rather than days, its index state's `applied_snapshot` reads that snapshot,
and a verify pass finds every page of the store embedded as the store has it.

**Status: built 2026-11-29 ([D14](DECISIONS.md#d14)); the first catch-up, October to November, ran on 2026-11-29.**
Its plan took 6 min 15 s and listed 19,602 added, 8,358 removed, 888,717 changed, 1,863 renamed and 24
disambiguation-only pages, over a base of 41,590,915 points. The apply took about 3.5 hours (1,719,115 embedded,
294,610 moved, 6,005,866 kept, 81,570 deleted), verify about 5 minutes, and the collection ended at exactly
41,709,533 points, the keyword index's passage count; it was paused twice and resumed from its checkpoint each time.
**What it taught, for the next catch-up:** (1) the apply was paced by small windows (at most 32 vectors, about 65,000
of them) that kept at most about 16 embedding requests open, and by the three bge-m3 nodes then serving, which were
near their capacity. Windows now hold 1,024 vectors (2026-12-01), and a load test of the five-node cluster measured
45-50k tokens/s, about 210-240 passages/s: about 2 hours for a month like November, after which the cluster is the
limit. The progress line now reports the busy time of each stage, to show what bounds the next run. (2) 76% of the writes only change the article's hash, and Qdrant's cost is the number of operations (about 1 ms each), not their size. **Built 2026-12-03 (D16):** a kept point is written by the keys that differ and the points of a page that need the same ones are one operation, and a legacy point (written before `embed_hash` existed, 81% of the collection) stays without it; a per-passage hash that skips the writes was rejected as the larger risk for no more gain. Building several windows at once is also **built (D16):** pages are prepared ahead by four threads, while windows are still committed in order. A Qdrant upgrade to 1.20.3 for payload speed was rehearsed and measured no gain; it is deferred. Not yet measured on the box: the combined effect. (3) Qdrant
on a 16K dataset reads 3 to 3.5 times less from disk ([OPERATIONS.md](OPERATIONS.md#memory-and-disk-guidance)). (4)
After the apply, Qdrant's memory stays high until its optimizer finishes, and under the 24G cap every search timed out
until the cap was raised for a while ([OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up)); **built 2026-12-03
([D15](DECISIONS.md#d15)) and inverted 2026-12-04 ([D17](DECISIONS.md#d17)):** Qdrant keeps 28G outside builds and the
build unit lowers it to 24G for its own run (D15 had the embed unit borrow 4G for the run). (5) A
finished catch-up is not yet a ready semantic search: the collection stayed `yellow` for about 2 hours while Qdrant
indexed 3.3 million rewritten points (semantic and hybrid 503 at 5 s throughout), and then a new question's first
search took 2.4 to 3.2 s until about a hundred searches had warmed the cache. **Built 2026-12-03 (D15), changed
2026-12-04 (D17):** serving keeps `semantic` and `hybrid` out of the search modes until nothing significant is left to
index (`green`, or at most 50,000 points in unindexed segments, because on 2026-12-04 the collection stayed `yellow`
for five more hours of vacuum with every point indexed), and the run no longer waits for green. Qdrant's optimizer
budget went from 3 to 8 threads, one job at a time. **Not built:** the cache warm-up (the first ~100 searches take 2-3 s, under the 5 s limit). The
engine is
`catchup.py` and `wiki-mirror embed` calls it, so `embed-now` now decides by itself: a catch-up of the existing
collection (hours), a full run only for the first run or on `embed-now --full`. The operator runs
`wiki-mirror embed-now --dry-run` first and reads its counts, then `wiki-mirror embed-now`
([OPERATIONS.md](OPERATIONS.md#the-monthly-catch-up)), for a first run or when the automatic start did not
happen (it starts by itself after each successful build since 2026-12-03, D15). Until a catch-up is done,
`semantic` and `hybrid` answer 503, and while it runs they say the catch-up is in progress.

**Built 2026-12-04 ([D18](DECISIONS.md#d18)): the repair, and Qdrant 1.12.6.** A graceful Qdrant restart after the
catch-up gave back 3,771 points (and lost 2,367 rewritten ones): Qdrant 1.12.4 loses the writes made to a segment
while it is optimized. The pin is now 1.12.6 (`deploy/install.sh`; the box is moved by hand, [Changing Qdrant's
version](OPERATIONS.md#changing-qdrants-version)). `wiki-mirror embed-now --repair [--dry-run]` sweeps the whole
collection by point id and brings it back to the applied snapshot's store in hours, where the only way out had been
`--full` (three days), and the maintenance job takes exact counts so that health says `degraded` on a mismatch within
the day. **Done on the box, 2026-12-09:** Qdrant was moved to 1.12.6 by replacing the binary by hand, then the repair
ran about 2 hours (22:17 to 00:18, about 1,000 pages/s), deleted 3,771 points and re-embedded 2,345; the semantic count
then equalled the expected 41,848,746 and health returned to `ok`.

**Plan corrections (2026-11-28) and what was built (2026-11-29):**

* A page's point ids need not be contiguous (an empty passage is skipped, and the stride cut drops chunks), so a
  changed page's stale points are its held ids minus its new ids, not "the chunks beyond the new count".
  *Built that way:* `reconcile` deletes the held ids that are not new ids, and the point count it expects is worked
  out from the two stores' text, never from what is held.
* The safety valve needs a counting pass before anything is embedded, and refusals exit 2 so the unit does not retry
  them. *Built:* the plan counts first and refuses before writing anything (40% of the articles, see point 5), and
  `EmbedRefused` is exit 2.
* The full run's resume check counts points, which cannot see a lost write in an in-place update. *Built:* verify
  re-reads every listed page and the exact point count, has no checkpoint (it restarts from the first page), and a
  60 s settle precedes the final count, because a write acknowledged by Qdrant can be lost in a power cut until it is
  flushed.
* Titles for renames come from the store of the semantic index's `applied_snapshot` (kept by D13), not "the
  previous month's store". *Built:* the store is required, and without it the catch-up refuses (exit 2).
* **Reading the stores' signatures was not cheap; solved.** Measured 2026-11-28 on the 128K dataset, a join of the
  two stores read 1.67 TB for 53 GB of files. *Measured 2026-11-29 on the 16K dataset:* a merged pass over both
  stores' `iter_signatures` takes 1,753 s, one store about 11 minutes. The diff reads the two stores that way
  (point 2); the Qdrant payload scroll was rejected at about 315 GB of reads. *Then made parallel (2026-11-29):* the
  one-thread scan was latency-bound (6,250 reads/s at a queue depth near 1), so it reads disjoint page-id segments
  on 4 threads per store, measured on the box at 451-456 MB/s against 122-131 MB/s (more threads convoy on the GIL).
* No collection setting changes during a catch-up (the full run's HNSW toggle would rebuild every segment, about
  6 hours). *Built:* a spy test shows it never updates or re-aliases the collection. A revision-only page is not
  listed and keeps A's `revision_id` in its payload, which nothing reads (search shows the revision from the store).
* The semantic collection measured 2026-11-28: 10 segments, `deleted_threshold` 0.2, so the vacuum that rewrites a
  segment comes only once a fifth of its points have been replaced. A catch-up rewrites about 22% of the points a
  month, so expect the optimizer to vacuum most segments about monthly ([D14](DECISIONS.md#d14), the Qdrant cost).

**Why it is needed.** Today `embed` after a new keyword build would start a second full collection named for the new
month: about three days of embedding and another 85 GB, for a month in which perhaps 3 to 10% of the text changed.

**What the first run already gives it.** Nothing about the run in progress changes. Every semantic point already
carries what the catch-up compares: a point id worked out from the page id and chunk number
(`records.passage_point_id`), and a payload with `page_id`, `revision_id`, `chunk` and the article's `text_hash`.
The keyword build's cleanup touches only `wikipedia_lexical_*` collections and `index_lexical_*` state files, so it
never deletes the semantic collection or its state. Since 2026-11-28 it also keeps the article store the semantic
index is paired with (point 6, [D13](DECISIONS.md#d13)), so the store the catch-up compares titles against survives
however many builds pass first.

**Design (as built, 2026-11-29; [D14](DECISIONS.md#d14)).**

1. **`embed` decides by itself whether to catch up** (`catchup.choose_mode`). With a complete semantic collection
   whose settings (model, dimensions, chunker, text form) match the configuration and whose `applied_snapshot` is
   older than the keyword index's, it catches the collection up in place; with the two equal and nothing pending, it
   does nothing; with no semantic collection, or an unfinished full one, it runs a full embedding. A new full
   collection is otherwise started only by an explicit `embed --full`. If the settings differ, `embed` refuses (exit
   2) and names the difference instead of quietly starting a multi-day run.
2. **The diff reads the two stores; Qdrant is read per changed page.** One merged pass over the signatures of the
   store of the collection's `applied_snapshot` and the store being served lists what changed, into a change list on
   local disk. The collection is asked only about the listed pages, by `page_id`, so what it actually holds decides
   every write (a scroll of all payloads would be about 315 GB of reads).
3. **What changed, and what is done about it: reuse is keyed on the exact embedded text.** A new passage takes the
   vector of any held point of its page that was embedded from the same text (title, heading and passage), whatever
   its id: unchanged text and id is a keep (payload only), the same text under another id is a move, anything else
   is embedded; held ids that are no longer new ids are deleted. A removed page is deleted; a renamed page embeds
   every passage (the title is in each); a disambiguation flip is a payload write; a new revision with the same
   text is not listed. Every point written carries a new payload field, `embed_hash`. Measured 2026-11-29: of a
   changed page's new passages, 76% keep, 4% move and 20% are embedded.
4. **Resumable like the full run, with a stronger finish.** The state file records the target month, the phase
   (`apply`, then `verify`), the last page id applied and the expected point count; `applied_snapshot` moves only
   when verify is clean and a second exact count agrees after a 60 s settle. A crash resumes from the checkpoint,
   and re-applying a page is idempotent because point ids and contents are functions of the text. A target that
   changes while one is pending is planned again, keeping every page of the old list.
5. **A safety valve, and an embed trip.** The plan refuses (exit 2, nothing written) when more than 40% of the old
   store's articles need real work: one month measured 12.25% and October to December is expected at 20% to 25%,
   while a parser or sanitizer change touches nearly everything. While applying, after 180,000 passages, it
   refuses if more than 60% needed an embedding (M5 measured 20%). There is no override: past either, the remedy
   is a deliberate `embed --full`.
6. **Pruning keeps what the semantic index reflects.** *Built 2026-11-28 ([D13](DECISIONS.md#d13)), ahead of the
   rest.* `_prune_local` also keeps the article store named by
   the semantic collection's `applied_snapshot`, so a keyword build can never delete the store that a not yet
   caught-up semantic index pairs with. The catch-up requires it.
7. **Run by hand, as a dry run first; since 2026-12-03 also by itself.** The operator can run
   `wiki-mirror embed-now --dry-run`, which plans in the foreground and prints the counts without writing
   anything, then `wiki-mirror embed-now`. *Built 2026-12-03 ([D15](DECISIONS.md#d15)):* a successful build starts
   the embed unit with `--catch-up-only` (`OnSuccess=`), so the monthly catch-up runs unattended; a full run is
   still only by hand.

**Cost.** Expected churn was 0.3 to 1 million passages a month ([DESIGN.md §12.6](DESIGN.md#126-the-monthly-update-w3)).
**Measured 2026-11-28, October to November** (both stores compared page by page): 888,717 articles changed text
(12.25% of 7,256,393), and they carry 6.68 billion of the 30.08 billion characters (22%), because edits favour long
articles; 19,602 were added, 8,358 removed, 1,863 renamed with the same text, and 692,541 have a new revision with
the same text (no work). Re-embedding whole changed pages would be about 9.4 million passages, some 15 hours at the
175 passages/s of the first run, for one month. So the catch-up reuses vectors, and **M5 (2026-11-29, every 240th
page, 30,235 pages)** measured what that saves: of a changed page's new passages 76% keep their point, 4% move to
another point id and 20% need an embedding, so about **1.6 million embeddings and 2.6 hours** for one month, and
about 2.5 to 3 million (4 to 5 hours) for October to December in one run, plus a plan of about 6 minutes (measured
2026-11-29 with the four-thread scan) and the verify. The Qdrant side is dearer than the embedding: every point of a changed page is rewritten, about 9.4 million
a month (22% of the collection), and 76% of those rewrites change only the article's hash. D16 (2026-12-03) cut their cost by
writing only the keys that differ, one operation per page; a per-passage hash that avoids them was rejected there. The safety valve was set at 40% (point 5), above October to December's
expected 20% to 25%.

**What it relies on.** Annotation capture must leave the stored text byte-identical (Part 1 above). If it did not,
every `text_hash` would change and the safety valve would stop the catch-up.

**Until the catch-up has run, nothing serves stale vectors.** Hybrid search switches on only when the semantic
collection covers `applied_snapshot` (W2 item 5), no catch-up is pending in it and Qdrant has nothing significant left to index in it (D15, D17), so in the meantime, and while one
runs, keyword search answers alone and `semantic` and `hybrid` answer 503 with the reason.

**Not yet measured (M4, on the box, with the first run):** that a moved vector read back from Qdrant equals the
source's to the tolerance the tests use (Qdrant re-normalises it), the real cost of verify's payload reads (est. tens
of GB, against 315 GB for a full scroll), and the vacuum's effect on disk and time after a catch-up.

## W3: monthly in-place updates

**Goal.** Two consecutive monthly updates applied unattended; the audit passes; a changed article serves its new
revision; measured churn recorded in [DESIGN.md §12.8](DESIGN.md#128-phases-and-measurements).

Full design: [DESIGN.md §12.6](DESIGN.md#126-the-monthly-update-w3), summarized here.

1. **Download** the new snapshot to the NAS (about 45 minutes, counted against the monthly download budget).
2. **Parse with carry-forward.** A record whose page id and revision id match the previous store, with an
   unchanged parser version, has its row copied across without parsing the HTML. Expected 5 to 10 times faster
   than a full parse.
3. **Validate before touching either index:** record count within 3% of last month's, parse failures under 0.1%,
   a fixed list of 100 sentinel titles present with text. A failure stops here, the previous month keeps serving,
   and health says why.
4. **Diff** the two stores by streaming in page-id order: added, removed, text changed, unchanged (a new revision
   with the same text counts as unchanged). Write the change list to a file; show counts on health.
5. **Apply to the keyword index** (CPU only, under an hour expected): upsert changed pages' passages, delete
   their chunks beyond the new count, delete removed pages by a `page_id` filter. Checkpointed by page id.
6. **Apply to the semantic index** (built early as the catch-up, [D14](DECISIONS.md#d14)): a new passage whose
   text matches a held point's takes that point's stored vector; only new text is embedded (measured 2026-11-29:
   about 1.6 million embeddings, about 2.6 hours, a month).
7. **Switch over:** `applied_snapshot` moves to the new month, serving swaps in the new store, an audit samples
   1,000 random pages and checks their points' `text_hash` against the store, the old store is deleted once its
   readers' leases end. The NAS keeps the previous snapshot.

**Known gaps to close in W3** (from [DESIGN.md §12.8](DESIGN.md#128-phases-and-measurements)):

* **Exact-title hits during a mixed-month update:** a title match with a stale passage should fall back to the
  article's lead rather than be dropped. During the update, serving must resolve a hit's `text_hash` against the
  new store, then the old one.
* **Rebuilding a snapshot that is serving:** a full rebuild of the snapshot whose collection is serving now
  refuses with "delete it by hand". The build-beside path needs a distinct collection name.
* **The index state directory is not backed up.** Losing an index state file takes search down until it is
  restored. Back up `/var/lib/wiki-mirror/state/`.

**The way back** is the same operation: an in-place update has no instant rollback, so a bad month found later is
undone by applying the previous snapshot as if it were the new one, which re-embeds only the passages that
differ.

## Later, and not planned

* Image files themselves (references to them are planned above), other languages, Wiktionary, Wikidata (a strong candidate for dates, populations and constants),
  talk and user pages ([DESIGN.md §8](DESIGN.md#8-not-in-scope-now)).
* A category filter on search. [DESIGN.md §5](DESIGN.md#5-the-design) proposed one; the store keeps categories,
  but the API does not offer it yet.
* A different embedding model, at a later full rebuild, if a measurement says it is worth it
  ([DESIGN.md §12.7](DESIGN.md#127-what-forces-a-full-rebuild)).
* If the Enterprise free tier changes or ends, the wikitext dump is the fallback (a parser cost, lower text
  quality).
