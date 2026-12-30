# Roadmap

**Audience:** whoever plans the next piece of work. This is the one place that says where the build is now; the other
documents link here and do not restate it. The phase names (W0 to W3) come from
[DESIGN.md §7](DESIGN.md#7-phases) and [§12.8](DESIGN.md#128-phases-and-measurements); the decisions are in
[DECISIONS.md](DECISIONS.md).

## Where it is now

As of 2026-12-09; the reader's and the speed lines as of 2026-12-30.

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
* **The reader** ([below](#the-reader)): all three phases are built as of 2026-12-29, and released as 0.4.0.
  Phases 1 and 2 are deployed: the first pages pass ran on 2026-12-30 (7,272,064 pages, 4 h 41 min, 51.0 GB) and
  the box serves the page view. Phase 3 is deployed too: the fetcher has run since 2026-12-30 and keeps copies
  of the images viewed ([what is left](#what-is-left-on-the-box)).
* **Speed:** measured under load on 2026-12-30 ([BENCHMARKS.md](BENCHMARKS.md)): 60 to 90 ms for a keyword
  search and about 30 a second, 0.2 to 0.3 s for a semantic or hybrid one, about 500 article reads a second. Two
  changes came out of it: Qdrant searches on 8 threads, and the maintenance job deletes the previous month's
  keyword index 48 hours after a swap ([D23](DECISIONS.md#d23)), first exercised after the 2027-01-02 build. The
  maintainer closed further tuning the same day: the use is one agent at a time, which this serves with room to
  spare.
* **Next:** article annotations for agents (the table and sections below).

| Phase | What | Status |
|---|---|---|
| W0 | The LXC, storage, Enterprise account | Done 2026-10-16 |
| W1 | Download, parse, article store, keyword search, REST, MCP | Done; installed 2026-10-17 |
| W1.5 | Store schema 2, `text_hash`, collections not named after a snapshot, segment cap | Done 2026-10-17 |
| First keyword build | 7,245,149 articles, 41,590,915 passages (snapshot 2026-10-01) | Done 2026-10-18; moved to NVMe the same day |
| Nightly self-update | `update.sh` with deferral, format guard, rollback ([D4](DECISIONS.md#d4)) | Built 2026-10-17; opt-in for an installation (`--auto-update`), on for the maintainer's |
| Monthly build | The timer's full build beside the live collection, then the alias swap | **The first unattended run (2026-11-02) failed** on Qdrant out-of-memory kills and went unseen for 25 days ([OPERATIONS.md](OPERATIONS.md#the-monthly-build)); fixed 2026-11-27 ([D11](DECISIONS.md#d11), `Wants=` on Qdrant, killed builds marked `failed`) and the November build resumed by hand on a 32 GB container; it finished and swapped in on 2026-11-27 (7,256,393 articles, 41,709,533 passages, no OOM kill). The build of the 2026-12-01 snapshot, the first test of the fix, ran unattended and passed: timer 2026-12-01 23:40 CST, serving 2026-12-02 09:22 (download about 40 min, parse 1 h 46 min, index 7 h 16 min; 7,270,257 articles, 41,848,744 passages; no OOM kill, no Qdrant restart) |
| **Alerts** | Health's `status` is the one signal: it turns `degraded` on a failed build, a stale snapshot, a held, failed or rolled-back update, a long deferral, a stalled build and the maintenance causes, and an external monitor polls it ([D12](DECISIONS.md#d12), [OPERATIONS.md](OPERATIONS.md#alerts)) | **Built 2026-11-28** (pull, not push). The operator points a monitor at health with `wiki-mirror key add monitor`. Moved up from "later" by the November failure |
| **Annotations** | What the parser drops today, kept beside the text: links, images, references, infobox fields, tables, math, quality signals and more; article reads return them | **Planned 2026-10-19**, [below](#article-annotations); not started. It missed the 2026-11-02 build and will miss the 2027-01-02 one; since 2026-12-29 it is no longer tied to a build date, because the reader's stored pages give it a source to read |
| **Reader** | A web portal on the LAN that looks and works like Wikipedia: search in every mode, the real article with local links, tables, infobox and references, images cached as articles are visited, a search lab and a settings page | **Built 2026-12-29** ([below](#the-reader)). Phase 1, the reader on the stored text, is deployed ([D19](DECISIONS.md#d19), [D20](DECISIONS.md#d20)). Phase 2, real pages ([D21](DECISIONS.md#d21)), is deployed since the first pages pass of 2026-12-30. Phase 3, images ([D22](DECISIONS.md#d22)), is deployed since 2026-12-30: the fetcher runs on the box and keeps copies of the images viewed |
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
operator has put setting up the monitor aside for now); (3) **the [reader](#the-reader), next, by the
operator's choice**: a web portal to browse the library and to try keyword, semantic and hybrid search by hand
(the search lab); it needs neither annotations nor the catch-up to start; (4) the semantic catch-up, bringing the semantic index from 2026-10-01 to 2026-11-01 (its first increment, the
store it needs, shipped 2026-11-28 as [D13](DECISIONS.md#d13); the engine and the `embed` command that calls it were
built 2026-11-29, [D14](DECISIONS.md#d14), and its first run, October to November, ran on 2026-11-29); the next one
follows the build of the 2026-12-01 snapshot (the timer fired 2026-12-02 05:00 UTC; that build passed, and its catch-up was started by hand on 2026-12-03; from the next build it starts by itself, [D15](DECISIONS.md#d15)); while a catch-up is pending,
`semantic` and `hybrid` answer 503, so the search lab can try them only after it; (5) annotations, for the 2027-01-02 build, since they change the
parser and so need a full parse; (6) the rest of W3.

**Revised 2026-12-29.** Items 1, 2 and 4 are done. The reader (3) is now three phases with its own section,
[below](#the-reader), and it no longer waits for annotations: it stores the real article HTML itself. Annotations
(5) follow the reader and will read those stored pages, so they no longer need a parser change or a build date.

## The reader

**Goal.** A person on the LAN searches and reads the mirror in a browser, on pages that look and work like
Wikipedia: the real article with its links, tables, infobox, references and images, every link leading to the
local copy of its target, and keyword, semantic and hybrid search one click apart. **Done when** an article found
by search shows as Wikipedia shows it, its links open local articles, its images appear, and the settings page
says what the image cache holds.

**Decided 2026-12-29 with the operator.** This replaces the reader plan of 2026-10-19, which rebuilt each page
from the stored plain text plus link annotations captured in a monthly build, and showed images as placeholders.
Three decisions changed it:

1. **The real article HTML is stored.** The stored text has tables and infoboxes flattened and links and
   references dropped (`src/wiki_mirror/parse.py`), so no page rebuilt from it can look like Wikipedia. The
   Enterprise records carry the full Parsoid HTML, and their chunks stay on the NAS for the two newest snapshots
   (`retain_snapshots`), so a pass over them fills a new file with no download and no rebuild.
2. **Images are cached for the articles that are visited, not mirrored in bulk.** Only a tiny share of the
   mirror is ever read, and a bulk copy is weeks of polite downloading (the assessment is under Phase 3).
3. **It is built in three phases**, each usable by itself: the reader on today's stored text, then real pages,
   then images.

The pages are server-rendered by the existing API process on its own port, with no JavaScript. Phase 2 adds a
job that runs once a month; Phase 3 adds one small service and one firewall rule.

### Phase 1: the reader on today's stored text

Built, reviewed, merged and deployed on 2026-12-29. No data changes. The suite passed on the box's pinned
dependency set, on Python 3.14; the box's Python 3.13 is not covered ([D19](DECISIONS.md#d19)). On the box the
sign-in page, the redirect to it and the stylesheet answer; nobody has signed in against the real snapshot yet,
so the pages themselves have been looked at only over the eight fixture records.

* **Sign-in** ([D19](DECISIONS.md#d19)). A browser cannot send a bearer header on a click, so `/reader/sign-in`
  takes a client key issued for the reader (`wiki-mirror key add reader`; the primary key is refused) and sets an
  `HttpOnly`, `SameSite=Lax` cookie limited to `/reader`. The guard (`_Guard` in `api.py`) accepts that cookie
  on `/reader` paths only; the sign-in page, sign-out and the stylesheet are the only paths open without a key,
  and every other route keeps requiring the bearer header. The cookie holds the key itself, not a signed
  session: revoking the key signs the browser out within seconds and the box gains no server secret to manage,
  at the cost of a key at rest in the browser. A form post from another site is refused. The service is plain HTTP on
  the LAN, so the cookie is not marked `Secure` unless the request came over HTTPS.
* **Pages.** `/reader/` (a search box and the snapshot date), `/reader/search?q=&mode=`
  (results with title, section, snippet and score; an exact title goes straight to its article,
  as on Wikipedia, unless `fulltext=1`), and `/reader/wiki/<Title>` (the article from the stored text: headings,
  paragraphs, lists, the infobox beside the lead, data tables, figure captions, a contents sidebar, "redirected
  from", a disambiguation note, and a footer with the snapshot date, the `?oldid=` link to the exact revision and
  the licence). A page answers with the status the API would give for the same condition (404, 422, 503).
* **Automatic search** ([D20](DECISIONS.md#d20), added the same day). One box and one button: the reader runs
  `hybrid`, and when that cannot be served it shows keyword results under a line saying so and why. Nobody picks
  a mode to search; a browser can still fix one on the settings page, and a mode fixed that way is never
  replaced. What automatic runs is to be revisited with the fusion-weight check
  ([W2, item 6](#w2-the-semantic-build)).
* **The search lab.** `/reader/lab?q=` runs one question through `lexical`, `semantic` and `hybrid` side by side,
  each column showing rank, title, section, snippet, score and the mode's own latency, with hits that appear in
  more than one column marked, so a person can see what each mode finds and misses. It calls the same search
  path as the API and MCP. A mode that cannot run shows its plain reason (for example that a catch-up is
  pending). A semantic or hybrid question is embedded through the API's existing egress
  ([D10](DECISIONS.md#d10)); nothing new opens.
* **The settings page.** `/reader/settings` holds three things. Preferences, kept per browser in a cookie so
  nothing is written on the box: light or dark theme, text size, search method, results per page. The
  mirror's status: snapshot date, article and passage counts, search modes, health, and the semantic index's
  state, with percent complete and time remaining while an embedding run, a catch-up or a repair is going (the
  runs publish their progress to `state/semantic_progress.json`). Tools: the search lab, a random article, sign
  out.
* **Recognisable as Wikipedia.** A hand-written stylesheet modelled on Wikipedia's desktop skin: serif headings
  with the thin rule, the link colours, the infobox floated right, the contents on the left, light and dark.
  Wikipedia's own stylesheets, logo and images are not copied. Usable on a phone, semantic markup, visible
  keyboard focus.
* **Untrusted text.** Every string from Wikipedia reaches a page through a template with autoescaping on
  (Jinja2), never by joining strings. Every page carries a `Content-Security-Policy` that allows no script and no
  inline style, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`
  (`src/wiki_mirror/reader/templating.py`).
* **Privacy, as for the API.** Query text and titles are never logged; a reader request logs its route, client
  name and counts only.
* **Existing tools considered (2026-11-28); none fits, so the reader is built:**
  * **Kiwix** (`kiwix-serve`) serves ZIM files: the HTML and images of a separate Wikipedia export, of its own
    date (121 GB with images, 49 GB without, for the editions listed in December 2026). It is a different
    library, not a browser for this one, and cannot call this search. zim-pro is a front end over
    `kiwix-serve`, so the same applies.
  * **Qdrant's built-in dashboard** inspects collections and points, but it cannot embed a question or show an
    article's text. It is reachable today, read-only, through an SSH tunnel to the loopback port
    (`ssh -L 6333:localhost:6333 <box>`, then `http://localhost:6333/dashboard`); never open Qdrant's port.
  * **Meilisearch and Manticore** are other search engines, not a UI for this one.

### Phase 2: real pages

The article as Wikipedia renders it, with local links. **Built 2026-12-29** ([D21](DECISIONS.md#d21)) and
**deployed 2026-12-30**, when the first pass ran over the whole snapshot of 2026-12-01 on the box.

**The first pass, measured.** 2026-12-29 20:44 to 2026-12-30 01:25 CST: 4 h 41 min with five workers, 23 h 39 min
of CPU, 7,272,064 pages, a pages file of 51.0 GB (7.0 KB a page), no restart and no out-of-memory event. It is
limited by CPU: the five workers ran at 100% on a box held to 6 cores, and the processes held about 0.5 GB. The
reader then served the page view (checked over HTTP on the box: one article came back with 2,668 local links
and 120 image addresses, and an image request redirected to Wikimedia). Two things it left open: the file holds
1,807 more pages than the store has articles, which has not been traced (they are never shown); and more than
five workers has not been tried, which on 6 cores would gain little.

1. **The measurement** (one chunk of the served snapshot, 18,159 articles, read-only on the box): 84 KB of HTML
   an article, of which `data-mw` is 14% and template style blocks 18%; about 8.1 KB an article once roughly
   cleaned and compressed with zstd level 9, so about 60 GB for the snapshot; 131 s for the chunk on one core,
   so about 3 hours with five workers (the first pass, above, came to 51.0 GB and 4 h 41 min). The rough cleaner
   of the measurement is not the one that was built; on
   twelve whole records the real one writes 19% to 47% of the input's bytes and takes 0.6 to 21 ms a record
   on a workstation. A trained zstd dictionary was not tried.
2. **A pages file per snapshot** (`pagestore.py`), `articles/<identifier>_<yyyymmdd>.pages`, beside the article
   store and sharing its life: kept and deleted with it. It is a separate SQLite file with its own schema
   version, one compressed row per article, so the text store stays at schema 2, `deploy/FORMAT` does not
   change, the nightly update is not held and the snapshot being served is untouched. It is written beside its
   final name and renamed when complete. A snapshot without the file, or an article whose page is of another
   revision, shows Phase 1's text view with a line saying why.
3. **The cleaner** (`pagehtml.py`), run when the file is built: an allow-list of elements, attributes, classes
   and addresses that writes its own output and never passes the parser's through. Everything else is dropped:
   scripts, event attributes, forms, embedded objects, the template style blocks, Parsoid's `data-mw` and every
   `style` attribute (a text alignment survives as a class). The reader's stylesheet covers the classes
   Wikipedia's templates rely on (infobox, wikitable, hatnote, navbox, reference list, thumbnail, message box,
   gallery, sidebar). Each row records the cleaner's version and the reader refuses versions older than
   `MIN_SERVED_CLEANER_VERSION`, so a flaw found later is closed by raising a number. Built at the top coder
   tier and reviewed independently; the no-script policy at serving time is the second line.
4. **Links.** A link to an article becomes `/reader/wiki/<Title>` with its section fragment; a link Wikipedia
   marks as leading to no page shows as plain text; a link to another namespace or a file page goes to
   Wikipedia; an external link keeps its address and opens with no referrer.
5. **The stage** (`pagebuild.py`, `wiki-mirror-pages.service`). A resumable `pages` stage with a checkpoint per
   chunk, one run at a time under the build lock, reading the chunks already on the NAS, with no network and no
   credentials. The operator starts the first run (`wiki-mirror pages-now`); afterwards one starts by itself
   after each monthly catch-up, so the order is build, catch-up, pages.
6. **Mathematics** is shown from the MathML each record carries. The December records also hold a fallback
   image per formula, on a host the reader does not load from; it is dropped.

**Not built, and known:**

* **Cleaning in the build's parse stage**, in the same pass over the chunks. Today the pages pass reads them a
  second time, and each month the reader shows the text view from the swap until the pass ends.
* **What needs an inline style**: markers on location maps (they sit under the map, not on it), coloured table
  cells, and some templates' layout.
* **Search results do not yet land on the matching section** of a page; they open the article at its top.
* **Annotations** ([below](#article-annotations)) are to read these stored pages; nothing does yet.
* **A hostile record can still cost the pass time and memory**: the HTML parser builds a large tree for a
  certain shape of deeply unclosed markup before the cleaner bounds what is written. The pass has a 4 GB
  memory cap and no network; a real Parsoid document does not have that shape.

### Phase 3: images, cached as articles are visited

**What was assessed (2026-12-29).**

* **There is no usable full copy to download.** Wikimedia publishes no current media dump: the last media
  tarballs (the your.org mirror) are from 2013, and a proposal to produce them again has no date
  ([Wikipedia:Database download](https://en.wikipedia.org/wiki/Wikipedia:Database_download)). Wikimedia Commons
  as a whole is about 152 million files and 1.05 PB. English Wikipedia's articles used about 5 million distinct
  images in 2021; no newer count was found.
* **Fetching is rate-limited.** Wikimedia asks for at most two connections, 25 Mbps and one cache miss a second
  on its media servers, and a User-Agent with contact details. A sample of 112 thumbnail size checks at one
  every 1.5 seconds, with a generic User-Agent, was refused with 429 three times and cut short.
* **Only standard thumbnail widths are served**: 20, 40, 60, 120, 250, 330, 500, 960, 1280, 1920 and 3840
  pixels. The stored HTML asks for others: the 220-pixel URL of a fixture image answered 400, the 250 and 330
  ones 200. Every image URL must be rewritten to a standard width.
* **Size per image and per article** (280 random articles, 56 thumbnails measured): a 250-pixel thumbnail
  averaged 20 KB (median 13.5 KB), a 500-pixel one 57 KB (median 38 KB), and an article uses about six images,
  icons included: about 0.35 MB an article at 500 pixels, so 10,000 articles read is about 3.5 GB.
* **A copy can be kept current cheaply.** The media server sends a content fingerprint (`ETag`) and answers a
  request that quotes it with 304 and no body (checked). Its `Last-Modified` is the time the thumbnail was
  generated, not the upload time, so only the fingerprint is compared.
* **Licences.** Images are not all free. About 829,000 files hosted on English Wikipedia itself are non-free
  (fair use), and Wikimedia's own page says use outside Wikipedia "may be illegal". Each image links to its
  file page, which carries its author and licence.

**As built, 2026-12-29** ([D22](DECISIONS.md#d22)). Installed on the box on 2026-12-30: the user, the cache
directory, the unit and the firewall rule, which refused the fetcher's user Qdrant and an outside host and let
it reach `upload.wikimedia.org`. The operator set a contact address the same day and the fetcher has run since
08:59 CST: the first image asked for through the reader was redirected to Wikimedia, and the same request eight
seconds later was answered from the box's copy. In its first four minutes it saved 20 files (1.4 MB) with no
failure, no rejected file and no throttling, and the firewall's refusal counters did not move. Not yet seen on
the box, only in the tests: the re-check after 30 days, the deletion at the cap, and the pause after a 429 or
503.

* **First visit:** each image on a page is an address on the box (`/reader/media/...`), which answers with a
  redirect to Wikimedia at a standard width and tells a fetcher on the box that the image was asked for.
  **Back-fill:** the fetcher saves that image to local disk at Wikimedia's pace. **Later visits:** an image
  with a local copy is served by the box; only the missing ones come from Wikimedia. Pages are illustrated at
  once even when the fetcher is throttled, down or switched off.
* **The fetcher is its own service and Unix user** (`wiki-mirror-media.service`, `wikimirror-media`) with one
  destination in the firewall: Wikimedia's public IPv4 networks on port 443 (on loopback it may reach only
  DNS). It sends a User-Agent with the contact address in `media_contact` (the box's `mirror.yaml`, never the
  repository), does nothing at all until that is set, makes at most one request a second, and backs off as
  `Retry-After` says. **The API still opens no new
  outbound connection and writes nothing to the store or the index** (constraint 6 in
  [CLAUDE.md](../CLAUDE.md)): it tells the fetcher over a local socket and serves the cached files read-only.
  Only the page view, and only with images on, adds Wikimedia's two media hosts to `img-src`.
* **Bounded.** The cache has a size cap (`media_cache_gb`, 20 by default, generous by the figures above) and
  drops the images viewed longest ago when it is full.
* **Kept current.** Each image is stored with its fingerprint and the date it was last checked. When an article
  is opened and a cached image has not been checked for 30 days, the fetcher asks whether it changed: unchanged
  updates the date, changed replaces the copy, gone upstream (deleted or renamed) removes the copy too. A changed
  image therefore shows stale once. Images are the latest as of their last check, not matched to the snapshot's
  date; Wikipedia behaves the same way.
* **Privacy.** With remote loading on, Wikimedia sees the reading device's address and which images it loads.
  The pages send only their origin as the referrer, never the article's address; hiding the referrer altogether
  is reported to draw throttling ([T413570](https://phabricator.wikimedia.org/T413570)). A per-browser setting
  chooses between local copies plus Wikimedia (the default), local copies only, and no images.
* **In the settings page:** articles visited, images shown, served locally against from Wikimedia, files and
  bytes downloaded, re-checked, updated and removed upstream, the cache's size against its cap, the queue, the
  failures and the last throttle. Counts only: no list of visited articles is kept, and the cache (its files and
  the fetcher's private index of them) is the only trace of what was read. Two tools: refresh this article's images, and re-check every cached image at the
  fetcher's normal pace.
* **Settled when it was built:** the non-free files hosted on English Wikipedia are cached like the rest (the
  maintainer's decision); and the fetcher is told by the image request itself, never by the article's `GET`, so
  nothing another site can make a signed-in browser do reaches it ([D22](DECISIONS.md#d22) has the two
  accepted exceptions).

**Not built, and known:**

* **The fetcher has no heartbeat.** The settings page shows its last report; one that hangs shows old numbers.
* **SVG originals are never served from the box**, only their rendered thumbnails; a page that names the
  original always loads it from Wikimedia.
* **IPv6.** The firewall rule is IPv4 only, as for the build user.
* **A cached image is sent whole on every view.** The browser revalidates each time, so that a refreshed copy
  shows at once and the fetcher learns of every view, and the route does not yet answer 304 to an unchanged
  copy. On a LAN the cost is small; an `ETag` on the route would remove it.
* **"Refresh this article's images" asks for the first 90 images of a page**, which is what one burst of
  messages to the fetcher holds; a longer page's remaining images are refreshed when they are next viewed after
  their 30 days.
* **The API user can still take the build lock and the key-management lock.** Both are advisory locks that a
  read-only handle is enough for, and the API's user is in the group that can open them, as it was before the
  reader. The fetcher's unit hides both from the fetcher ([D22](DECISIONS.md#d22)); doing the same for the API
  needs the lock files moved out of what the API reads, which is not done.

### What is left on the box

Everything above this line is in the code. On the maintainer's box, as of 2026-12-30
([OPERATIONS.md](OPERATIONS.md#the-reader) has the commands):

1. **Done 2026-12-29: the update** to 0.4.0 (`wiki-mirror update`).
2. **Done 2026-12-29: `deploy/install.sh` run again.** It added the fetcher's user, its cache directory and its
   firewall rule, and enabled its unit. The rule was checked as the fetcher's user: Qdrant on loopback and an
   outside host refused, `upload.wikimedia.org` on 443 reached.
3. **Done 2026-12-30: the first pages pass** (`wiki-mirror pages-now`), 4 h 41 min and 51.0 GB
   ([Phase 2](#phase-2-real-pages)). It was the first run of the cleaner over every article and the first use
   of the pages unit's sandbox on the box (Python 3.13, systemd 252, an LXC).
4. **Done 2026-12-30: `media_contact` set** in `/etc/wiki-mirror/mirror.yaml` and `wiki-mirror-media` restarted.
   It was the fetcher's first contact with Wikimedia, and it saves copies of the images viewed
   ([Phase 3](#phase-3-images-cached-as-articles-are-visited)). The cache's cap on this box was raised the same
   day from the default 20 GB to 100 (`media_cache_gb`), to see how long that lasts; the copies made before the
   restart were kept.
5. **Left: the first pass that starts by itself**, after the catch-up that follows the build of 2027-01-02.
6. **Partly done 2026-12-30: a look in a browser.** Articles and the settings page have been opened in a
   browser, with images served from the box. The layout of the page view has not been reviewed article by
   article.

**Out of scope for the reader:** a bulk image mirror, original-size files, editing, any route that writes to the
store or the index, and Wikipedia's own stylesheets and logo.

## Article annotations

**Revised 2026-12-29.** The reader no longer depends on this work and is no longer part of it (it has its own
section, [above](#the-reader)). What remains is for agents: the kinds, payloads and reply shapes below stand.
What changes is where capture reads from. Once the reader's Phase 2 stores each article's cleaned HTML, the
annotations can be read from that file, at build time or at read time, instead of by a parser change that only a
full build delivers; Part 1's capture and store layout are to be redesigned on that basis when the work is taken
up, and the build dates below are history.

**Goal.** An article read gives the full picture, not just the prose: an agent can follow its links and its
editors' "main article" pointers without a new search, check which source backs a sentence, read infobox facts
and table data as structure, see which images the article shows, and judge how far to trust what it read.
**Done when** a `wiki_read` reply carries the window's annotations (bounded) and following a link is a plain
`wiki_read` of its target.

**Why now.** The parser keeps clean text only (`src/wiki_mirror/parse.py`): it drops link targets, references,
hatnotes, "See also", cleanup banners and `[citation needed]`, flattens infoboxes and tables, and ignores record
fields such as the Wikidata id. All of it can only be captured when an article is parsed, which happens in a
build. The monthly timer runs a full build on the 2nd of each month at 05:00 UTC (until W3, every monthly job is a
full build), so whatever capture is installed on the box before a build arrives with that build at no extra cost.
Missing a build means a hand-started rebuild (about 14 hours) or waiting for the next one. The first target, the
2026-11-02 build, was missed, and the second, the 2027-01-02 build, was given up on 2026-12-29 when capture
stopped depending on a build (the revision note above).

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

### Order and ownership

After the reader's Phase 2, which gives capture its source. Part 1 starts with a measurement on one snapshot
chunk (annotation size, the cost of reading it from the stored pages) that settles the store design, and is
large enough to split between coders by kind once the mechanism exists: the mechanism, `link`, `section` and the
article fields first, then the other kinds in parallel. Part 2 follows Part 1. Both touch the API's read path,
so they get a reviewer.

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

* A bulk mirror of image files (the reader caches the images of visited articles, [above](#the-reader)), other languages, Wiktionary, Wikidata (a strong candidate for dates, populations and constants),
  talk and user pages ([DESIGN.md §8](DESIGN.md#8-not-in-scope-now)).
* A category filter on search. [DESIGN.md §5](DESIGN.md#5-the-design) proposed one; the store keeps categories,
  but the API does not offer it yet.
* A different embedding model, at a later full rebuild, if a measurement says it is worth it
  ([DESIGN.md §12.7](DESIGN.md#127-what-forces-a-full-rebuild)).
* If the Enterprise free tier changes or ends, the wikitext dump is the fallback (a parser cost, lower text
  quality).
