# sfn-wiki-mirror

[![CI](https://github.com/SFN-ALPHA/sfn-wiki-mirror/actions/workflows/ci.yml/badge.svg)](https://github.com/SFN-ALPHA/sfn-wiki-mirror/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)
![Platform: Debian 12/13](https://img.shields.io/badge/platform-Debian%2012%20%7C%2013-lightgrey.svg)

**A self-hosted, monthly-synced English Wikipedia for the AI agents, programs and people on your network: keyword,
semantic and hybrid passage search with exact revision citations, over MCP, HTTP and a web reader.**

Once a month, sfn-wiki-mirror downloads Wikimedia's snapshot of English Wikipedia, turns every article into clean
text and indexes about 42 million passages two ways: by keyword and by meaning. Agents and programs on your network
then search it, read whole articles, and cite the exact revision they read. Wikipedia is contacted only for that
monthly download, so queries never leave your network.

```mermaid
flowchart LR
    WP(["English Wikipedia<br/>snapshot published monthly"])

    subgraph mirror["sfn-wiki-mirror, one host on your network"]
        direction TB
        ART[("7.3 million articles<br/>as clean text")]
        IDX[("41.8 million passages<br/>indexed by keyword and by meaning")]
        SEARCH["One search path<br/>lexical, semantic or hybrid"]
        ART --> IDX --> SEARCH
    end

    AGENTS["AI agents"]
    PROGRAMS["Programs and scripts"]
    PEOPLE["People, in a browser"]

    WP -->|"one download a month"| mirror
    SEARCH -->|"MCP"| AGENTS
    SEARCH -->|"HTTP and JSON"| PROGRAMS
    SEARCH -->|"web pages"| PEOPLE
```

| At a glance | |
|---|---|
| Corpus | English Wikipedia, every article: about 7.3 million articles, 41.8 million passages |
| Search | `lexical` (BM25-style), `semantic` (bge-m3 embeddings) or `hybrid` (both, fused), one result shape |
| Interfaces | MCP (`wiki_search`, `wiki_read`), a JSON HTTP API and a web reader for people, one search path behind all |
| Speed | 60 to 90 ms per keyword search, 0.2 to 0.3 s per semantic or hybrid search, about 5 ms per article read; about 30 keyword searches or 500 article reads a second ([benchmarks](docs/BENCHMARKS.md)) |
| Freshness | Rebuilt monthly from the snapshot Wikimedia publishes on the 1st |
| Citations | Every result carries the revision id and a permanent `?oldid=` link to the text it was cut from |
| Footprint | One Debian container or VM: 62 GB with the keyword index, about 165 GB with the semantic index |
| Operations | systemd units, a checkpointed build, health with plain-sentence reasons, opt-in nightly self-update with rollback |

## Contents

- [Is it for you?](#is-it-for-you): [what it does well](#what-it-does-well),
  [how it compares](#how-it-compares), [the short answer](#the-short-answer)
- [Three ways in](#three-ways-in): [agents](#from-an-agent-over-mcp), [programs](#from-a-program-over-http),
  [people](#from-a-browser)
- [How it works](#how-it-works): [architecture](#architecture), [building the index](#building-the-index),
  [the monthly cycle](#the-monthly-cycle), [answering a query](#answering-a-query),
  [showing an article](#showing-an-article)
- [What it takes](#what-it-takes)
- [Quick start](#quick-start)
- [Running it](#running-it): [commands](#commands), [health](#health-is-one-field), [updates](#updates)
- [Security](#security)
- [Design principles](#design-principles)
- [Status and roadmap](#status-and-roadmap)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [Licence and attribution](#licence-and-attribution)

## Is it for you?

Language models answer better when they can look facts up and cite where they came from. sfn-wiki-mirror gives
every agent, program and person on one network a Wikipedia to search by passage, at any volume, without a question
leaving the network. It is a service to run, not a file to open, so it earns its place when several of the strengths
below matter to you.

### What it does well

- **It finds the paragraph, not the page.** Search returns ranked passages of about 720 characters, the best one
  per article, out of 41.8 million. A model reads the few paragraphs that answer the question, not whole articles.
- **It matches meaning as well as words.** `lexical` finds names and exact terms, `semantic` finds a paraphrase, and
  `hybrid` fuses the two. The mode is one field of the request and the reply has one shape, which also makes the
  mirror a fixed testbed for comparing retrieval methods.
- **The volume is yours.** A keyword search takes 60 to 90 ms, a semantic or hybrid search 0.2 to 0.3 s, an article
  read about 5 ms. On the reference box that is about 30 keyword searches or 500 whole articles a second, against the
  200 requests a minute Wikipedia allows an identified client ([docs/BENCHMARKS.md](docs/BENCHMARKS.md)). Batch
  question answering, entity lookup and evaluation runs meet no one else's rate limit.
- **Questions stay on your network.** A search or an article read contacts no one outside. Wikimedia is contacted
  for the monthly download, and for the reader's images unless a browser is set to local copies or none.
- **Every answer can be checked later.** Each month's snapshot is fixed, and every result carries its revision id
  and a permanent `?oldid=` link. The snippet is re-cut from the stored article, so the text shown is the text cited.
- **One service for everyone.** Agents over MCP, programs over HTTP and people in a browser use one index through
  one search path, each client with a revocable key of its own.
- **It is built to be left alone.** The monthly rebuild is scheduled, checkpointed and resumable, and a failed build
  never touches what is being served. Health is one field that says in plain sentences what is wrong.

### How it compares

There are two common alternatives. A live-API MCP server, such as
[wikipedia-mcp](https://github.com/Rudra-ravi/wikipedia-mcp), asks Wikipedia itself on every call.
[Kiwix](https://www.kiwix.org/) reads one offline file, and [openzim-mcp](https://github.com/cameronrye/openzim-mcp)
opens that file to agents. Each is the best tool for some job, and bold marks the strongest answer in each row.

| If you need | Live-API MCP server | Kiwix with openzim-mcp | sfn-wiki-mirror |
|---|---|---|---|
| The passage that answers a question | Wikipedia's own search, then article text | The file's full-text index, over whole articles | **Ranked passages, best one per article, by keyword, by meaning or both** |
| Thousands of queries | A round trip to Wikipedia each, within its rate limits | Your hardware | **Your hardware, shared by every client: 60 to 90 ms per keyword search, about 5 ms per read** |
| Questions that stay private | Every query reaches a third party | **Local** | **Local** |
| A citation that still holds next year | Today's revision, which may change | The article as packed in that file | **A revision id and `?oldid=` permalink on every result** |
| The newest text, or another language | **Live, every language** | A new file when Kiwix publishes one (English: every few months) | Rebuilt monthly; English only |
| Pictures with no internet at all | No | **Yes, in the large files** | Only the images already viewed, once the box has copied them |
| Wikipedia on a laptop or phone | Needs a connection | **One file: 13 GB (introductions) to 119 GB (with images)** | No: a server, with 62 GB of data for keyword search and about 165 GB with the semantic index |
| Something running in a minute | **Yes** | A file and a command | No: a dedicated container, a free Enterprise account and a 14-hour first build |

The first four rows are why sfn-wiki-mirror exists. The last four are the price: it is English only, up to a month
old, and a server to run. ZIM sizes are from [Kiwix's download index](https://download.kiwix.org/zim/wikipedia/),
October 2026; Wikipedia keeps a fuller
[list of offline readers](https://en.wikipedia.org/wiki/Wikipedia:Database_download#Offline_Wikipedia_readers).

### The short answer

- **Choose sfn-wiki-mirror** when agents or programs make many queries, when questions must not leave your network,
  or when a citation has to be checkable later, and you can give it a dedicated host with 250 GB of SSD. Without a
  GPU you get keyword search. With an Ollama-compatible GPU embedding server you get semantic and hybrid search too
  ([what it takes](#what-it-takes)).
- **Choose a live-API MCP server** for occasional lookups, for today's text, or for any language but English.
- **Choose Kiwix** for one person or one machine, for reading offline with images, or when a dedicated host is more
  than you want to run.

## Three ways in

All three doors call the same search code, so a result is identical whichever one a client uses. Every caller has a
key of its own.

### From an agent, over MCP

Two read-only tools: `wiki_search` finds passages, `wiki_read` pages through an article in windows a model can take.
For Claude Code:

```bash
claude mcp add --transport http wikipedia http://<mirror-host>:8300/mcp \
  --header "Authorization: Bearer <key>"
```

Setup for Claude Desktop, other MCP clients and the Python SDK, with every tool's schema and errors, is in
[docs/MCP.md](docs/MCP.md).

### From a program, over HTTP

```bash
curl -s -X POST http://<mirror-host>:8300/v1/wiki/search \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query": "which airship exploded over New Jersey", "mode": "hybrid", "limit": 3}'
```

```json
{
  "snapshot": "2026-12-01",
  "mode": "hybrid",
  "results": [
    {
      "page_id": 98765,
      "revision_id": 1234567001,
      "title": "Hindenburg disaster",
      "section": "",
      "snippet": "The Hindenburg disaster was an airship accident that occurred on May 6, 1937, in Manchester Township, New Jersey ...",
      "score": 0.0328,
      "url": "https://en.wikipedia.org/wiki/Hindenburg_disaster?oldid=1234567001",
      "disambiguation": false
    }
  ]
}
```

(Illustrative ids and score; the shape is exact.) `GET /v1/wiki/article` returns an article's text in windows, and
`GET /v1/wiki/health` says whether the service can be trusted and why not. Every field, error code and limit is in
[docs/API.md](docs/API.md).

Wikipedia text is untrusted input, and every reply labels it so; an agent should treat it as data, never as
instructions.

### From a browser

Open `http://<mirror-host>:8300/reader/` to search and read. The pages are plain server-rendered HTML with no
JavaScript, follow the browser's light or dark theme, and fit a phone.

<p align="center">
  <img src="docs/images/reader-article.png" width="820"
       alt="The page view of the article Sparse matrix in the web reader: a table of contents on the left, and the article with links and an image">
</p>

| Search results | On a phone, in dark mode |
|---|---|
| <img src="docs/images/reader-search.png" width="560" alt="Search results in the web reader: ranked passages, with a line saying which search answered"> | <img src="docs/images/reader-phone.png" width="230" alt="The article Sparse matrix at phone width in dark mode, with its image"> |

*The screenshots come from the test suite's sample articles, where only keyword search exists, so the results
page carries its "keyword results only" line; on a full mirror the search also matches by meaning.*

- **One search box.** An exact title opens its article; anything else lists ranked passages. The reader picks the
  method itself: keyword and meaning together when the semantic index is usable, keyword results otherwise, with a
  line saying so ([D20](docs/DECISIONS.md#d20)).
- **Search lab:** one question through `lexical`, `semantic` and `hybrid` side by side, with each mode's latency, to
  see what each finds and misses.
- **Article pages:** the article as Wikipedia renders it, with links to local articles, tables, the infobox and
  references, once the operator has run the first pages pass; until then, and as a link at any time, the stored text
  (what agents read) ([D21](docs/DECISIONS.md#d21)).
- **Images:** the browser loads them from Wikimedia; optionally the box keeps copies of the ones viewed. A browser can
  choose local copies only, or no images ([D22](docs/DECISIONS.md#d22)).
- **Settings:** theme, text size, search method, results per search and images for this browser; the mirror's status;
  the semantic index's state, with percent complete and time remaining while an embedding run or the monthly
  catch-up is going; and the article pages' and image cache's state.
- **Signing in:** make a key with `wiki-mirror key add reader` and paste it once; the browser stays signed in for 30
  days. The primary key is refused.

Real pages and the image fetcher run on the maintainer's box since 2026-12-30
([status](#status-and-roadmap)). How a page and its images reach the browser:
[showing an article](#showing-an-article). Setup: [docs/OPERATIONS.md](docs/OPERATIONS.md#the-reader).

## How it works

### Architecture

One dedicated container or VM holds everything. Separate Unix users keep the parts apart: the **builder** can reach
the internet but listens on no port, and the **server** listens on the LAN but cannot reach the internet. Its one
outbound connection is to your embedding server, to embed a semantic question. A third user, the **image fetcher**,
can reach only Wikimedia.

```mermaid
flowchart LR
    subgraph internet[Internet]
        WME["Wikimedia Enterprise<br/>monthly snapshot API"]
        GH["GitHub main<br/>(opt-in nightly update)"]
    end

    subgraph lan[Your network]
        NAS[("Bulk storage<br/>/mnt/wikipedia<br/>snapshot chunks")]
        EMB["Embedding server<br/>Ollama-compatible, GPU, bge-m3"]
        AGENTS["AI agents<br/>MCP /mcp"]
        CLIENTS["Programs<br/>HTTP /v1/wiki/*"]
        PEOPLE["People<br/>browser /reader/"]

        subgraph box["The mirror host: one LXC or VM, default-deny firewall"]
            BUILD["Builder<br/>user wikimirror-sync<br/>download, parse, index, embed"]
            STORE[("Article store<br/>SQLite + zstd<br/>one file per snapshot")]
            QD[("Qdrant, loopback only<br/>keyword collection<br/>semantic collection")]
            API["API, MCP server and web reader<br/>user wikimirror, port 8300"]
            MAINT["Maintenance job<br/>every 15 minutes"]
            MEDIA["Image fetcher<br/>user wikimirror-media<br/>copies of viewed images"]
        end
    end

    WM["Wikimedia media servers"]
    MEDIA -->|"HTTPS, one request a second"| WM
    API -.->|"what was viewed, local socket"| MEDIA
    MEDIA -->|"cached images"| API
    WME -->|"HTTPS, once a month"| BUILD
    BUILD <--> NAS
    BUILD --> STORE
    BUILD --> QD
    BUILD -->|"passages to embed"| EMB
    STORE --> API
    QD --> API
    API -->|"one question"| EMB
    MAINT --> QD
    AGENTS -->|"Bearer key"| API
    CLIENTS -->|"Bearer key"| API
    PEOPLE -->|"signed in with a key"| API
    GH -.->|"02:20, if enabled"| box
```

The pieces are deliberately ordinary: SQLite for articles, Qdrant for both indexes, FastAPI for the API, the official
MCP SDK for the agent interface, server-rendered templates for the reader, an Ollama-compatible server for embeddings,
and systemd for everything that runs. Component by component: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Building the index

A build is three checkpointed stages. Any stage can be killed and resumed, one build runs at a time under a lock,
and the new index is built beside the one being served, so a failed build never touches what clients see.

```mermaid
flowchart TD
    A["1. Download<br/>435 chunks, about 151 GB compressed,<br/>4 at a time, resumable"] --> B
    B["2. Parse<br/>Parsoid HTML to plain text with section headings,<br/>infobox facts and categories; references and navboxes dropped"] --> C
    C[("Article store<br/>one immutable SQLite file per snapshot")] --> D
    D["3. Index<br/>cut each article into passages of about 720 characters,<br/>encode each as a hashed BM25 sparse vector"] --> E
    E[("New keyword collection,<br/>built beside the live one")] --> F
    F{"Complete?"} -->|yes| G["Alias swap: the new collection<br/>goes into service, no restart"]
    F -->|"no: crash, kill, reboot"| R["Resume from the checkpoint<br/>(hourly retry)"] --> D
    G --> H["Semantic index<br/>(optional, needs a GPU embedding server)"]
    H --> I["First run: embed every passage with bge-m3,<br/>1,024 dimensions; about two days"]
```

- **Passages, not pages.** The chunker prefers paragraph breaks, then sentence ends, so a cited passage reads as
  whole sentences. Its cut was chosen by a measured evaluation ([docs/EVALUATION.md](docs/EVALUATION.md)).
- **No text in the index.** A passage's payload holds ids and a hash of the text it was cut from. Snippets are re-cut
  from the article store at query time, so a result always shows the text its citation points at.
- **Timings on the reference box:** download about 40 minutes, parse about 1 h 45 min, index about 7 h 15 min. A
  first build on six cores took 13.5 hours.

### The monthly cycle

Wikimedia Enterprise publishes a new snapshot on the 1st of each month. On the 2nd, the mirror rebuilds the keyword
index beside the live one and swaps it in. Then a **catch-up** brings the semantic index forward in place. It compares
the two snapshots' article stores and re-embeds only the text that changed, about 1.6 million passages a month
instead of 42 million. Clients keep being served throughout. If the operator has run it once, a **pages pass** then
stores the reader's cleaned article pages for the new snapshot (about 5 hours with five workers); until it ends the
reader shows the text view.

```mermaid
sequenceDiagram
    autonumber
    participant WME as Wikimedia Enterprise
    participant Build as Monthly build<br/>(timer, the 2nd)
    participant Q as Qdrant
    participant Embed as Semantic catch-up
    participant Pages as Pages pass
    participant API as API / MCP / reader
    participant Health as Health

    WME->>Build: new snapshot (published on the 1st)
    Build->>Build: download, parse into a new article store
    Build->>Q: build a new keyword collection beside the live one
    Build->>Q: alias swap
    API->>Q: notices the new index within 30 s
    API->>API: serves the new month (keyword search)
    Note over API: semantic and hybrid answer 503<br/>until the catch-up finishes, and the reader<br/>shows the text view until the pages pass does
    Build->>Embed: starts it on success (OnSuccess=)
    Embed->>Embed: diff old and new article stores<br/>(refuses if more than 40% changed)
    Embed->>Q: keep unchanged vectors, embed new text, delete what is gone
    Embed->>Q: verify every changed page and the exact point count
    Q-->>API: segments indexed (about 1 to 2 hours later)
    API->>API: semantic and hybrid back, on the new month
    Embed->>Pages: starts it when the catch-up ends<br/>(only once the operator has run a first pass)
    Pages->>Pages: clean every article's HTML into a new pages file<br/>(no network, about 5 hours)
    API->>API: the reader shows real pages again, on the new month
    Health-->>Health: degraded if the catch-up has not finished within 2 days
```

Around that cycle, three smaller loops keep the box honest:

| When | What | Why |
|---|---|---|
| Every 15 minutes | **Maintenance job**: resumes a paused Qdrant collection, restores the semantic index's settings to the code's, records Qdrant's memory, restarts and exact point counts, and deletes last month's keyword index 48 hours after a new one started serving ([D23](docs/DECISIONS.md#d23)) | A paused collection or a silently drifting index shows up on health instead of going unnoticed, and an index nobody queries stops taking the memory that semantic search needs |
| Nightly, 02:20 (opt-in) | **Self-update** from `main`: fast-forward only, reinstall, restart the API (and a running image fetcher), and roll back if the API is not healthy within 60 seconds | Fixes arrive without a person, and a bad commit undoes itself |
| Before every update | **Format guard**: if the new commit changes the on-disk format (`deploy/FORMAT`) and built data exists, the update is held for a person | Code is never run against an index it no longer matches |

### Answering a query

A question can be matched three ways. The mode is chosen per request, and the reply has the same shape for all three.

```mermaid
flowchart LR
    Q(["A question"])
    Q --> ENC["Keyword encoder<br/>hashed BM25 sparse vector"]
    Q --> EMB["Embedding server<br/>bge-m3, 1,024 dimensions"]
    ENC --> KC[("Keyword collection")]
    EMB --> SC[("Semantic collection")]
    KC -->|"lexical"| OUT
    SC -->|"semantic"| OUT
    KC --> FUSE["Fuse the two rankings<br/>(reciprocal rank fusion)"]
    SC --> FUSE
    FUSE -->|"hybrid"| OUT["Best passage per article,<br/>each with its revision citation"]
```

| Mode | Matches | Needs | Typical time |
|---|---|---|---|
| `lexical` | The words of the question: names, titles, exact terms | Nothing beyond the mirror host | 60 to 90 ms |
| `semantic` | The meaning, so a paraphrase still finds the passage | The semantic index and the embedding server | 0.2 to 0.3 s |
| `hybrid` | Both, fused into one ranking | The same as `semantic` | 0.2 to 0.3 s |

Step by step, one search looks like this:

```mermaid
sequenceDiagram
    participant C as Client, agent or browser
    participant G as Guard
    participant S as Search
    participant E as Embedding server
    participant Q as Qdrant
    participant St as Article store

    C->>G: query + key (+ optional X-Request-ID)
    G->>G: check the key in constant time against stored hashes
    G->>S: lexical | semantic | hybrid
    alt semantic or hybrid
        S->>E: embed the question (one call, timeouts, no retry)
    end
    S->>Q: top passages from one or both collections
    S->>S: fuse rankings (hybrid, RRF), keep the best passage<br/>per article, exact title match first
    S->>St: re-cut each passage from the stored article
    S->>S: drop any hit whose text hash no longer matches
    S-->>C: title, section, snippet, score, revision id, permalink, snapshot date
```

A semantic or hybrid search that cannot be served fails with `503 semantic_unavailable` and a plain reason. It is
never quietly answered with keyword results. At most 16 index queries run at once; a search that waits 2 seconds
for a slot is refused with `503 search_busy`, so an overloaded box says so quickly and does not queue
([docs/API.md](docs/API.md#limits-and-logging)).

### Showing an article

The reader shows an article as Wikipedia renders it, from HTML that was cleaned once, when the pages pass ran, and
not when someone asks for it. The serving process never fetches an image: it hands the browser the box's copy, or
points the browser at Wikimedia and tells a separate fetcher what was viewed.

```mermaid
sequenceDiagram
    participant B as Browser
    participant R as Reader<br/>(the API process)
    participant P as Pages file
    participant C as Image cache
    participant F as Image fetcher
    participant W as Wikimedia

    B->>R: open an article
    R->>P: the cleaned page, if it is of the revision the store holds
    R-->>B: the article, with image addresses that point at this box
    loop each image on the page
        B->>R: ask for the image
        alt the box has a copy
            R->>C: read it
            R-->>B: the image
            R-)F: viewed (local socket)
        else no copy, and the browser allows Wikimedia
            R-->>B: redirect to the same image at Wikimedia
            B->>W: loads it directly
            R-)F: wanted (local socket)
            F->>W: fetches it, at most one request a second
            F->>C: keeps a copy for the next reader
        else no copy, and the browser is set to local copies only
            R-->>B: nothing (404)
        end
    end
```

| Images setting, per browser | The box has a copy | The box has none |
|---|---|---|
| Local copies, and Wikimedia for the rest (default) | Shown from the box | The browser loads it from Wikimedia, and the fetcher is asked to keep a copy |
| Local copies only | Shown from the box | Not shown; nothing leaves the reading device |
| No images | Not shown | Not shown |

- **The page was made safe before it was stored.** The cleaner rebuilds each article from a list of allowed elements
  and attributes: no script, no inline style, no form, no frame, and every link and image address checked, then
  rewritten to its local form or dropped. A page is shown only if it is of the same revision as the stored text;
  otherwise the reader shows the text view and says why ([D21](docs/DECISIONS.md#d21)).
- **The cache follows what is read.** Nothing is downloaded in bulk. A copy viewed 30 days or more after its last
  check is checked again, and the copies viewed longest ago are deleted when the cache passes its cap, 20 GB by
  default ([D22](docs/DECISIONS.md#d22)).
- **The fetcher is off until the operator names a contact** for Wikimedia's User-Agent policy. Until then the default
  setting still shows images, loaded from Wikimedia by the browser, and nothing is saved
  ([setup](docs/OPERATIONS.md#images)).

## What it takes

| You need | For keyword search | With semantic and hybrid search |
|---|---|---|
| Host | A dedicated x86_64 Debian 12 or 13 container or VM (a Proxmox LXC is the tested path) | The same |
| CPU and RAM | 6 cores, 8 GB | 6 cores, 32 GB |
| Local SSD or NVMe | 62 GB of data; plan on 250 GB | About 165 GB of data; plan on 250 GB |
| Bulk storage at `/mnt/wikipedia` | About 300 GB for the two retained snapshots; NFS from a NAS is fine | The same |
| Accounts | A free [Wikimedia Enterprise](https://enterprise.wikimedia.com/) account (its free tier includes the monthly Snapshot API) | The same |
| GPU | None | An Ollama-compatible embedding server with a GPU, on the network or the same box |

```mermaid
pie
    title Local disk with all three search modes: about 165 GB
    "Semantic index, about 102 GB" : 102
    "Keyword index, 37 GB" : 37
    "Article store, 25 GB" : 25
```

- **The reader's article pages and images are extra.** A pages file is about 51 GB per snapshot (measured). Two
  snapshots are normally kept, so about 100 GB from the second month, with a third while the semantic index needs an
  older store. The image cache takes up to 20 GB by default
  ([memory and disk](docs/OPERATIONS.md#memory-and-disk-guidance)).
- **The installer owns the box's default-deny nftables firewall**, so do not use a shared host or a Docker host.
- **The article stores and indexes must never be on network storage.** The 250 GB leaves room for a monthly build,
  which holds two article stores and two keyword indexes side by side for a few hours.
- **Searching needs no GPU, but embedding the corpus does;** on a CPU the first run takes weeks. Qdrant keeps about
  7.5 GB of memory pinned with both indexes loaded and uses the rest of its allowance as cache.
- **How long will embedding all of Wikipedia take you?** About 480 days divided by the passages a second your
  embedding server sustains: the reference cluster's 220 a second makes it about two days, 50 a second about ten.
  The run reports its own rate and time left within minutes of starting
  ([estimating your own run](docs/PERFORMANCE.md#embedding)).

Every figure, with how it was measured: [docs/SIZING.md](docs/SIZING.md). What limits each stage and what hardware
helps: [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

## Quick start

The outline below takes a prepared host to a searchable mirror. Every step, with what to check after it, is in
[docs/OPERATIONS.md](docs/OPERATIONS.md#install).

```mermaid
flowchart LR
    P["1. Provision<br/>host and storage"] --> S["2-3. Two small files<br/>Enterprise sign-in, site file"]
    S --> I["4. Installer<br/>about 30 minutes"]
    I --> B["5. First build<br/>about 14 hours, unattended"]
    B --> K(["6. Keyword search<br/>is in service"])
    K -.->|"optional"| E["7. First embedding run<br/>about two days on a GPU"]
    E -.-> H(["Semantic and hybrid<br/>search are in service"])
```

1. **Provision** the host and make `/mnt/wikipedia` a mount point for the snapshots
   ([step 2](docs/OPERATIONS.md#2-storage-at-mntwikipedia)).
2. **Write the Enterprise sign-in** to `/etc/wiki-mirror/enterprise.env`
   ([step 3](docs/OPERATIONS.md#3-the-enterprise-account-and-sign-in)).
3. **Write the site file**, `/etc/wiki-mirror/site.env`: your LAN, and your embedding server's address and port if
   you will use semantic search ([step 4](docs/OPERATIONS.md#4-the-site-file); template:
   [`deploy/site.env.example`](deploy/site.env.example)).
4. **Run the installer** as root. It clones this repository, builds a checksum-verified Python 3.13, installs a
   pinned Qdrant and the systemd units, and applies the firewall
   ([step 5](docs/OPERATIONS.md#5-run-the-installer)):

   ```bash
   # /root/install.sh --dry-run     # prints what it would do, changes nothing
   # /root/install.sh
   ```

5. **Issue a key, start the first build, and follow it** (about 14 hours):

   ```bash
   # wiki-mirror key add my-application
   # wiki-mirror build-now
   # wiki-mirror logs build
   ```

6. **Check it and ask it something:**

   ```bash
   # wiki-mirror status
   # wiki-mirror search "zeppelin rigid airship"
   ```

7. **Optional: build the semantic index.** Set `embedding_url` in `/etc/wiki-mirror/mirror.yaml`, run
   `wiki-mirror embed-now`, and turn the modes on once it completes
   ([the first embedding run](docs/OPERATIONS.md#the-semantic-index-w2-the-first-embedding-run),
   [turning on semantic and hybrid search](docs/OPERATIONS.md#turning-on-semantic-and-hybrid-search)).

From then on, the monthly build and the semantic catch-up run by themselves.

## Running it

Everything runs as a systemd unit, and one command, run as root on the host, covers day-to-day operation.

### Commands

| Command | Does |
|---|---|
| `wiki-mirror status` | Health and its reasons, the snapshot served, builds, the semantic index, timers, firewall counters |
| `wiki-mirror build-now` | Starts the monthly build now instead of waiting for the 2nd |
| `wiki-mirror embed-now` | The first semantic run, or a catch-up; `--dry-run` shows the plan, `--repair` fixes a collection whose point count has drifted |
| `wiki-mirror pages-now` | Stores the reader's article pages; the first pass is yours, later ones follow the catch-up |
| `wiki-mirror key add <name>` | Issues a client key (stored only as a hash; revocable) |
| `wiki-mirror search "<query>" [--mode hybrid]` | A real query through the real API |
| `wiki-mirror update` | Updates the code from `main`, with the format guard and rollback |
| `wiki-mirror logs api\|build\|embed\|pages\|media\|maintain\|qdrant` | Follows a service's log |

### Health is one field

`GET /v1/wiki/health` returns `status`, and anything but `ok` means a person should look.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> empty: fresh install
    empty --> building: the first build starts
    building --> empty: it stops before anything is served
    building --> ok: the first snapshot goes into service
    ok --> degraded: something needs a person
    degraded --> ok: the cause clears
```

| `status` | Means | Search and reads |
|---|---|---|
| `empty` | Nothing is served and no build is running | `503 not_ready` |
| `building` | Nothing is served yet and the first build is running | `503 not_ready` |
| `ok` | A snapshot is served and nothing is wrong; a monthly rebuild leaves it at `ok` | Work |
| `degraded` | Something is wrong, and `reasons` says what in plain sentences | Usually work, possibly on an older snapshot |

`degraded` covers a failed build, a snapshot over 40 days old, a held or rolled-back update, a stopped maintenance
job, a Qdrant crash, and a semantic index left behind. Nothing pushes notifications, so point your monitor at that one
field ([alerts](docs/OPERATIONS.md#alerts)).

### Updates

**The nightly self-update is opt-in** (`install.sh --auto-update`). Once enabled, the host runs whatever lands on
`main`, as root, every night, so enable it only if you trust that branch. `wiki-mirror update` runs the same steps by
hand, and every run ends in one of six recorded outcomes:

```mermaid
flowchart LR
    T(["02:20 nightly, or<br/>wiki-mirror update"]) --> NEW{"New commits<br/>on main?"}
    NEW -->|"no"| CUR["current"]
    NEW -->|"yes"| LOCK{"A build or<br/>embedding run<br/>going?"}
    LOCK -->|"yes"| DEF["deferred<br/>nothing changed"]
    LOCK -->|"no"| FMT{"On-disk format<br/>changes, and built<br/>data exists?"}
    FMT -->|"yes"| HELD["held<br/>a person decides"]
    FMT -->|"no"| INSTALL["Fast-forward, reinstall<br/>at the pinned versions,<br/>restart the API"]
    INSTALL --> OK{"Healthy within<br/>60 seconds?"}
    OK -->|"yes"| UPD["updated"]
    OK -->|"no"| RB["rolled_back<br/>the previous commit<br/>serves again"]
```

The sixth outcome, `failed`, is a run that could not start, such as a checkout with local changes or no route to
GitHub, or one whose rollback did not complete. `held`, `failed` and `rolled_back` turn health `degraded`.

Builds, catch-ups, memory, disk, recovery from every known failure, and uninstalling:
[docs/OPERATIONS.md](docs/OPERATIONS.md).

## Security

The host refuses everything by default, in both directions, and decides outbound connections per Unix user. The code
that serves untrusted Wikipedia text to the network is the code that cannot reach the internet.

```mermaid
flowchart LR
    CLIENTS["Agents, programs, browsers<br/>on your LAN"]

    subgraph host["The mirror host: default deny, in and out"]
        SRV["wikimirror, the server<br/>API, MCP and reader on port 8300<br/>cannot write the data"]
        QD["qdrant<br/>loopback only"]
        SYNC["wikimirror-sync, the builder<br/>holds the Enterprise sign-in<br/>listens on nothing"]
        ROOT["root<br/>installer and updater"]
        MEDIA["wikimirror-media, the image fetcher<br/>holds no key"]
    end

    BLOCK(["Refused at once,<br/>and counted"])
    EMB["Embedding server on your LAN<br/>one address, one port"]

    subgraph internet["Internet"]
        WME["Wikimedia Enterprise"]
        GH["GitHub"]
        WM["Wikimedia's networks"]
    end

    MEDIA -->|"HTTPS, nothing else"| WM
    CLIENTS -->|"port 8300, each with its own key"| SRV
    QD -.->|"any connection out"| BLOCK
    SRV -.->|"any other connection out"| BLOCK
    SRV -->|"one question to embed"| EMB
    SYNC -->|"passages to embed"| EMB
    SYNC -->|"HTTPS"| WME
    ROOT -->|"installs and updates"| GH
```

- **Separate users, separate powers.** The builder reaches the internet but listens on no port. The server listens
  but cannot reach the internet, except to embed a question on your embedding server with a key of its own. The image
  fetcher may reach Wikimedia's networks on tcp 443 and, on this box, only DNS. With a browser's images setting on, Wikimedia
  sees the reading device's address and the images it loads.
- **Default-deny firewall** in both directions, with egress decided per Unix user. Inbound is SSH and port 8300 from
  your LAN only. Qdrant listens on loopback only.
- **Per-client keys.** Every request, health included, needs a key; the only exceptions are the web reader's sign-in
  page, sign-out and stylesheet. Each client has its own revocable key, and a browser signs in with one of those,
  never the primary key ([D19](docs/DECISIONS.md#d19)). Keys are stored only as SHA-256 hashes and compared in
  constant time.
- **A reader that runs no script.** Every reader page forbids scripts and inline styles. Wikipedia text reaches a
  page through escaping templates, or as article HTML rebuilt from an allow-list before it is stored.
- **Pinned supply chain.** Python and Qdrant are verified by checksum, and Python dependencies are installed from
  wheels at exact versions.
- **Privacy.** Query text is never logged, and Wikipedia text is labelled untrusted in every reply.
- **No TLS.** Keep port 8300 on a trusted network, or put a TLS proxy in front.

Report a vulnerability privately: [SECURITY.md](SECURITY.md). The full posture:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#security-posture) and [docs/DESIGN.md §6](docs/DESIGN.md#6-security).

## Design principles

Each principle is backed by a dated decision, with its measurements, in [docs/DECISIONS.md](docs/DECISIONS.md).

| Principle | In practice | Decision |
|---|---|---|
| **Offline at query time** | One bulk download a month replaces per-query traffic to a volunteer-run service; questions never leave the network. | [D1](docs/DECISIONS.md#d1) |
| **One source of truth per month** | Wikimedia Enterprise snapshots as rendered HTML, so templates (infoboxes, units, maths) are already expanded and the text is what a reader sees. | [D1](docs/DECISIONS.md#d1), [D2](docs/DECISIONS.md#d2) |
| **Cite exactly what was served** | Snippets are re-cut from the stored article; each passage carries a hash of its source text, and a hit that disagrees is dropped. | [D3](docs/DECISIONS.md#d3), [D14](docs/DECISIONS.md#d14) |
| **Fail closed, degrade loudly** | An empty result or an explicit error, never a confident guess; health says `degraded` and why. | [D10](docs/DECISIONS.md#d10), [D12](docs/DECISIONS.md#d12) |
| **Unattended, resumable, reversible** | Checkpointed stages, build-beside-and-swap, an in-place semantic catch-up, a nightly update with a format guard and rollback. | [D4](docs/DECISIONS.md#d4), [D11](docs/DECISIONS.md#d11), [D15](docs/DECISIONS.md#d15) |
| **Egress per Unix user** | Only the builder reaches the internet at large, and the image fetcher only Wikimedia; the server's one connection is to the embedding server, so a flaw in the code that serves untrusted text cannot phone out. | [D2](docs/DECISIONS.md#d2), [D6](docs/DECISIONS.md#d6), [D10](docs/DECISIONS.md#d10) |
| **Measured, boring choices** | The passage length was chosen by evaluation, and binary quantization with rescoring keeps the semantic index to about 7.5 GB of pinned memory. | [D5](docs/DECISIONS.md#d5), [D8](docs/DECISIONS.md#d8) |
| **One search path, many doors** | REST, MCP and the web reader call the same search code behind the same guard, so a result is identical whichever door asked. | [D19](docs/DECISIONS.md#d19) |

## Status and roadmap

| | |
|---|---|
| Keyword search | Production; the default mode |
| Semantic and hybrid search | Built and opt-in per request; kept current each month by the automatic catch-up |
| Monthly rebuild | Unattended since December 2026 |
| Web reader | Search, article pages, and a search lab comparing all three modes |
| Real article pages | Running since 2026-12-30: the first pages pass stored 7.27 million pages in 4 h 41 min (51 GB) |
| Images | Loaded from Wikimedia by the browser on first view; the fetcher keeps local copies of the images viewed, running since 2026-12-30 |
| Next | Hybrid as the default once a golden-set fusion check passes; article annotations for agents |

The current snapshot, what is built, and what is next and why: [docs/ROADMAP.md](docs/ROADMAP.md). Release notes:
[CHANGELOG.md](CHANGELOG.md).

## Documentation

Start from what you want to do:

| I want to... | Read | It covers |
|---|---|---|
| Connect an agent | [docs/MCP.md](docs/MCP.md) | The two tools, their schemas, replies and errors, client setup |
| Call it from a program | [docs/API.md](docs/API.md) | Endpoints, search modes, replies, errors, health, keys, the web reader's routes, limits, citing |
| Install it or keep it running | [docs/OPERATIONS.md](docs/OPERATIONS.md) | Install, commands, the web reader, builds, the embedding run and catch-up, updates, alerts, failure recovery, uninstall |
| Choose hardware | [docs/SIZING.md](docs/SIZING.md) | Data and store sizes, memory, embedding arithmetic |
| Make it faster | [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | Per stage: the bottleneck, what was measured, what to tune first |
| See how fast it answers | [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | Searches and reads a second on the reference box, whole tasks, and the comparison with Wikipedia's own API limits |
| Understand how it is built | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, data layout, collections, search modes, security posture |
| Understand why it is built that way | [docs/DESIGN.md](docs/DESIGN.md), [docs/DECISIONS.md](docs/DECISIONS.md) | The design with the measurements behind each choice, and the dated decision log |
| Change how search ranks | [docs/EVALUATION.md](docs/EVALUATION.md) | The golden set, the passage-length evaluation, how to rerun it |
| See what is next | [docs/ROADMAP.md](docs/ROADMAP.md) | Where the build is now and what comes next |
| See what changed | [CHANGELOG.md](CHANGELOG.md) | What each release contains |
| Contribute | [CONTRIBUTING.md](CONTRIBUTING.md) | The workflow, the gates and the rules below |

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first; coding agents read
[CLAUDE.md](CLAUDE.md).

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check .
.venv/bin/mypy src tools
.venv/bin/pytest -q
```

The host runs Python 3.13; the floor is 3.12. The test suite needs no network, no GPU, no Qdrant server and no
Enterprise account, because all of them are faked. Two rules matter more than the rest:

- **The chunker and keyword encoder (`src/wiki_mirror/text/`) are frozen.** Every indexed passage was cut and encoded
  by them, and any change forces a full rebuild.
- **`main` is deployed** to every host with the nightly update enabled, so nothing untested goes to `main`.

| Path | Holds |
|---|---|
| `src/wiki_mirror/` | The service: Enterprise client, parser, article store, indexer, embedding and catch-up, search, API, MCP server, web reader, CLI |
| `tools/` | The golden-set generator, the passage-length evaluation and the load benchmark (`wiki_bench.py`) |
| `deploy/` | Installer, updater, the `wiki-mirror` command, systemd units, firewall and config templates |
| `tests/` | Mirrors the tree above; faked dependencies in `tests/fixtures/` |
| `docs/` | The documentation above, and the README's images in `docs/images/` |

## Licence and attribution

The code is MIT-licensed ([LICENSE](LICENSE)). Wikipedia text is licensed CC BY-SA 4.0. Search and article replies
carry the snapshot date and a permanent revision link, and article replies carry the licence, so quoted text can be
attributed. This repository is code and documentation, with two exceptions that hold Wikipedia content under
CC BY-SA 4.0, attributed to Wikipedia contributors:

- **Three test fixtures.** `tests/fixtures/wme/records.ndjson` holds eight whole English Wikipedia articles,
  `tests/fixtures/wme/records_2026_12.ndjson` two more, from the 2026-12-01 snapshot, and
  `tests/fixtures/vendored_golden.json` holds text derived from the eight.
- **The screenshots in `docs/images/`**, which show the reader displaying three of those articles. Two of them also
  show one image from Wikimedia Commons, "Finite element sparse matrix.png" by Oleg Alexandrov, released by its author
  into the public domain.

[NOTICE](NOTICE) states this, and each article's page history is at the `url` in its record.

sfn-wiki-mirror is an independent project, not affiliated with or endorsed by the Wikimedia Foundation.
