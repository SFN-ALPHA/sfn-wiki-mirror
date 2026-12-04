# sfn-wiki-mirror

**Your own copy of English Wikipedia, searchable by keyword and by meaning, served to AI agents and programs on your
network.**

sfn-wiki-mirror runs on one container or VM. Once a month it downloads Wikimedia's snapshot of English Wikipedia,
turns every article into clean text, cuts the text into passages of about 720 characters and indexes them two ways:
by keyword and by meaning (embeddings). Agents reach it through MCP, programs through a plain HTTP API. Each answer
is a passage with its article, section and a permanent link to the exact revision it came from.

Queries stay on your network. Wikipedia is contacted once a month, for the bulk download, and never at query time.

## What it is for

Language models are better at answering questions when they can look facts up and cite where they came from. The
public Wikipedia API is rate-limited, sends every query to a third party, and returns whole pages or titles, not the
paragraph that answers the question. This project gives you a local service that does that job:

- **Grounding agents and local models.** An agent searches, gets the few passages that answer the question, reads
  more of an article when it needs to, and cites the revision it read.
- **One knowledge service for many clients.** Several agents, apps and scripts on the same network share one index,
  each with its own revocable key, with no rate limit beyond your hardware.
- **High-volume and batch work.** Question answering over a dataset, entity lookup, data enrichment and evaluation
  runs make thousands of queries. They would hit the public API's rate limits; here they cost a few milliseconds
  each.
- **Reproducible citations.** Each month's snapshot is fixed and every reply carries its revision id, so the same
  question gives the same source, and anyone can check the cited text later.
- **Privacy and restricted networks.** Questions never leave your network, and between monthly downloads the
  service needs no internet access at all.
- **Retrieval experiments.** The same corpus can be searched by keyword, by meaning or with both fused, with one
  result shape, which makes it a fixed testbed for comparing retrieval methods.

It is not a Wikipedia viewer: there are no images and no rendered pages, only English is supported, and the text is
up to a month old. For browsing on a laptop or phone, [Kiwix](https://www.kiwix.org/) is the better tool (see
[How it compares](#how-it-compares)).

## Status (2026-11-29)

| | |
|---|---|
| Snapshot served | 2026-11-01 (`enwiki_namespace_0`: English Wikipedia articles) |
| Articles and passages | 7,256,393 articles, 41.7 million passages |
| Keyword search | Live, and the default mode |
| Semantic and hybrid search | Built, opt-in per request (`mode`). The semantic index is kept current by a monthly catch-up that re-embeds only changed text; the first one (October to November) ran on 2026-11-29. Hybrid becomes the default after a fusion-weight check against the golden set |
| Monthly rebuild | Automatic on the 2nd of each month, beside the live index. The first unattended run (2026-11-02) failed and was fixed; the 2026-12-02 run is the first test of the fix |
| Latency | About 27 ms per keyword search and 45 ms per semantic search with the index cached; article reads 1-2 ms |
| Next | A web reader on the LAN with a search lab that runs one question through all three modes side by side; then article annotations (links, references, infoboxes, tables) |

What is built, what is next and why: [docs/ROADMAP.md](docs/ROADMAP.md). Every figure with its measurement:
[docs/SIZING.md](docs/SIZING.md).

## How it works

```mermaid
flowchart LR
    WME[Wikimedia Enterprise<br/>snapshot] -->|one download a month| PARSE
    subgraph host [Your mirror host]
        PARSE[parse to clean text<br/>cut into passages] --> STORE[(article store<br/>SQLite)]
        PARSE --> KW[keyword vectors]
        PARSE --> EMB[embeddings]
        KW --> QD[(Qdrant)]
        EMB --> QD
        QD -->|ranked passages| API[MCP server + HTTP API<br/>:8300]
        STORE --> API
    end
    GPU[your embedding server<br/>Ollama-compatible] --> EMB
    API -->|MCP| AGENTS[AI agents]
    API -->|HTTP| APPS[programs]
```

1. **Download.** On the 2nd of each month the build fetches the English Wikipedia snapshot (about 151 GB compressed)
   from Wikimedia Enterprise's Snapshot API, which its free tier includes.
2. **Parse.** Each article's HTML is reduced to plain text, section by section, and kept in a SQLite article store.
3. **Cut.** Each section is cut into passages, preferring paragraph breaks and then sentence ends, so a cited
   passage reads as whole sentences.
4. **Index.** Each passage gets a keyword vector (BM25-style) in a new Qdrant collection built beside the one being
   served, which takes over when it is complete. The semantic index (bge-m3 embeddings, computed on your own
   embedding server) is then brought up to the new month in place: only passages whose text changed are embedded
   again, about 1.7 million a month instead of 41 million.
5. **Serve.** A search returns the best passage from each matching article, with its section, snippet and
   citation. `lexical` (the default) matches words, `semantic` matches meaning, and `hybrid` fuses the two rankings.
   `wiki_read` then pages through a full article in windows a model can take.

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), and the measurements behind each choice in
[docs/DESIGN.md](docs/DESIGN.md).

## Connect an agent

```bash
claude mcp add --transport http wikipedia http://<mirror-host>:8300/mcp \
  --header "Authorization: Bearer <key>"
```

Then ask the agent to look something up. The two tools are `wiki_search` and `wiki_read`, both read-only. Setup for
Claude Desktop, other MCP clients and the Python SDK, with every tool's schema, replies and errors, is in
[docs/MCP.md](docs/MCP.md). The same data over HTTP:

```bash
curl -s -X POST http://<mirror-host>:8300/v1/wiki/search \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query": "how do plants turn light into sugar", "mode": "hybrid", "limit": 3}'
```

Parameters, replies, errors, health and capacity: [docs/API.md](docs/API.md). Keys are issued on the host with
`wiki-mirror key add <name>`.

## How it compares

| | Live-API MCP servers | Kiwix ZIM + openzim-mcp | sfn-wiki-mirror |
|---|---|---|---|
| Search | Wikipedia's own search | The archive's full-text index, over whole articles | Ranked passages, best one per article; keyword, semantic or hybrid |
| Volume | Bounded by Wikipedia's rate limits | Your hardware | Your hardware, shared by every client on the network |
| Latency | A round trip to Wikipedia per call | Local | About 27 ms per search, 1-2 ms per read |
| Privacy | Queries reach a third party | Local | Local |
| Freshness | Live, every language | A new file when Kiwix publishes one (English: every few months) | Rebuilt monthly; English only |
| Citations | Today's revision, which may change | The article as packed in that file | Revision id and `?oldid=` permalink on every reply |
| Content | Article text | Rendered pages, with images in the large builds | Plain text for models; no images |
| Footprint | None | One file: 13 GB (intros) to 119 GB (with images) | 62 GB with the keyword index, about 165 GB with the semantic index |
| Setup | A minute | A file and a command | A dedicated container, a free Enterprise account, a 14-hour first build |

For occasional lookups, a live-API server such as [wikipedia-mcp](https://github.com/Rudra-ravi/wikipedia-mcp) is
simpler and covers every language. For Wikipedia on a laptop, a phone or one machine,
[Kiwix](https://www.kiwix.org/) with [openzim-mcp](https://github.com/cameronrye/openzim-mcp) is far less to run and
carries images; Wikipedia keeps a fuller
[list of offline readers](https://en.wikipedia.org/wiki/Wikipedia:Database_download#Offline_Wikipedia_readers).
This project is for a different job: a search service that several agents and programs share, where finding the right
passage matters and so does citing exactly what was read.

ZIM sizes are from [Kiwix's download index](https://download.kiwix.org/zim/wikipedia/) in October 2026.

## Running it

### What you need

* **A dedicated x86_64 Debian 12 or 13 container or VM.** A Proxmox LXC is the tested path. The installer owns the
  box's nftables firewall, which is default-drop, so do not use a shared host or a Docker host.
* **CPU and RAM:** at least 6 cores and 32 GB of RAM (8 GB is enough for keyword search alone). The reference box has
  24 cores and 32 GB; the settings sized for 6 cores (the parse workers) are unchanged.
* **Disk:** about 250 GB of fast local disk (SSD or NVMe) for the article stores and the indexes, plus about 300 GB
  of bulk storage for the two retained snapshots, mounted at `/mnt/wikipedia` (NFS from a NAS is fine). On ZFS, put
  the article stores on their own dataset with `recordsize=16K`
  ([docs/OPERATIONS.md](docs/OPERATIONS.md#memory-and-disk-guidance)).
* **A free Wikimedia Enterprise account** at <https://enterprise.wikimedia.com/>; its free tier includes the Snapshot
  API ([docs/OPERATIONS.md](docs/OPERATIONS.md#3-the-enterprise-account-and-sign-in)).
* **For semantic and hybrid search (optional):** an Ollama-compatible embedding server with a GPU, on the network or
  on the same box ([docs/OPERATIONS.md](docs/OPERATIONS.md#the-embedding-server)).
* **Time:** about 30 minutes to install, about 14 hours for the first build, and about two days for the first full
  embedding run.

### Install and operate

`deploy/install.sh` sets up the users, Python, Qdrant, the systemd units, the firewall and the `wiki-mirror` operator
command; your network goes in `/etc/wiki-mirror/site.env` ([`deploy/site.env.example`](deploy/site.env.example)).
The installer clones this repository over anonymous HTTPS. From then on:

| Command (as root) | Does |
|---|---|
| `wiki-mirror status` | Health, the snapshot served, builds, the semantic index, timers and the firewall's counters |
| `wiki-mirror build-now` | Starts a monthly build now instead of waiting for the 2nd |
| `wiki-mirror embed-now` | The first full embedding run, and the catch-up of the semantic index (a few hours; it also starts by itself after each monthly build); `--dry-run` prints what it would change |
| `wiki-mirror key add <name>` | Issues a client key |
| `wiki-mirror update` | Pulls the latest `main`, with a format guard and a rollback if the new version starts unhealthy |
| `wiki-mirror logs api\|build\|embed\|maintain\|qdrant` | Follows a service's log |

The nightly self-update is opt-in (`install.sh --auto-update`), because it runs whatever lands on `main` as root.
The catch-up of the semantic index starts by itself after each successful monthly build; until it has run and
Qdrant has indexed the result, `semantic` and `hybrid` answer `503 semantic_unavailable` and keyword search carries on. Install, the first embedding run, the
monthly catch-up, memory and disk guidance, failure recovery and uninstalling:
[docs/OPERATIONS.md](docs/OPERATIONS.md).

### Security

The builder and the server run as separate users. The builder can reach the internet but listens on no port; the
server listens but cannot reach the internet. Its one outbound connection is the embedding of a semantic question,
to your embedding server alone, with a key of its own. Every client authenticates with its own revocable key, and
issued keys are stored only as hashes. The firewall is default-deny in both directions, Python and Qdrant are pinned by hash, and Wikipedia text is
labelled as untrusted in every reply so agents do not take it as instructions. Reporting a vulnerability:
[SECURITY.md](SECURITY.md).

## Development

Python 3.13.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check .
.venv/bin/mypy src tools
.venv/bin/pytest -q
```

The tests need no network, no GPU, no Qdrant and no Enterprise account; all of those are faked. Read
[CONTRIBUTING.md](CONTRIBUTING.md) before changing anything (coding agents: [CLAUDE.md](CLAUDE.md)). Two points
matter most:

* The passage chunker and keyword encoder (`src/wiki_mirror/text/`) must stay byte-identical, or the
  41.7M-passage index no longer matches the code.
* **`main` is deployed to every box that has the nightly update enabled.** Do not push untested work to it.

| Path | Holds |
|---|---|
| `src/wiki_mirror/` | The service: Enterprise client, parser, article store, indexer, semantic catch-up, search, API, MCP server, CLI |
| `tools/` | The golden-set generator and the passage-length evaluation |
| `deploy/` | Installer, updater, `wiki-mirror`, systemd units, nftables, Qdrant and service config templates |
| `tests/` | Mirrors the above; faked dependencies in `tests/fixtures/` |
| `docs/` | Everything below |

## Documentation

| File | For | Contents |
|---|---|---|
| [docs/MCP.md](docs/MCP.md) | Agent and MCP client users | Transport, auth, the two tools with schemas, examples and errors, client setup (Claude Code, Claude Desktop, Python) |
| [docs/API.md](docs/API.md) | Client authors | HTTP endpoints, search modes, request ids, replies, errors, health, keys, limits, performance, citation |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Whoever runs the host | Install, `wiki-mirror`, builds, the embedding run and monthly catch-up, nightly update, memory and disk, failure modes |
| [docs/SIZING.md](docs/SIZING.md) | Anyone planning hardware | Data and store sizes, memory, and the embedding compute arithmetic (measured and estimated) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Engineers | Components, data layout, the collections, security posture |
| [docs/DESIGN.md](docs/DESIGN.md) | Maintainers | The design, with the measurements behind each choice |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Maintainers | The dated decision log (D1 onward) |
| [docs/EVALUATION.md](docs/EVALUATION.md) | Whoever changes search | The golden set, the passage-length evaluation and its results, embedding rates, how to rerun |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Planning | What is built and what is next: the reader and search lab, article annotations, the rest of the semantic work |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contributors | The constraints that bind a change, setup, tests, linters |
| [SECURITY.md](SECURITY.md) | Anyone who finds a vulnerability | How to report one privately, and what is in scope |
| [CHANGELOG.md](CHANGELOG.md) | Everyone | What each release contains |
| [CLAUDE.md](CLAUDE.md) | Coding agents | Conventions, constraints and the verification commands |

## Licence and attribution

The code is MIT-licensed (see [LICENSE](LICENSE)). Wikipedia text is licensed CC BY-SA 4.0. Search and article
replies carry the snapshot date and a permanent revision link, and article replies carry the licence, so that quoted
text can be attributed. This repository is code and documentation, with one exception: two test fixtures hold
Wikipedia content under CC BY-SA 4.0, attributed to Wikipedia contributors. `tests/fixtures/wme/records.ndjson` is
eight whole English Wikipedia articles, and `tests/fixtures/vendored_golden.json` holds text derived from them.
[NOTICE](NOTICE) states this; each article's page history is at the `url` in its record. Clone from
`https://github.com/SFN-ALPHA/sfn-wiki-mirror`.
