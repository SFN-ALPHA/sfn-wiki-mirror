"""The mirror's command line: `python -m wiki_mirror <command>`.

The one entry point on the mirror's container. The monthly job runs `build` (download, parse, index)
as the `wikimirror-sync` user, which has internet but never serves; the systemd unit runs `serve` as
`wikimirror`, which serves but has no internet. `download`, `parse` and `index` run one stage by
hand, for resuming a stage that failed, `embed` (W2) brings the semantic collection up to the
snapshot the keyword index serves, run by `wiki-mirror-embed.service` (started automatically
after each successful build with `--catch-up-only`, or by hand with `wiki-mirror embed-now`;
`catchup.choose_mode` decides: a catch-up of the existing collection in place, which is what
every month after the first needs; a full embedding of every passage, for the first run or on
`--full`; or nothing; `--catch-up-only` does the first and otherwise exits 0 having started
nothing, so an automatic start can never begin a days-long full run), `pages` stores each
article's cleaned HTML for the web reader from the chunks on the NAS of the newest indexed
snapshot (`pagebuild.run_pages`, run by `wiki-mirror-pages.service`: the first pass by hand with
`wiki-mirror pages-now`, then after each monthly catch-up), `media` runs the reader's image
fetcher (`mediacache.run_media`, its own service and user), `maintain` heals Qdrant (resumes
paused collections, keeps the semantic collection's settings), deletes the keyword rollback copy
once it is due and records what it saw, run every 15 minutes by `wiki-mirror-maintain.timer`,
`status` shows where a build and the pages pass stand, and `key` manages the API keys of the
other agents (reached as `wiki-mirror key add|list|revoke`).

Non-obvious constraints:

* **Exit codes.** 0 success, 1 a stage failed (the log has the cause), 2 the configuration or
  the command line is wrong. systemd treats 2 as "do not retry": an unfixable start. `embed`
  without `embedding_url` is such a case, and so is every `embed` that refuses to run
  (`embed.EmbedRefused`: the catch-up's safety valve, a collection that does not match its state
  or the configuration, a missing store of the snapshot the vectors reflect, a verify that
  failed twice, or `--dry-run` where a full run would start): a restart would only refuse
  again, and a person must decide (the message names the way out, usually `embed --full`).
  `embed --full`, `embed --dry-run` and `embed --catch-up-only` exclude one another (argparse,
  exit 2). `embed --repair` (`catchup.run_repair`: bring a collection whose point count no longer
  matches its state back to what its snapshot's store says) excludes `--full` and
  `--catch-up-only`, and takes `--dry-run`, which then counts what is wrong and writes nothing; a
  repair that refuses (a catch-up pending, a store that is not the collection's) exits 2 like any
  embed refusal, and one that finds the build lock taken exits 1 with nothing touched.
  `embed --catch-up-only` is the exception to "`embed` without `embedding_url` is exit
  2": a box without an embedding server has no semantic index to catch up, which is a success
  that starts nothing (exit 0), and a refusal still exits 2. Any other embed
  failure exits 1 and systemd restarts it from its checkpoint. A `pages` failure exits 1 and is
  not restarted (its unit has no `Restart=`); having no indexed snapshot is such a failure.
  `media` exits with `run_media`'s own status (0 when off or stopped cleanly). `maintain` exits
  0 whenever it wrote its record,
  whatever problems the record holds (they are for health to show), and 1 only when the record
  could not be written or the run raised.
* **`maintain` never waits for the build lock and leaves the build state alone, with one
  exception.** It must run while a build or an embedding run does (that is when Qdrant most needs
  it), and a failed maintenance run says nothing about the index being served. It only probes
  the lock before it changes a collection's settings, and holds it while it deletes the keyword
  rollback copy (about half a minute once a month, D23). The exception: a build state still saying
  `downloading`, `parsing` or `indexing` while nobody holds the lock is a build that was killed
  (a signal skips the failure handler below), and `maintain` takes the lock for one read and one
  write to mark it `failed` (`maintain`, "A build that was killed is marked `failed`").
* **One build at a time, and a failure always shows.** `download`, `parse`, `index`, `build`,
  `embed` and `pages` hold `build.build_lock` while they run; a second one exits 1 with "a build
  is already running" and touches nothing. Any exception a stage raises ends with
  `phase="failed"` and a short, secret-free error in the build state (`_record_failure`), so
  `/v1/wiki/health` and `status` say so even when the failure came before the stage's own
  bookkeeping began. The failure is recorded while the lock is still held, so `maintain` cannot
  mark the same build interrupted first and replace the stage's reason with its own generic one.
  `embed` and `pages` are the exceptions: they never touch the build state, because a failing
  embedding run or pages pass says nothing about the index being served (`pages` records its own
  state in `state/pages.json`).
* **`media` never takes the build lock**: it runs for ever, and a build must not wait for it.
  It writes only under `data_dir/media`.
* **`serve` refuses to start without `WIKI_MIRROR_API_KEY`**, with a malformed clients file
  (exit 2), and without a reachable Qdrant (it exits 1 so systemd retries once Qdrant is up,
  rather than serving "not ready" forever). It does *not* need a snapshot: it serves whatever
  the alias `wikipedia_lexical` points at, with the article store of the snapshot that
  collection's index state says it reflects, and follows both afterwards
  (`serving.ServedSnapshot`), so neither the first build nor a monthly rebuild needs a restart.
* **`parse` on its own parses the newest completely downloaded snapshot** on the NAS
  (`build.latest_downloaded_snapshot`), not whatever Enterprise currently publishes: the stages
  share the snapshot description through the files they leave behind, and a parse never makes a
  network call.
* **`key add` and `key revoke` must run as root.** The clients file is root-owned and the API
  user only reads it. `key add` prints the new key once, on stdout, and stores only its hash.
* **No secrets are printed** except that one key. `status` prints the build state and counts;
  the API key is read from the environment by `load_mirror_config` and never echoed.

See docs/DESIGN.md sections 4, 6 and 12.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

import uvicorn
from qdrant_client import QdrantClient

from wiki_mirror.api import build_service
from wiki_mirror.build import (
    BuildError,
    BuildLockedError,
    BuildState,
    build_lock,
    describe_failure,
    latest_downloaded_snapshot,
    read_build_state,
    run_download,
    run_parse,
    write_build_state,
)
from wiki_mirror.catchup import CatchUpReport, RepairReport, choose_mode, run_catch_up, run_repair
from wiki_mirror.config import (
    DEFAULT_CONFIG_PATH,
    MirrorConfig,
    MirrorConfigError,
    load_mirror_config,
)
from wiki_mirror.embed import EmbeddingClient, EmbedRefused, open_source_store, run_embed
from wiki_mirror.enterprise import EnterpriseClient
from wiki_mirror.index import aliased_collection, applied_snapshot, indexed_snapshots, run_index
from wiki_mirror.keys import (
    ClientKeyError,
    ClientKeys,
    ClientNameError,
    add_client,
    list_clients,
    revoke_client,
)
from wiki_mirror.maintain import QDRANT_TIMEOUT_SECONDS, run_maintenance
from wiki_mirror.mediacache import run_media
from wiki_mirror.pagebuild import read_pages_state, run_pages
from wiki_mirror.records import SnapshotMeta
from wiki_mirror.serving import ServedSnapshot, open_store_for_snapshot
from wiki_mirror.store import ArticleStore, StoreError
from wiki_mirror.update_record import read_update_record

__all__ = ["main"]

logger = logging.getLogger("wiki_mirror.main")

#: Longest uvicorn waits for open requests at shutdown, seconds; under the unit's 30 s stop timeout.
_GRACEFUL_SHUTDOWN_SECONDS = 10

#: How long the index stage waits for one Qdrant call, seconds. The client's default (5 s) suits
#: the API, which should fail fast, but not a bulk load: on the mirror LXC (2026-10-17)
#: Qdrant's cgroup sat at its MemoryHigh mark, so upserts slowed to 2-3 s and one took 7.0 s,
#: which ended the first build at 6.2M passages although the write succeeded. The retry at
#: 120 s then met a 144 s stall while Qdrant's optimizer held the segment locks, so 600 s, with
#: `index._upsert` retrying on top. An upsert is idempotent (point ids are deterministic), so
#: waiting longer costs nothing; a server that is truly gone still fails within this bound and
#: the build resumes from its checkpoint.
_INDEX_QDRANT_TIMEOUT_SECONDS = 600

_COMMANDS = {
    "download": "fetch the current snapshot's chunks from Wikimedia Enterprise",
    "parse": "turn the downloaded chunks into the article store",
    "index": "load the article store's passages into Qdrant and swap the alias",
    "build": "download, parse and index: the monthly job",
    "embed": (
        "bring the semantic collection up to the served snapshot (W2): a catch-up in place, "
        "or a full embedding for the first run or on --full; resumable"
    ),
    "pages": (
        "store each article's cleaned HTML for the web reader, from the chunks on the NAS; "
        "resumable"
    ),
    "maintain": "heal Qdrant, delete the old keyword index when due, and record its state",
    "serve": "run the HTTP API",
    "media": "run the image fetcher for the web reader (its own service)",
    "status": "show where the build stands and what is being served",
}


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    euid: Callable[[], int] = os.geteuid,
) -> int:
    """Run one command.

    Args:
        argv: Arguments after the program name; `sys.argv[1:]` when None.
        environ: The process environment, for the API key; `os.environ` when None.
        out: Where results are printed; stdout when None.
        err: Where problems are printed; stderr when None.
        euid: The effective user id, for the root check of `key add` and `key revoke`; tests
            inject theirs.

    Returns:
        The process exit code: 0, 1 (a stage failed) or 2 (bad configuration or usage). An
        unknown command makes argparse exit 2 itself.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    parser = argparse.ArgumentParser(
        prog="python -m wiki_mirror", description="The Wikipedia mirror service."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"settings file (default {DEFAULT_CONFIG_PATH}); absent means all defaults",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, summary in _COMMANDS.items():
        command = commands.add_parser(name, help=summary)
        if name == "embed":
            modes = command.add_mutually_exclusive_group()
            modes.add_argument(
                "--full",
                action="store_true",
                help="embed every passage into a new collection, whatever the existing one holds",
            )
            modes.add_argument(
                "--dry-run",
                action="store_true",
                help="plan the catch-up and print its counts; write nothing, embed nothing",
            )
            modes.add_argument(
                "--catch-up-only",
                action="store_true",
                help=(
                    "what an automatic start runs: do a catch-up if one is due, and otherwise "
                    "start nothing and exit 0 (never a full run, never without a semantic index)"
                ),
            )
            # Outside the group, because it takes `--dry-run` (count, write nothing); the two
            # modes it excludes are refused below.
            command.add_argument(
                "--repair",
                action="store_true",
                help=(
                    "bring the semantic collection back to exactly the points its snapshot's "
                    "article store gives (extra, stale and missing ones), after its point count "
                    "no longer matched its state; with --dry-run, only count what is wrong"
                ),
            )
    key =commands.add_parser("key", help="manage the API keys of the other agents (as root)")
    key_commands = key.add_subparsers(dest="key_command", required=True)
    key_commands.add_parser("add", help="issue a key for a new agent").add_argument("name")
    key_commands.add_parser("list", help="the agents that have a key (names only)")
    key_commands.add_parser("revoke", help="withdraw an agent's key").add_argument("name")
    args = parser.parse_args(argv)
    if args.command == "embed" and args.repair and (args.full or args.catch_up_only):
        # Exit 2 like the group's own conflicts: a repair is neither a new collection nor the
        # automatic start's catch-up.
        parser.error("embed: --repair cannot be combined with --full or --catch-up-only")

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    try:
        config = load_mirror_config(args.config, os.environ if environ is None else environ)
    except MirrorConfigError as exc:
        err.write(f"wiki-mirror: {exc}\n")
        return 2

    if args.command == "status":
        return _status(config, out)
    if args.command == "serve":
        return _serve(config, err)
    if args.command == "maintain":
        # Before the build lock, like `status` and `serve`: see the module docstring.
        return _maintain(config, err)
    if args.command == "media":
        # Before the build lock too: it runs for ever, in a unit and as a user of its own.
        return run_media(config)
    if args.command == "key":
        return _key(config, args, out, err, euid)
    # `--catch-up-only` is the automatic start after a build: on a box without an embedding
    # server it is not a misconfiguration but a box without a semantic index, and `_embed` says so
    # and exits 0 (a build that succeeded must not leave a failed embed unit behind).
    if args.command == "embed" and config.embedding_url is None and not args.catch_up_only:
        err.write("wiki-mirror: embed needs embedding_url in mirror.yaml\n")
        return 2
    stages: dict[str, Callable[[MirrorConfig], object]] = {
        "download": _download,
        "parse": _parse,
        "index": _index,
        "build": _build,
        # The flags exist on the `embed` parser only, so they are read when that stage runs.
        "embed": lambda cfg: _embed(
            cfg,
            out,
            full=args.full,
            dry_run=args.dry_run,
            catch_up_only=args.catch_up_only,
            repair=args.repair,
        ),
        "pages": _pages,
    }
    before: BuildState | None = None
    try:
        with build_lock(config.data_dir):
            before = read_build_state(config.data_dir)
            try:
                stages[args.command](config)
            except BuildLockedError:
                raise  # not a stage's failure: handled below, nothing recorded
            except EmbedRefused as exc:
                # Before the generic handler: a refusal is an unfixable start (exit 2, which the
                # unit does not restart), and like any embed outcome it leaves the build state be.
                logger.error("%s refused: %s", args.command, exc)
                err.write(f"wiki-mirror: {args.command}: {exc}\n")
                return 2
            except Exception as exc:
                # Handled INSIDE the lock, on purpose: the maintenance job marks a build state
                # that is still in progress as interrupted once it can take the lock, so
                # recording the failure after the lock is released would let it write its
                # generic text first and this stage's own reason would be lost.
                return _stage_failed(config, args.command, exc, before, err)
    except BuildLockedError as exc:
        # Not a failure of the build: the one that holds the lock is still going, and recording
        # `failed` here would overwrite its progress on the health route.
        err.write(f"wiki-mirror: {args.command}: {exc}\n")
        return 1
    except Exception as exc:
        # The lock itself could not be opened (a file of another user). The stage never ran, so
        # there is no stage to have held the lock, and `before` is None.
        return _stage_failed(config, args.command, exc, before, err)
    return 0


def _stage_failed(
    config: MirrorConfig,
    command: str,
    exc: Exception,
    before: BuildState | None,
    err: TextIO,
) -> int:
    """Log a failed command, record it in the build state and say it on `err`.

    Not recorded for `embed` and `pages`: neither says anything about the index being served.

    The command line is the boundary: whatever a stage raises becomes an exit code and a logged
    traceback, so systemd records a failed unit instead of a Python crash. Must be called from
    inside the `except` block that caught `exc` (the traceback is taken from it), and, for a
    stage that ran, while the build lock is still held (see `_record_failure`).

    Args:
        config: Service settings.
        command: The command that failed.
        exc: What it raised.
        before: The build state when the run began (None if the lock could not be opened).
        err: Where the operator's message goes.

    Returns:
        The exit code, 1.
    """
    logger.exception("%s failed", command)
    if command not in ("embed", "pages"):
        # Not the embed or pages stage: they do not touch the build state, and a failing
        # embedding run or pages pass must not turn `/v1/wiki/health` to `degraded` while the
        # served index is fine. The pages stage records its own state (`state/pages.json`).
        _record_failure(config, command, exc, before)
    err.write(f"wiki-mirror: {command} failed: {type(exc).__name__}: {exc}\n")
    return 1


def _record_failure(
    config: MirrorConfig, command: str, exc: Exception, before: BuildState | None
) -> None:
    """Make the build state say `failed` after a stage raised, so health and `status` show it.

    The stages record most of their own failures, with more detail than the command line has
    (which chunk, how many). What they cannot record is anything raised before they get going:
    no credentials, no complete download, a store that will not open. If the state already
    changed during this run and says `failed`, a stage got there first and its text is kept;
    otherwise this writes the failure.

    Called while the build lock is still held. That matters: the maintenance job marks an
    in-progress state as interrupted whenever it can take the lock, and a run that recorded its
    failure after releasing it could find that generic text already there and keep it (the
    `failed != before` rule above), losing the stage's own reason.

    Never raises: a state file that cannot be written is logged, and the exit code still says 1.

    Args:
        config: Service settings (`data_dir`).
        command: The command that failed, named in the state's error.
        exc: What it raised; only `build.describe_failure` of it is recorded, never raw text.
        before: The state when the run began (None if the lock could not even be taken).
    """
    try:
        current = read_build_state(config.data_dir)
        if current.phase == "failed" and current != before:
            return
        error = f"{command}: {describe_failure(exc)} (see the build log)"
        write_build_state(
            config.data_dir, dataclasses.replace(current, phase="failed", error=error)
        )
    except Exception:
        # Deliberately broad: this runs while handling another failure, and must not mask it.
        logger.exception("could not record the failure in the build state")


def _download(config: MirrorConfig) -> SnapshotMeta:
    """Download the current snapshot's chunks; return its description."""
    client = EnterpriseClient(config.enterprise_env_file)
    try:
        return run_download(config, client)
    finally:
        client.close()


def _parse(config: MirrorConfig, snapshot: SnapshotMeta | None = None) -> Path:
    """Parse the downloaded chunks into the article store; return the store's path.

    Args:
        config: Service settings.
        snapshot: The snapshot to parse (`build` passes the one it just downloaded). None means
            the newest completely downloaded one on the NAS.

    Raises:
        BuildError: No snapshot is completely downloaded, or the parse itself failed.
    """
    if snapshot is None:
        snapshot = latest_downloaded_snapshot(config)
        if snapshot is None:
            msg = f"no complete snapshot download under {config.snapshot_dir}; run download first"
            raise BuildError(msg)
    return run_parse(config, snapshot)


def _index(config: MirrorConfig, store_file: Path | None = None) -> int:
    """Index an article store (the newest one if none is named); return the passage count."""
    path = store_file or _latest_store_path(config)
    if path is None:
        msg = f"no article store under {config.data_dir / 'articles'}; run parse first"
        raise FileNotFoundError(msg)
    store = ArticleStore.open(path, readonly=True)
    client = QdrantClient(url=config.qdrant_url, timeout=_INDEX_QDRANT_TIMEOUT_SECONDS)
    try:
        return run_index(config, store, client)
    finally:
        client.close()
        store.close()


def _pages(config: MirrorConfig) -> Path:
    """Fill the web reader's pages file for the newest indexed snapshot.

    Only the snapshot is taken from its article store, which is closed again before the hours the
    pass takes: the pass reads the chunk archives on the NAS, not the store (`pagebuild`). The
    build lock `main` holds keeps a build from replacing the store or the chunks meanwhile.

    Args:
        config: Service settings.

    Returns:
        The path of the finished pages file; one already complete is returned at once.

    Raises:
        BuildError: No snapshot has both a finished keyword index and a complete article store,
            or the pass failed (see `pagebuild.run_pages`).
    """
    snapshot = _newest_indexed_snapshot(config)
    if snapshot is None:
        msg = "no indexed snapshot to build pages for; run a build first"
        raise BuildError(msg)
    return run_pages(config, snapshot)


def _newest_indexed_snapshot(config: MirrorConfig) -> SnapshotMeta | None:
    """The newest snapshot with a finished keyword index and a complete article store, or None.

    The newest store alone would not do: after a build that parsed and then failed to index, its
    month is not the one served, and the pass would spend hours on pages nobody sees. The pass
    has no network, so which months are indexed comes from the index states on disk
    (`index.indexed_snapshots`), not from Qdrant's alias.
    """
    for tag in sorted(indexed_snapshots(config.data_dir), reverse=True):
        try:
            store = open_store_for_snapshot(config, tag)
        except StoreError as exc:
            logger.warning("pages: passing over snapshot %s: %s", tag, exc)
            continue
        try:
            return store.snapshot
        finally:
            store.close()
    return None


def _embed(
    config: MirrorConfig,
    out: TextIO,
    *,
    full: bool = False,
    dry_run: bool = False,
    catch_up_only: bool = False,
    repair: bool = False,
) -> int:
    """Bring the semantic collection up to the snapshot the live lexical collection serves.

    `catchup.choose_mode` decides what that takes: a full embedding run (`embed.run_embed`; the
    first run, the resume of an unfinished one, or `full`), a catch-up in place
    (`catchup.run_catch_up`), or nothing. A catch-up prints one line of counts on `out` when it
    ends, so a foreground `--dry-run` shows its result; no title or text is ever printed.

    A catch-up ends when its points are written and verified; it does not wait for Qdrant's
    optimizer to finish indexing and vacuuming the rewritten segments. Serving pairs the semantic
    index as soon as no significant unindexed segment is left (`serving._unindexed_points`), and
    Qdrant's own cap (28G outside a build, `wiki-mirror-qdrant.service`) absorbs the memory the
    optimizer holds meanwhile.

    `catch_up_only` is what the automatic start after a build runs (the embed unit's default
    `$EMBED_ARGS`). It starts a catch-up if one is due and otherwise nothing: with no
    `embedding_url`, or when `choose_mode` says `full` (no semantic index yet, or an unfinished
    full run, both of which are days of the embedding server's time that a person starts) or
    `nothing`, it logs why and returns 0. A refusal is still an `EmbedRefused`: an automatic run
    that hits the safety valve must fail loudly, not be skipped.

    The embedding key is read from the process environment here (`EMBEDDING_API_KEY`), not from
    the settings. A dry run builds no embedding client and so needs no key.

    `repair` is none of these: it sweeps the one snapshot the semantic collection reflects and
    does not look at the lexical collection at all (`_repair`).

    Args:
        config: Service settings.
        out: Where the summary line is printed.
        full: The operator asked for a full run (`embed --full`).
        dry_run: Plan the catch-up and print its counts; write nothing (`embed --dry-run`). With
            `repair`, count what the repair would write and write nothing.
        catch_up_only: Run a catch-up or nothing (`embed --catch-up-only`); excludes the two
            above (the command line enforces it).
        repair: Bring the collection back to exactly what its snapshot's article store says it
            holds (`embed --repair`); excludes `full` and `catch_up_only` (the command line
            enforces it) and takes `dry_run`.

    Returns:
        The number of passages in the collection afterwards; 0 when there was nothing to do.

    Raises:
        EmbedRefused: The run cannot go ahead and a person must decide (exit 2): a refusal of
            `choose_mode`, `run_catch_up` or `run_repair`, or `dry_run` where a full run would
            start (a dry run of a full run would be a run).
        EmbedError: `embedding_url` is unset (not with `catch_up_only`), there is no lexical
            collection to embed from, or the embedding run itself failed (see `embed.run_embed`).
    """
    if repair:
        return _repair(config, out, dry_run=dry_run)
    if catch_up_only and config.embedding_url is None:
        logger.info("embed: no embedding_url is set, so there is no semantic index to catch up")
        return 0
    client = QdrantClient(url=config.qdrant_url, timeout=_INDEX_QDRANT_TIMEOUT_SECONDS)
    try:
        store = open_source_store(config, client)
        try:
            mode = choose_mode(config, client, store, full=full)
            if mode == "nothing":
                logger.info("embed: the semantic index already reflects the served snapshot")
                out.write(f"embed: the semantic index reflects snapshot {store.snapshot.tag}\n")
                return 0
            if mode == "full" and catch_up_only:
                logger.info(
                    "embed: no catch-up to do: the semantic index is absent or its first run "
                    "is unfinished; `wiki-mirror embed-now` starts that run"
                )
                return 0
            if mode == "full":
                if dry_run:
                    msg = (
                        "--dry-run plans a catch-up, and a full embedding run is what would "
                        "start here (the first run, or the resume of an unfinished full run); "
                        "nothing was started"
                    )
                    raise EmbedRefused(msg)
                return asyncio.run(_embed_async(config, store, client))
            report = asyncio.run(_catch_up_async(config, store, client, dry_run=dry_run))
            out.write(_catch_up_summary(report) + "\n")
            return report.passages
        finally:
            store.close()
    finally:
        client.close()


async def _embed_async(config: MirrorConfig, store: ArticleStore, client: QdrantClient) -> int:
    """Run the full embed stage with an embedding client opened and closed on one event loop."""
    async with EmbeddingClient.from_config(config, os.environ) as embedder:
        return await run_embed(config, store, client, embedder)


async def _catch_up_async(
    config: MirrorConfig, store: ArticleStore, client: QdrantClient, *, dry_run: bool
) -> CatchUpReport:
    """Run the catch-up; a dry run gets no embedding client, so it needs no key."""
    if dry_run:
        return await run_catch_up(config, client, store, None, dry_run=True)
    async with EmbeddingClient.from_config(config, os.environ) as embedder:
        return await run_catch_up(config, client, store, embedder)


def _catch_up_summary(report: CatchUpReport) -> str:
    """One line for the operator: what a catch-up did, or on a dry run would list. Counts only."""
    if report.mode == "nothing":
        return f"embed: the semantic index reflects snapshot {report.target}"
    listed = " ".join(f"{kind}={count}" for kind, count in report.listed.items()) or "none"
    head =f"catch-up {report.applied} -> {report.target}"
    if report.dry_run:
        return (
            f"{head}, dry run, nothing written: pages listed {listed}; "
            f"{report.passages} points held now"
        )
    return (
        f"{head} done in {report.seconds:.0f} s: pages listed {listed}; embedded={report.embedded} "
        f"moved={report.moved} kept={report.kept} deleted={report.deleted}; "
        f"{report.passages} points held now"
    )


def _repair(config: MirrorConfig, out: TextIO, *, dry_run: bool) -> int:
    """Bring the semantic collection back to what its snapshot's store says (`embed --repair`).

    Runs `catchup.run_repair` and prints one line of counts on `out` when it ends, so a
    foreground `--dry-run` shows its result; no title or text is ever printed. It needs neither
    the lexical collection nor the served snapshot: the repair sweeps the store of the semantic
    state's own `applied_snapshot`, and the build lock `main` holds keeps it from running beside
    a build, a catch-up or another repair. A dry run builds no embedding client and needs no key.

    Args:
        config: Service settings.
        out: Where the summary line is printed.
        dry_run: Count what the repair would write and write nothing.

    Returns:
        The number of points in the collection afterwards (before it, on a dry run).

    Raises:
        EmbedRefused: The collection cannot be repaired and a person must decide (exit 2); see
            `catchup.run_repair`.
        EmbedError: The embedding run failed; run again to resume.
    """
    client = QdrantClient(url=config.qdrant_url, timeout=_INDEX_QDRANT_TIMEOUT_SECONDS)
    try:
        report = asyncio.run(_repair_async(config, client, dry_run=dry_run))
    finally:
        client.close()
    out.write(_repair_summary(report) + "\n")
    return report.passages


async def _repair_async(
    config: MirrorConfig, client: QdrantClient, *, dry_run: bool
) -> RepairReport:
    """Run the repair; a dry run gets no embedding client, so it needs no key."""
    if dry_run:
        return await run_repair(config, client, None, dry_run=True)
    async with EmbeddingClient.from_config(config, os.environ) as embedder:
        return await run_repair(config, client, embedder)


def _repair_summary(report: RepairReport) -> str:
    """One line for the operator: what a repair did, or on a dry run would do. Counts only."""
    counts = (
        f"embedded={report.embedded} moved={report.moved} kept={report.kept} "
        f"deleted={report.deleted}"
    )
    held = f"{report.passages} points held"
    if report.dry_run:
        return (
            f"repair, dry run, nothing written: {report.pages} pages swept, {report.fixed} "
            f"disagree with the store; would write {counts}; {held} now, "
            f"{report.expected} expected"
        )
    return (
        f"repair done in {report.seconds:.0f} s: {report.pages} pages swept, {report.fixed} "
        f"needed work; {counts}; {held} now ({report.expected} expected)"
    )


def _build(config: MirrorConfig) -> None:
    """The monthly job: download, parse, index, each stage resuming from its checkpoint."""
    snapshot = _download(config)
    _index(config, _parse(config, snapshot))


def _serve(config: MirrorConfig, err: TextIO) -> int:
    """Run the API on the configured address until stopped."""
    if config.api_key is None:
        err.write("wiki-mirror: serve needs WIKI_MIRROR_API_KEY in the environment\n")
        return 2
    try:
        keys = ClientKeys(config.clients_file, config.api_key.get_secret_value())
    except ClientKeyError as exc:
        # Like any invalid configuration: an unfixable start, so systemd does not retry.
        err.write(f"wiki-mirror: {exc}\n")
        return 2
    client = QdrantClient(url=config.qdrant_url)
    try:
        aliased_collection(client)
    except Exception as exc:
        # Qdrant is not answering: exit so systemd restarts us when it is, instead of serving
        # "not ready" until someone notices (the module docstring).
        err.write(
            f"wiki-mirror: cannot reach Qdrant at {config.qdrant_url}: {type(exc).__name__}\n"
        )
        client.close()
        return 1
    served = ServedSnapshot(config, client)
    try:
        # Open what the alias points at now, so the first request is answered from a warm
        # store. A store that cannot be opened is not fatal here: the service starts, answers
        # `not_ready` and `degraded` (the log says why), and picks the store up when it appears.
        served.refresh()
        app = build_service(config, served, client, keys=keys, state_reader=read_build_state)
        logger.info(
            "serving the mirror's API on %s:%d (alias: %s)",
            config.listen_host,
            config.listen_port,
            served.alias or "none yet",
        )
        # No access log: it records the query string of article reads, and questions can be
        # personal.
        # A restart must not wait on a client that holds a connection open: systemd gives the
        # unit 30 s (TimeoutStopSec) before it kills it, so uvicorn gets less than that.
        uvicorn.run(
            app,
            host=config.listen_host,
            port=config.listen_port,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
        )
    finally:
        served.close()
        client.close()
    return 0


def _maintain(config: MirrorConfig, err: TextIO) -> int:
    """Run one maintenance pass (`maintain.run_maintenance`); exit 1 only if it did not finish.

    Qdrant not answering is not a failure of the run: it is a problem in the record, which was
    written, and the exit code is 0. A record that cannot be written (the state directory is not
    writable) or an unexpected exception exits 1 so systemd shows the failed run.

    Args:
        config: Service settings (`qdrant_url`, `data_dir`, `min_free_disk_gb`).
        err: Where the failure is printed.

    Returns:
        0 when the record was written, 1 otherwise.
    """
    client = QdrantClient(url=config.qdrant_url, timeout=QDRANT_TIMEOUT_SECONDS)
    try:
        run_maintenance(config, client)
    except OSError as exc:
        logger.exception("maintain: the record could not be written")
        err.write(f"wiki-mirror: maintain: cannot write the record: {exc}\n")
        return 1
    except Exception as exc:
        # The command line is the boundary, as for the stages: a logged traceback and an exit
        # code, not a Python crash.
        logger.exception("maintain failed")
        err.write(f"wiki-mirror: maintain failed: {type(exc).__name__}: {exc}\n")
        return 1
    finally:
        client.close()
    return 0


def _status(config: MirrorConfig, out: TextIO) -> int:
    """Print the build and pages states, the last code update and what is served, if anything."""
    try:
        report: dict[str, Any] = {"build": dataclasses.asdict(read_build_state(config.data_dir))}
    except (OSError, ValueError) as exc:
        report = {"build": {"phase": "unknown", "error": f"unreadable: {type(exc).__name__}"}}
    # The web reader's pages pass (`state/pages.json`); it never raises for what is there.
    report["pages"] = dataclasses.asdict(read_pages_state(config.data_dir))
    # The last code update (update.sh), or None; `wiki-mirror status` prints it as a line.
    report["update"] = read_update_record(config.data_dir)
    client = QdrantClient(url=config.qdrant_url)
    try:
        collection = aliased_collection(client)
        if collection is not None:
            passages = client.count(collection_name=collection, exact=False).count
            report["serving"] = {
                "collection": collection,
                "passages": passages,
                **_store_report(config, collection),
            }
    except Exception as exc:
        # `status` is a diagnostic: Qdrant being down is itself the finding to show.
        report["serving"] = {"error": f"Qdrant not answering: {type(exc).__name__}"}
    finally:
        client.close()
    out.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


def _store_report(config: MirrorConfig, collection: str) -> dict[str, Any]:
    """What `status` says about the article store behind the aliased collection.

    Args:
        config: Service settings (`data_dir`, `snapshot_identifier`).
        collection: What the alias points at.

    Returns:
        `applied_snapshot` (the tag the collection's index state names, or None) plus either
        `articles` (the open store's count) or `problem` (no usable index state, or no complete
        store for that snapshot), so the operator sees which of the two to fix.
    """
    applied = applied_snapshot(config.data_dir, collection)
    if applied is None:
        return {
            "applied_snapshot": None,
            "problem": f"{collection} has no usable index state (missing, unreadable, unfinished)",
        }
    try:
        store = open_store_for_snapshot(config, applied)
    except StoreError as exc:
        return {"applied_snapshot": applied, "problem": str(exc)}
    try:
        return {"applied_snapshot": applied, "articles": store.count()}
    finally:
        store.close()


def _key(
    config: MirrorConfig,
    args: argparse.Namespace,
    out: TextIO,
    err: TextIO,
    euid: Callable[[], int],
) -> int:
    """Add, list or revoke an agent's key (the `key` command).

    `add` prints the new key as the last line of stdout and never again: only its hash is
    stored. The running service picks the change up within `keys.RECHECK_SECONDS`.
    """
    path = config.clients_file
    if args.key_command != "list" and euid() != 0:
        err.write(f"wiki-mirror: key {args.key_command} must run as root ({path} is root's)\n")
        return 2
    try:
        if args.key_command == "list":
            names = list_clients(path)
            if not names:
                err.write(
                    "wiki-mirror: no agent has a key; only the primary key is accepted\n"
                )
            out.writelines(f"{name}\n" for name in names)
        elif args.key_command == "add":
            key = add_client(path, args.name)
            out.write(
                f"Key for '{args.name}'. It will not be shown again; only its hash is kept:\n"
                f"{key}\n"
            )
            err.write("wiki-mirror: the service accepts it within a few seconds; no restart\n")
        else:
            revoke_client(path, args.name)
            err.write(
                f"wiki-mirror: revoked '{args.name}'; the service stops accepting it shortly\n"
            )
    except ClientNameError as exc:
        err.write(f"wiki-mirror: {exc}\n")
        return 2
    except ClientKeyError as exc:
        err.write(f"wiki-mirror: {exc}\n")
        return 1
    except OSError as exc:
        err.write(f"wiki-mirror: cannot use {path}: {type(exc).__name__}\n")
        return 1
    return 0


def _latest_store_path(config: MirrorConfig) -> Path | None:
    """The newest article store on disk (`<identifier>_<yyyymmdd>.db` sorts by date), or None."""
    stores = sorted((config.data_dir / "articles").glob(f"{config.snapshot_identifier}_*.db"))
    return stores[-1] if stores else None


if __name__ == "__main__":
    sys.exit(main())
