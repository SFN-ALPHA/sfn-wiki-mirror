# sfn-wiki-mirror

**Your own copy of English Wikipedia, searchable by keyword and by meaning, served to AI agents and programs on your
network.**

sfn-wiki-mirror runs on one container or VM. Once a month it downloads Wikimedia's snapshot of English Wikipedia,
turns every article into clean text, cuts the text into passages of about 720 characters and indexes them two ways:
by keyword and by meaning (embeddings). Agents reach it through MCP, programs through a plain HTTP API. Each answer is
a passage with its article, section and a permanent link to the exact revision it came from. Queries stay on your
network: Wikipedia is contacted once a month, for the bulk download, and never at query time.

It is for people who run local AI agents or applications on their own hardware (homelabs, small teams, restricted
networks) and want a shared, citable Wikipedia lookup that has no rate limit beyond their own machine. It is also a
codebase for contributors who want to work on retrieval, indexing or operations of a self-hosted search service.

## Contents

[What it is for](#what-it-is-for) | [Design goals](#design-goals) | [How it works](#how-it-works) |
[What you need](#what-you-need) | [Quick start](#quick-start) | [Using it](#using-it) |
[How it compares](#how-it-compares) | [Status](#status-2026-12-09) | [Security](#security) |
[Documentation](#documentation) | [Development](#development) | [Licence](#licence-and-attribution)

## What it is for

Language models answer better when they can look facts up and cite where they came from. The public Wikipedia API is
rate-limited, sends every query to a third party, and returns whole pages or titles, not the paragraph that answers
the question. This project is a local service that does that job:

- **Grounding agents and local models.** An agent searches, gets the few passages that answer the question, reads
  more of an article when it needs to, and cites the revision it read.
- **One knowledge service for many clients.** Several agents, apps and scripts on the same network share one index,
  each with its own revocable key.
- **High-volume and batch work.** Question answering over a dataset, entity lookup, data enrichment and evaluation
  runs make thousands of queries. They would hit the public API's limits; here they cost milliseconds each.
- **Reproducible citations.** Each month's snapshot is fixed and every reply carries its revision id, so the same
  question gives the same source, and anyone can check the cited text later.
- **Privacy and restricted networks.** Questions never leave your network, and between monthly downloads the service
  needs no internet access at all.
- **Retrieval experiments.** The same corpus can be searched by keyword, by meaning or with both fused, in one result
  shape, which makes it a fixed testbed for comparing retrieval methods.

It is not a Wikipedia viewer: no images, no rendered pages, English only, and the text is up to a month old. For
browsing on a laptop or phone, [Kiwix](https://www.kiwix.org/) is the better tool (see
[How it compares](#how-it-compares)).

## Design goals

Each goal is a decision with a date and a measurement behind it in [docs/DECISIONS.md](docs/DECISIONS.md).

| Goal | Why | Decision |
|---|---|---|
| **Offline at query time.** Never touch live Wikipedia to answer a question. | Agents in a loop would hammer a volunteer-run service, and every query would leave the network. One bulk download a month replaces that traffic. | [D1](docs/DECISIONS.md#d1) |
| **One source of truth per month.** Wikimedia Enterprise snapshots, as rendered HTML. | The HTML has templates already expanded (infoboxes, units, maths), so the plain text is what a reader sees. The free tier gives one full snapshot a month, which sets the cadence. | [D1](docs/DECISIONS.md#d1), [D2](docs/DECISIONS.md#d2), [DESIGN §2](docs/DESIGN.md#2-what-wikimedia-publishes-checked-2026-10-16) |
| **Citations that point at exactly the text served.** | A passage is stored without its text, and a snippet is cut from the stored article with the same chunker. Each passage carries a hash of the text it was cut from, and a hit that disagrees with the article is dropped. A citation is the revision link of what was actually read. | [D3](docs/DECISIONS.md#d3), [D14](docs/DECISIONS.md#d14) |
| **Fail closed, degrade loudly.** | A missing answer is an empty result or an explicit error, never a confident guess: a semantic search that cannot be served is `503 semantic_unavailable`, not keyword results under another name. Health says `degraded` and why, and a monitor polls one field. | [D10](docs/DECISIONS.md#d10), [D12](docs/DECISIONS.md#d12) |
| **Unattended monthly updates that can be rolled back.** | The monthly build is checkpointed and resumes after a crash, the new index is built beside the serving one and swapped in only when complete, and the code updates itself nightly with a format guard and a rollback if the new version does not come up healthy. | [D4](docs/DECISIONS.md#d4), [D11](docs/DECISIONS.md#d11), [D15](docs/DECISIONS.md#d15) |
| **A LAN-only security posture with egress per Unix user.** | Enterprise downloads redirect to addresses that rotate, so an address allowlist cannot work. Only the build user may reach the internet, and the API user may open one connection, to the embedding server. A flaw in the code that serves untrusted text cannot phone out. | [D2](docs/DECISIONS.md#d2), [D6](docs/DECISIONS.md#d6), [D10](docs/DECISIONS.md#d10) |
| **Boring, sufficient components.** | SQLite for the articles, Qdrant for the vectors, FastAPI for the API, an Ollama-compatible server for embeddings, systemd for operations. Binary quantization with rescoring keeps the semantic index small; the passage cut was chosen by a measured evaluation. | [D1](docs/DECISIONS.md#d1), [D5](docs/DECISIONS.md#d5), [D8](docs/DECISIONS.md#d8) |

Not goals: images, other languages, a viewer, push alerts. The reader portal and article annotations are planned
([docs/ROADMAP.md](docs/ROADMAP.md)).

## How it works

```
 Wikimedia Enterprise                        your embedding server
 (one snapshot a month, 151 GB)              (Ollama-compatible, GPU, bge-m3)
          |                                          ^    |
          | download                       passages  |    | vectors, and each
          v                                to embed  |    v semantic question
 +--------- the mirror host: one LXC or VM, default-deny firewall ----------------------
 |
 |   snapshot chunks (NAS) --> parse --> article store (SQLite, zstd)
 |                                            |                 |
 |                                    chunk + encode       chunk + embed
 |                                            v                 v
 |                                     keyword index      semantic index   (both in Qdrant)
 |                                            |                 |
 |                                            +--------+--------+
 |                                                     v
 |                     one search path: lexical | semantic | hybrid (RRF)
 |                     (snippets are cut from the article store)
 |                                   |                       |
 |                        REST /v1/wiki/*              MCP /mcp          (port 8300)
 +-----------------------------------|-----------------------|---------------------------
                                     v                       v
                                 programs                AI agents
```

**Monthly build.** On the 2nd of each month a systemd timer starts a checkpointed build, three stages in order.

1. *Download.* The snapshot's 435 chunks (about 151 GB compressed) are fetched from Wikimedia Enterprise's Snapshot API,
   which its free tier includes, to bulk storage (a NAS is fine).
2. *Parse.* Worker processes reduce each article's HTML to plain text with section headings, infobox facts and
   categories (reference lists and navigation boxes are dropped) and write it to a SQLite article store, one file per
   snapshot, zstd-compressed. A finished store is immutable.
3. *Index.* Each article is cut into passages, preferring paragraph breaks and then sentence ends, so a cited passage
   reads as whole sentences. Each passage gets a hashed BM25-style sparse vector in a new Qdrant collection, built
   beside the one being served; when it is complete, an alias swap puts it in service with no restart. A passage's
   payload holds ids and hashes, never text: the article store serves the text.

**Semantic index.** Passages are embedded with bge-m3 (1,024 dimensions) by an Ollama-compatible server on your
network. The first run embeds all 41.8 million passages and takes about two days. After every later monthly build, a
**catch-up** brings the same collection to the new snapshot in place: it compares the two article stores, reuses the
vector of every passage whose text did not change, and embeds only the new text, about 1.6 million passages a month.
Vectors, the HNSW graph and a binary-quantized copy live on disk and are cached by the kernel, so the semantic index
needs about 7.5 GB of pinned memory. It starts by itself after each successful build.

**Serving.** One FastAPI process serves the REST routes and the MCP endpoint through the same search code, so a
result is identical through either door. A search asks for `lexical` (the default: words and names), `semantic` (a
question in plain words, embedded by the API itself) or `hybrid` (the two rankings fused with reciprocal rank
fusion). It returns the best passage of each matching article with its section, a snippet re-cut from the stored
article, and a permanent revision link. `wiki_read` pages through a full article in windows a model can take. The
serving process follows the data: it notices a new index and its matching store within 30 seconds and swaps them in.

**Operations.** Everything is a systemd unit: Qdrant, the API, the monthly build, the embedding run, a 15-minute
maintenance job (resumes a paused collection, keeps the semantic collection's settings equal to the code's, writes
the record health reads) and an opt-in nightly self-update with a format guard and a rollback. `wiki-mirror status`
and `/v1/wiki/health` say what is wrong in plain sentences. Detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md);
the reasoning and measurements behind each choice: [docs/DESIGN.md](docs/DESIGN.md).

## What you need

* **A dedicated x86_64 Debian 12 or 13 container or VM.** A Proxmox LXC is the tested path. The installer owns the
  box's nftables firewall, which is default-drop, so do not use a shared host or a Docker host.
* **CPU and RAM.** Keyword search alone: 6 cores and 8 GB. With the semantic index: 32 GB, because Qdrant's cache is
  what makes semantic search fast. The reference box has 24 vCPU of a shared host and 32 GB.
* **Disk.** About 250 GB of local SSD or NVMe for the article stores and the indexes, plus about 300 GB of bulk storage
  for the two retained snapshots, mounted at `/mnt/wikipedia` (NFS from a NAS is fine). The stores and Qdrant must
  never be on network storage. On ZFS, give each its own dataset with `recordsize=16K` and `primarycache=all`.
* **A free Wikimedia Enterprise account** at <https://enterprise.wikimedia.com/>; its free tier includes the Snapshot
  API ([docs/OPERATIONS.md](docs/OPERATIONS.md#3-the-enterprise-account-and-sign-in)).
* **For semantic and hybrid search (optional): an Ollama-compatible embedding server with a GPU**, on the network or
  on the same box ([docs/OPERATIONS.md](docs/OPERATIONS.md#the-embedding-server)). Searching needs no GPU; embedding
  the corpus does. On a CPU the first run takes weeks.
* **Time.** About 30 minutes to install, about 14 hours for the first build (13.5 hours measured on six cores), and
  about two days for the first full embedding run.

Which component speeds up which stage, measured on the reference box, and what to change first when something is
slow: [docs/PERFORMANCE.md](docs/PERFORMANCE.md). Sizes and the embedding arithmetic: [docs/SIZING.md](docs/SIZING.md).

## Quick start

The full procedure, with every command and what to check, is [docs/OPERATIONS.md](docs/OPERATIONS.md#install). In
outline:

1. **Provision** the container or VM, and make `/mnt/wikipedia` a mount point for the snapshots (an NFS export or a
   bind-mounted local directory) ([step 2](docs/OPERATIONS.md#2-storage-at-mntwikipedia)).
2. **Create the Enterprise account** and write its sign-in to `/etc/wiki-mirror/enterprise.env`
   ([step 3](docs/OPERATIONS.md#3-the-enterprise-account-and-sign-in)).
3. **Write the site file**, `/etc/wiki-mirror/site.env`, with your LAN and, if you will use semantic search, your
   embedding server's address and port ([step 4](docs/OPERATIONS.md#4-the-site-file); template:
   [`deploy/site.env.example`](deploy/site.env.example)).
4. **Run the installer** as root. It clones this repository over anonymous HTTPS, builds Python 3.13, installs Qdrant
   and the units, and applies the firewall ([step 5](docs/OPERATIONS.md#5-run-the-installer)):

   ```bash
   # /root/install.sh --dry-run
   # /root/install.sh
   ```

5. **Issue a key** for each client, then start the first build and follow it
   ([step 6](docs/OPERATIONS.md#6-give-clients-their-keys), [the first build](docs/OPERATIONS.md#the-first-build)):

   ```bash
   # wiki-mirror key add my-application
   # wiki-mirror build-now
   # wiki-mirror logs build
   ```

6. **Optional: the semantic index.** Set `embedding_url` in `/etc/wiki-mirror/mirror.yaml`, run `wiki-mirror embed-now`
   for the first full run, then turn on the two modes ([the semantic
   index](docs/OPERATIONS.md#the-semantic-index-w2-the-first-embedding-run), [turning on semantic and hybrid
   search](docs/OPERATIONS.md#turning-on-semantic-and-hybrid-search)).

The operator command, run as root on the box:

| Command | Does |
|---|---|
| `wiki-mirror status` | Health, the snapshot served, builds, the semantic index, timers and the firewall's counters |
| `wiki-mirror build-now` | Starts a monthly build now instead of waiting for the 2nd |
| `wiki-mirror embed-now` | The first full embedding run, and the catch-up of the semantic index (it also starts by itself after each monthly build); `--dry-run` prints what it would change; `--repair [--dry-run]` fixes a collection whose point count differs from its state ([D18](docs/DECISIONS.md#d18)) |
| `wiki-mirror key add <name>` | Issues a client key |
| `wiki-mirror search "<query>" --mode hybrid` | A real query through the real API |
| `wiki-mirror update` | Pulls the latest `main`, with a format guard and a rollback if the new version starts unhealthy |
| `wiki-mirror logs api\|build\|embed\|maintain\|qdrant` | Follows a service's log |

The nightly self-update is opt-in (`install.sh --auto-update`), because it runs whatever lands on `main` as root.
Until the semantic catch-up has run after a build and Qdrant has indexed the result, `semantic` and `hybrid` answer
`503 semantic_unavailable` and keyword search carries on.

## Using it

**An agent, over MCP.** The two tools, `wiki_search` and `wiki_read`, are read-only. Setup for Claude Desktop, other MCP
clients and the Python SDK, with every tool's schema, replies and errors, is in [docs/MCP.md](docs/MCP.md).

```bash
claude mcp add --transport http wikipedia http://<mirror-host>:8300/mcp \
  --header "Authorization: Bearer <key>"
```

**A program, over HTTP.** Parameters, replies, errors, health and capacity are in [docs/API.md](docs/API.md).

```bash
curl -s -X POST http://<mirror-host>:8300/v1/wiki/search \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query": "how do plants turn light into sugar", "mode": "hybrid", "limit": 3}'
```

Every reply carries the snapshot date, and every result a revision permalink
(`https://en.wikipedia.org/wiki/<Title>?oldid=<revision_id>`) to cite. Wikipedia text is untrusted and labelled so in
every reply.

## How it compares

| | Live-API MCP servers | Kiwix ZIM + openzim-mcp | sfn-wiki-mirror |
|---|---|---|---|
| Search | Wikipedia's own search | The archive's full-text index, over whole articles | Ranked passages, best one per article; keyword, semantic or hybrid |
| Volume | Bounded by Wikipedia's rate limits | Your hardware | Your hardware, shared by every client on the network |
| Latency | A round trip to Wikipedia per call | Local | About 27 ms per keyword search, 1-2 ms per read |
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
passage matters and so does citing exactly what was read. ZIM sizes are from
[Kiwix's download index](https://download.kiwix.org/zim/wikipedia/) in October 2026.

## Status (2026-12-09)

| | |
|---|---|
| Snapshot served | 2026-12-01 (`enwiki_namespace_0`: English Wikipedia articles), built unattended on 2026-12-02. About 7.3 million articles and 41.8 million passages |
| Keyword search | Live, and the default mode |
| Semantic and hybrid search | Built, opt-in per request (`mode`). The semantic index is kept current by a monthly catch-up that embeds only changed text: October to November ran by hand on 2026-11-29, November to December on 2026-12-03/04 (1.6 million embeddings). Since D15 the catch-up starts by itself after each successful build (the build unit's `OnSuccess=`); that start is first exercised by the build of 2027-01-02. A build lowers Qdrant's memory cap for its run and restores it (D17). Qdrant has been on 1.12.6 since 2026-12-09, and `wiki-mirror embed-now --repair` (D18) ran there in about 2 hours, bringing the semantic count to the expected 41,848,746 with health back to `ok`. Hybrid becomes the default after a fusion-weight check against the golden set |
| Monthly rebuild | Automatic on the 2nd of each month, beside the live index. The first unattended run (2026-11-02) failed and was fixed; the 2026-12-02 run passed |
| Latency | Keyword search about 27 ms cached; semantic about 0.4-0.5 s and hybrid about 0.6-0.7 s through the API for a new question; article reads 1-2 ms ([docs/PERFORMANCE.md](docs/PERFORMANCE.md#search-serving)) |
| Next | A web reader on the LAN with a search lab that runs one question through all three modes side by side; then article annotations (links, references, infoboxes, tables) |

What is built, what is next and why: [docs/ROADMAP.md](docs/ROADMAP.md). Every figure with its measurement:
[docs/SIZING.md](docs/SIZING.md) and [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

## Security

The builder and the server run as separate users. The builder can reach the internet but listens on no port; the
server listens but cannot reach the internet. Its one outbound connection is the embedding of a semantic question, to
your embedding server alone, with a key of its own. Every client authenticates with its own revocable key, and issued
keys are stored only as hashes. The firewall is default-deny in both directions, Python and Qdrant are pinned by
hash, Qdrant listens on loopback only, and Wikipedia text is labelled as untrusted in every reply so agents do not
take it as instructions. Query text is never logged. There is no TLS: keep the port on a trusted network or put a
proxy in front. Reporting a vulnerability: [SECURITY.md](SECURITY.md).

## Documentation

Read in this order. The first five are for people who use or run the mirror; the rest are for people who change it.

| File | For | Contents |
|---|---|---|
| [README.md](README.md) | Everyone | This page |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Engineers | Components, data layout, the collections, search modes, security posture |
| [docs/MCP.md](docs/MCP.md) | Agent and MCP client users | Transport, auth, the two tools with schemas, examples and errors, client setup |
| [docs/API.md](docs/API.md) | Client authors | HTTP endpoints, search modes, request ids, replies, errors, health, keys, limits, citation |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Whoever runs the host | Install, `wiki-mirror`, builds, the embedding run and monthly catch-up, nightly update, memory and disk, failure modes |
| [docs/DESIGN.md](docs/DESIGN.md) | Maintainers | The design, with the measurements behind each choice |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Planning | What is built and what is next |
| [docs/EVALUATION.md](docs/EVALUATION.md) | Whoever changes search | The golden set, the passage-length evaluation and its results, embedding rates, how to rerun |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Maintainers | The dated decision log (D1 onward) |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | Anyone tuning or choosing hardware | Per stage: the bottleneck, which of CPU, GPU, RAM and disk matters, what was measured, the knobs, and what to tune first |
| [docs/SIZING.md](docs/SIZING.md) | Anyone planning hardware | Data and store sizes, memory, and the embedding compute arithmetic |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contributors | The constraints that bind a change, setup, tests, linters |
| [SECURITY.md](SECURITY.md) | Anyone who finds a vulnerability | How to report one privately, and what is in scope |
| [CHANGELOG.md](CHANGELOG.md) | Everyone | What each release contains |
| [CLAUDE.md](CLAUDE.md) | Coding agents | Conventions, constraints and the verification commands |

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
[CONTRIBUTING.md](CONTRIBUTING.md) before changing anything (coding agents: [CLAUDE.md](CLAUDE.md)). Two points matter
most:

* The passage chunker and keyword encoder (`src/wiki_mirror/text/`) must stay byte-identical, or the 41.8M-passage
  index no longer matches the code.
* **`main` is deployed to every box that has the nightly update enabled.** Do not push untested work to it.

| Path | Holds |
|---|---|
| `src/wiki_mirror/` | The service: Enterprise client, parser, article store, indexer, semantic catch-up, search, API, MCP server, CLI |
| `tools/` | The golden-set generator and the passage-length evaluation |
| `deploy/` | Installer, updater, `wiki-mirror`, systemd units, nftables, Qdrant and service config templates |
| `tests/` | Mirrors the above; faked dependencies in `tests/fixtures/` |
| `docs/` | The documentation above |

## Licence and attribution

The code is MIT-licensed (see [LICENSE](LICENSE)). Wikipedia text is licensed CC BY-SA 4.0. Search and article
replies carry the snapshot date and a permanent revision link, and article replies carry the licence, so that quoted
text can be attributed. This repository is code and documentation, with one exception: two test fixtures hold
Wikipedia content under CC BY-SA 4.0, attributed to Wikipedia contributors. `tests/fixtures/wme/records.ndjson` is
eight whole English Wikipedia articles, and `tests/fixtures/vendored_golden.json` holds text derived from them.
[NOTICE](NOTICE) states this; each article's page history is at the `url` in its record. Clone from
`https://github.com/SFN-ALPHA/sfn-wiki-mirror`.
