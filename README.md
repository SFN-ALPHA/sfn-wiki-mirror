# sfn-wiki-mirror

[![CI](https://github.com/SFN-ALPHA/sfn-wiki-mirror/actions/workflows/ci.yml/badge.svg)](https://github.com/SFN-ALPHA/sfn-wiki-mirror/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)
![Platform: Debian 12/13](https://img.shields.io/badge/platform-Debian%2012%20%7C%2013-lightgrey.svg)

**A self-hosted, monthly-synced English Wikipedia for AI agents and programs on your network: keyword, semantic and
hybrid passage search with exact revision citations, over MCP and HTTP.**

Once a month, sfn-wiki-mirror downloads Wikimedia's snapshot of English Wikipedia, turns every article into clean
text and indexes about 42 million passages two ways: by keyword and by meaning. Agents and programs on your network
then search it, read whole articles, and cite the exact revision they read. Wikipedia is contacted only for that
monthly download, so queries never leave your network.

| At a glance | |
|---|---|
| Corpus | English Wikipedia, every article: about 7.3 million articles, 41.8 million passages |
| Search | `lexical` (BM25-style), `semantic` (bge-m3 embeddings) or `hybrid` (both, fused), one result shape |
| Interfaces | MCP (`wiki_search`, `wiki_read`), a JSON HTTP API and a web reader for people, one search path behind all |
| Speed | About 27 ms per keyword search, 0.4 to 0.7 s per semantic or hybrid search, 1 to 2 ms per article read |
| Freshness | Rebuilt monthly from the snapshot Wikimedia publishes on the 1st |
| Citations | Every result carries the revision id and a permanent `?oldid=` link to the text it was cut from |
| Footprint | One Debian container or VM: 62 GB with the keyword index, about 165 GB with the semantic index |
| Operations | systemd units, a checkpointed build, health with plain-sentence reasons, opt-in nightly self-update with rollback |

## Contents

- [Who it is for](#who-it-is-for)
- [How it works](#how-it-works): [architecture](#architecture), [building the index](#building-the-index),
  [the monthly cycle](#the-monthly-cycle), [answering a query](#answering-a-query)
- [Quick start](#quick-start)
- [Using it](#using-it)
- [Running it](#running-it)
- [Design principles](#design-principles)
- [How it compares](#how-it-compares)
- [Status and roadmap](#status-and-roadmap)
- [Security](#security)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [Licence and attribution](#licence-and-attribution)

## Who it is for

Language models answer better when they can look facts up and cite where they came from. The public Wikipedia API
is rate-limited, sends every query to a third party, and returns whole pages rather than the paragraph that answers
the question. sfn-wiki-mirror is built for:

- **Grounding local agents and models.** An agent searches, gets the few passages that answer the question, reads
  more of an article when it needs to, and cites the revision it read.
- **A shared knowledge service.** Many agents, apps and scripts on one network use one index, each with its own
  revocable key.
- **High-volume and batch work.** Question answering over a dataset, entity lookup, enrichment and evaluation runs
  make thousands of queries; here each costs milliseconds and no one else's rate limit.
- **Reproducible citations.** Each month's snapshot is fixed and every reply names its revision, so anyone can check
  the cited text later.
- **Private and restricted networks.** Questions never leave the network, and between monthly downloads the service
  needs no internet at all.
- **Retrieval research.** The same corpus searchable by keyword, by meaning, or fused, in one result shape, makes a
  fixed testbed for comparing methods.

**It is not** a full Wikipedia viewer: its [web reader](#using-it) shows the stored text, with no images and no links
between articles yet; it is English only, and the text is up to a month old. For browsing on a laptop or phone,
[Kiwix](https://www.kiwix.org/) is the better tool ([How it compares](#how-it-compares)).

## How it works

### Architecture

One dedicated container or VM holds everything. Two Unix users keep the halves apart: the **builder** can reach the
internet but listens on no port, and the **server** listens on the LAN but cannot reach the internet. Its one outbound
connection is to your embedding server, to embed a semantic question.

```mermaid
flowchart LR
    subgraph internet[Internet]
        WME["Wikimedia Enterprise<br/>monthly snapshot API"]
        GH["GitHub main<br/>(opt-in nightly update)"]
    end

    subgraph lan[Your network]
        NAS[("Bulk storage<br/>/mnt/wikipedia<br/>snapshot chunks")]
        EMB["Embedding server<br/>Ollama-compatible, GPU, bge-m3"]
        CLIENTS["Programs<br/>HTTP /v1/wiki/*"]
        AGENTS["AI agents<br/>MCP /mcp"]

        subgraph box["The mirror host: one LXC or VM, default-deny firewall"]
            BUILD["Builder<br/>user wikimirror-sync<br/>download, parse, index, embed"]
            STORE[("Article store<br/>SQLite + zstd<br/>one file per snapshot")]
            QD[("Qdrant, loopback only<br/>keyword collection<br/>semantic collection")]
            API["API + MCP server<br/>user wikimirror, port 8300"]
            MAINT["Maintenance job<br/>every 15 minutes"]
        end
    end

    WME -->|"HTTPS, once a month"| BUILD
    BUILD <--> NAS
    BUILD --> STORE
    BUILD --> QD
    BUILD -->|"passages to embed"| EMB
    STORE --> API
    QD --> API
    API -->|"one question"| EMB
    MAINT --> QD
    CLIENTS -->|"Bearer key"| API
    AGENTS -->|"Bearer key"| API
    GH -.->|"02:20, if enabled"| box
```

The pieces are deliberately ordinary: SQLite for articles, Qdrant for both indexes, FastAPI for the API, the official
MCP SDK for the agent interface, an Ollama-compatible server for embeddings, and systemd for everything that runs.
Component by component: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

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
instead of 42 million. Clients keep being served throughout.

```mermaid
sequenceDiagram
    autonumber
    participant WME as Wikimedia Enterprise
    participant Build as Monthly build<br/>(timer, the 2nd)
    participant Q as Qdrant
    participant Embed as Semantic catch-up
    participant API as API / MCP
    participant Health as Health

    WME->>Build: new snapshot (published on the 1st)
    Build->>Build: download, parse into a new article store
    Build->>Q: build a new keyword collection beside the live one
    Build->>Q: alias swap
    API->>Q: notices the new index within 30 s
    API->>API: serves the new month (keyword search)
    Note over API: semantic and hybrid answer 503<br/>until the catch-up finishes
    Build->>Embed: starts it on success (OnSuccess=)
    Embed->>Embed: diff old and new article stores<br/>(refuses if more than 40% changed)
    Embed->>Q: keep unchanged vectors, embed new text, delete what is gone
    Embed->>Q: verify every changed page and the exact point count
    Q-->>API: segments indexed (about 1 to 2 hours later)
    API->>API: semantic and hybrid back, on the new month
    Health-->>Health: degraded if the catch-up has not finished within 2 days
```

Around that cycle, three smaller loops keep the box honest:

| When | What | Why |
|---|---|---|
| Every 15 minutes | **Maintenance job**: resumes a paused Qdrant collection, restores the semantic index's settings to the code's, records Qdrant's memory, restarts and exact point counts | A paused collection or a silently drifting index shows up on health instead of going unnoticed |
| Nightly, 02:20 (opt-in) | **Self-update** from `main`: fast-forward only, reinstall, restart the API, and roll back if it is not healthy within 60 seconds | Fixes arrive without a person, and a bad commit undoes itself |
| Before every update | **Format guard**: if the new commit changes the on-disk format (`deploy/FORMAT`) and built data exists, the update is held for a person | Code is never run against an index it no longer matches |

### Answering a query

Both doors, REST and MCP, call the same search code, so a result is identical whichever a client uses.

```mermaid
sequenceDiagram
    participant C as Client or agent
    participant G as Guard
    participant S as Search
    participant E as Embedding server
    participant Q as Qdrant
    participant St as Article store

    C->>G: query + Bearer key (+ optional X-Request-ID)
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
never quietly answered with keyword results.

## Quick start

**You need:**

- **A dedicated x86_64 Debian 12 or 13 container or VM.** A Proxmox LXC is the tested path. The installer owns the
  box's default-deny nftables firewall, so do not use a shared host or a Docker host.
- **6 cores and 8 GB RAM** for keyword search, **32 GB** with the semantic index.
- **About 250 GB of local SSD or NVMe** for the article stores and indexes, which must never be on network storage.
  You also need **about 300 GB of bulk storage** at `/mnt/wikipedia` for the two retained snapshots; NFS from a NAS
  is fine.
- **A free [Wikimedia Enterprise](https://enterprise.wikimedia.com/) account.** Its free tier includes the monthly
  Snapshot API.
- **Optional, for semantic and hybrid search: an Ollama-compatible embedding server with a GPU**, on the network or
  the same box. Searching needs no GPU, but embedding the corpus does; on a CPU the first run takes weeks.

**Then**, in outline. Every step, with what to check, is in [docs/OPERATIONS.md](docs/OPERATIONS.md#install).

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

## Using it

**From an agent, over MCP.** Two read-only tools: `wiki_search` finds passages, `wiki_read` pages through an
article in windows a model can take. For Claude Code:

```bash
claude mcp add --transport http wikipedia http://<mirror-host>:8300/mcp \
  --header "Authorization: Bearer <key>"
```

Setup for Claude Desktop, other MCP clients and the Python SDK, with every tool's schema and errors, is in
[docs/MCP.md](docs/MCP.md).

**From a program, over HTTP.**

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

**From a browser.** Open `http://<mirror-host>:8300/reader/` to search and read, compare the three search modes in the
search lab, and see the mirror's status. Make a key for it with `wiki-mirror key add reader` and paste it at sign-in
(the primary key is refused). Article pages are built from the stored text; links, references and images are planned
([the roadmap](docs/ROADMAP.md#the-reader)). Setup: [docs/OPERATIONS.md](docs/OPERATIONS.md#the-reader).

## Running it

Everything runs as a systemd unit, and one command, run as root on the host, covers day-to-day operation:

| Command | Does |
|---|---|
| `wiki-mirror status` | Health and its reasons, the snapshot served, builds, the semantic index, timers, firewall counters |
| `wiki-mirror build-now` | Starts the monthly build now instead of waiting for the 2nd |
| `wiki-mirror embed-now` | The first semantic run, or a catch-up; `--dry-run` shows the plan, `--repair` fixes a collection whose point count has drifted |
| `wiki-mirror key add <name>` | Issues a client key (stored only as a hash; revocable) |
| `wiki-mirror search "<query>" [--mode hybrid]` | A real query through the real API |
| `wiki-mirror update` | Updates the code from `main`, with the format guard and rollback |
| `wiki-mirror logs api\|build\|embed\|maintain\|qdrant` | Follows a service's log |

**Monitoring is one field.** `GET /v1/wiki/health` returns `status`: anything but `ok` means a person should look. The
`reasons` list then says why in plain sentences, such as a failed build, a snapshot over 40 days old, a held update
or a semantic index left behind. Nothing pushes notifications, so point your monitor at that field
([alerts](docs/OPERATIONS.md#alerts)).

**The nightly self-update is opt-in** (`install.sh --auto-update`). Once enabled, the host runs whatever lands on
`main`, as root, every night, so enable it only if you trust that branch.

Builds, catch-ups, memory, disk, recovery from every known failure, and uninstalling:
[docs/OPERATIONS.md](docs/OPERATIONS.md). What limits each stage and what hardware helps:
[docs/PERFORMANCE.md](docs/PERFORMANCE.md).

## Design principles

Each principle is backed by a dated decision, with its measurements, in [docs/DECISIONS.md](docs/DECISIONS.md).

| Principle | In practice | Decision |
|---|---|---|
| **Offline at query time** | One bulk download a month replaces per-query traffic to a volunteer-run service; questions never leave the network. | [D1](docs/DECISIONS.md#d1) |
| **One source of truth per month** | Wikimedia Enterprise snapshots as rendered HTML, so templates (infoboxes, units, maths) are already expanded and the text is what a reader sees. | [D1](docs/DECISIONS.md#d1), [D2](docs/DECISIONS.md#d2) |
| **Cite exactly what was served** | Snippets are re-cut from the stored article; each passage carries a hash of its source text, and a hit that disagrees is dropped. | [D3](docs/DECISIONS.md#d3), [D14](docs/DECISIONS.md#d14) |
| **Fail closed, degrade loudly** | An empty result or an explicit error, never a confident guess; health says `degraded` and why. | [D10](docs/DECISIONS.md#d10), [D12](docs/DECISIONS.md#d12) |
| **Unattended, resumable, reversible** | Checkpointed stages, build-beside-and-swap, an in-place semantic catch-up, a nightly update with a format guard and rollback. | [D4](docs/DECISIONS.md#d4), [D11](docs/DECISIONS.md#d11), [D15](docs/DECISIONS.md#d15) |
| **Egress per Unix user** | Only the builder reaches the internet; the server's one connection is to the embedding server, so a flaw in the code that serves untrusted text cannot phone out. | [D2](docs/DECISIONS.md#d2), [D6](docs/DECISIONS.md#d6), [D10](docs/DECISIONS.md#d10) |
| **Measured, boring choices** | The passage length was chosen by evaluation, and binary quantization with rescoring keeps the semantic index to about 7.5 GB of pinned memory. | [D5](docs/DECISIONS.md#d5), [D8](docs/DECISIONS.md#d8) |

## How it compares

| | Live-API MCP servers | Kiwix ZIM + openzim-mcp | sfn-wiki-mirror |
|---|---|---|---|
| Search | Wikipedia's own search | The archive's full-text index, over whole articles | Ranked passages, best one per article; keyword, semantic or hybrid |
| Volume | Bounded by Wikipedia's rate limits | Your hardware | Your hardware, shared by every client on the network |
| Latency | A round trip to Wikipedia per call | Local | About 27 ms per keyword search, 1-2 ms per read |
| Privacy | Queries reach a third party | Local | Local |
| Freshness | Live, every language | A new file when Kiwix publishes one (English: every few months) | Rebuilt monthly; English only |
| Citations | Today's revision, which may change | The article as packed in that file | Revision id and `?oldid=` permalink on every result |
| Content | Article text | Rendered pages, with images in the large builds | Plain text for models; no images |
| Footprint | None | One file: 13 GB (intros) to 119 GB (with images) | 62 GB keyword only, about 165 GB with the semantic index |
| Setup | A minute | A file and a command | A dedicated container, a free Enterprise account, a 14-hour first build |

For occasional lookups, a live-API server such as [wikipedia-mcp](https://github.com/Rudra-ravi/wikipedia-mcp) is
simpler and covers every language. For Wikipedia on a laptop, a phone or one machine,
[Kiwix](https://www.kiwix.org/) with [openzim-mcp](https://github.com/cameronrye/openzim-mcp) is far less to run and
carries images; Wikipedia keeps a fuller
[list of offline readers](https://en.wikipedia.org/wiki/Wikipedia:Database_download#Offline_Wikipedia_readers).
sfn-wiki-mirror is for a different job: a search service that many agents and programs share, where finding the
right passage matters, and so does citing exactly what was read. ZIM sizes are from
[Kiwix's download index](https://download.kiwix.org/zim/wikipedia/), October 2026.

## Status and roadmap

| | |
|---|---|
| Keyword search | Production; the default mode |
| Semantic and hybrid search | Built and opt-in per request; kept current each month by the automatic catch-up |
| Monthly rebuild | Unattended since December 2026 |
| Web reader | Search, article pages from the stored text, and a search lab comparing all three modes |
| Next | Hybrid as the default once a golden-set fusion check passes; reader pages from the real article HTML (links, references, tables), then images |

The current snapshot, what is built, and what is next and why: [docs/ROADMAP.md](docs/ROADMAP.md). Release notes:
[CHANGELOG.md](CHANGELOG.md).

## Security

- **Separate users, separate powers.** The builder reaches the internet but listens on no port. The server listens
  but cannot reach the internet, except to embed a question on your embedding server with a key of its own.
- **Default-deny firewall** in both directions, with egress decided per Unix user. Qdrant listens on loopback only.
- **Per-client keys.** Every request, health included, needs a key; the only exceptions are the web reader's sign-in
  page, sign-out and stylesheet. Each client has its own revocable key, and a browser signs in with one of those,
  never the primary key ([D19](docs/DECISIONS.md#d19)). Keys are stored only as SHA-256 hashes and compared in
  constant time.
- **Pinned supply chain.** Python and Qdrant are verified by checksum, and Python dependencies are installed from
  wheels at exact versions.
- **Privacy.** Query text is never logged, and Wikipedia text is labelled untrusted in every reply.
- **No TLS.** Keep port 8300 on a trusted network, or put a TLS proxy in front.

Report a vulnerability privately: [SECURITY.md](SECURITY.md). The full posture:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/DESIGN.md §6](docs/DESIGN.md#6-security).

## Documentation

| Document | For | Contents |
|---|---|---|
| [docs/MCP.md](docs/MCP.md) | Agent builders | The two tools, their schemas, replies and errors, client setup |
| [docs/API.md](docs/API.md) | Client authors | Endpoints, search modes, replies, errors, health, keys, the web reader's routes, limits, citing |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Whoever runs the host | Install, commands, the web reader, builds, the embedding run and catch-up, updates, alerts, failure recovery, uninstall |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | Anyone choosing or tuning hardware | Per stage: the bottleneck, what was measured, what to tune first |
| [docs/SIZING.md](docs/SIZING.md) | Anyone planning hardware | Data and store sizes, memory, embedding arithmetic |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Engineers | Components, data layout, collections, search modes, security posture |
| [docs/DESIGN.md](docs/DESIGN.md) | Maintainers | The design and the measurements behind each choice |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Maintainers | The dated decision log |
| [docs/EVALUATION.md](docs/EVALUATION.md) | Whoever changes search | The golden set, the passage-length evaluation, how to rerun it |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Everyone | Where the build is now and what comes next |
| [CHANGELOG.md](CHANGELOG.md) | Everyone | What each release contains |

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
| `src/wiki_mirror/` | The service: Enterprise client, parser, article store, indexer, embedding and catch-up, search, API, MCP server, CLI |
| `tools/` | The golden-set generator and the passage-length evaluation |
| `deploy/` | Installer, updater, the `wiki-mirror` command, systemd units, firewall and config templates |
| `tests/` | Mirrors the tree above; faked dependencies in `tests/fixtures/` |
| `docs/` | The documentation above |

## Licence and attribution

The code is MIT-licensed ([LICENSE](LICENSE)). Wikipedia text is licensed CC BY-SA 4.0. Search and article replies
carry the snapshot date and a permanent revision link, and article replies carry the licence, so quoted text can be
attributed. This repository is code and documentation, with one exception: two test fixtures hold Wikipedia content
under CC BY-SA 4.0, attributed to Wikipedia contributors. `tests/fixtures/wme/records.ndjson` holds eight whole
English Wikipedia articles, and `tests/fixtures/vendored_golden.json` holds text derived from them. [NOTICE](NOTICE)
states this, and each article's page history is at the `url` in its record.

sfn-wiki-mirror is an independent project, not affiliated with or endorsed by the Wikimedia Foundation.
