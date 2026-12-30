"""The `pages` stage: clean every article of a snapshot's chunks into its pages file.

`run_pages` reads the chunk archives a download left on the NAS, cleans each record's HTML with
`pagehtml.clean_page` in worker processes and writes the result with `pagestore.PageStoreWriter`.
It runs after a build, for the snapshot of the newest complete article store, and it is shaped
like the parse stage: a spool file per chunk, one SQLite writer, a checkpoint per chunk
(`build._run_jobs`). Its own state file, `data_dir/state/pages.json`, says how far it is.

See docs/ROADMAP.md "Phase 2: real pages".

Non-obvious constraints:

* **It can be killed anywhere and run again.** A chunk is marked done only after its rows are
  committed, so one that was interrupted is cleaned again and converges (highest revision wins).
  Spool files are thrown away at the start of a run.
* **A chunk archive is never deleted here**, not even a corrupt one, unlike the parse stage: this
  stage runs long after the download, and a deleted chunk of a snapshot that is being served
  would not come back.
* **It never writes `state/build.json` or opens the article store.** A failed pages pass must
  not turn the service's health to failed; the reader falls back to the text view.
* **The caller holds the build lock** (`build.build_lock`); this module does not take it.
* **Which records are kept** follows `parse.parse_record`'s checks without running it, so the
  pages file also holds the few pages whose text comes out empty, which the article store drops;
  nothing looks those up.
* **Wikipedia titles and text are never logged**; counts and chunk ids only.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import struct
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime
from functools import partial
from itertools import batched
from pathlib import Path
from typing import Any, Final

from wiki_mirror.build import (
    BuildError,
    _run_jobs,
    chunk_path,
    describe_failure,
    ensure_free_space,
    snapshot_dir,
)
from wiki_mirror.config import MirrorConfig
from wiki_mirror.pagehtml import CLEANER_VERSION, CleanPage, clean_page
from wiki_mirror.pagestore import (
    PageRow,
    PagesInfo,
    PageStoreError,
    PageStoreWriter,
    building_path,
    compress_html,
    discard_building,
    pages_info,
    pages_path,
)
from wiki_mirror.parse import _as_int, iter_chunk_records
from wiki_mirror.records import SnapshotMeta

__all__ = ["PHASES", "PagesState", "read_pages_state", "run_pages"]

logger = logging.getLogger("wiki_mirror.pagebuild")

#: What the state file's `phase` may say; `idle` is "no pass has run".
PHASES: Final = frozenset({"idle", "running", "complete", "failed"})

#: Rows per `add_many` transaction, as the parse stage's ingest (about 4 MB of pages).
_INGEST_BATCH: Final = 500

#: A progress line at most every this many chunks (a full snapshot is 435).
_PROGRESS_EVERY: Final = 10

#: Disk one article is allowed for when a pass checks for room. The first whole pass (2026-12-30)
#: wrote 7.0 KB a page, 51.0 GB for 7,272,064 pages; 8 KiB, the estimate from one chunk, is kept
#: as the margin.
_BYTES_PER_PAGE: Final = 8 * 1024

#: One spool record's header: page id, revision id, then the lengths in bytes of the compressed
#: HTML and of the contents JSON, which follow it.
_FRAME: Final = struct.Struct("<qqII")


@dataclass(frozen=True, slots=True)
class PagesState:
    """Where the current (or last) pages pass is. Serialised to `state/pages.json`."""

    #: `YYYY-MM-DD` of the snapshot; empty before any pass.
    snapshot_date: str = ""
    #: One of `PHASES`.
    phase: str = "idle"
    chunks_total: int = 0
    chunks_done: int = 0
    #: Pages in the file.
    pages: int = 0
    cleaner_version: int = 0
    #: Why the pass failed; empty otherwise. Short, never a title or text.
    error: str = ""
    #: When this file was last written, ISO-8601 UTC.
    updated_at: str = ""

    def __post_init__(self) -> None:
        """Refuse a phase name this service does not know."""
        if self.phase not in PHASES:
            msg = f"unknown pages phase {self.phase!r}"
            raise ValueError(msg)


def run_pages(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    *,
    clean: Callable[[str], CleanPage] | None = None,
    utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Path:
    """Build the snapshot's pages file from its chunks, resuming an unfinished one.

    Args:
        config: The service settings (`snapshot_dir`, `data_dir`, `parse_workers`,
            `min_free_disk_gb`).
        snapshot: The snapshot the newest complete article store records.
        clean: Stands in for `pagehtml.clean_page` in tests. It runs in this process, so it is
            accepted only with `parse_workers == 1`.
        utc_now: The state file's clock; tests inject theirs.

    Returns:
        The path of the finished pages file. One that already covers the snapshot with this
        cleaner version is returned untouched.

    Raises:
        ValueError: `clean` was given with more than one worker. Nothing was touched.
        BuildError: A chunk archive is missing from the NAS, a chunk failed (chunks finished
            before it are kept, and no archive is deleted), or the disk has no room for a new
            file.
        PageStoreError: The file could not be finalized.
        sqlite3.OperationalError: The unfinished file is locked or cannot be written; it is left
            where it is.
    """
    if clean is not None and config.parse_workers != 1:
        msg = "an injected cleaner runs in this process only: parse_workers must be 1"
        raise ValueError(msg)
    final = pages_path(config.data_dir, snapshot)
    total = len(snapshot.chunk_ids)
    tracker = _Tracker(config.data_dir, snapshot, utc_now)
    finished = _finished_pages(final, snapshot)
    if finished is not None:
        # Also corrects a state left "running" by a kill just after the rename.
        tracker.update(phase="complete", chunks_done=total, pages=finished.pages)
        logger.info(
            "pages: %s is already built (%d pages)",
            final.name,
            finished.pages,
            extra={"component": "pagebuild", "event": "pages_current"},
        )
        return final
    writer: PageStoreWriter | None = None
    try:
        building = building_path(final)
        writer = _resume(building, snapshot)
        done = frozenset[str]() if writer is None else writer.chunks_done()
        directory = snapshot_dir(config, snapshot)
        pending = [chunk_id for chunk_id in snapshot.chunk_ids if chunk_id not in done]
        missing = [
            chunk_id for chunk_id in pending if not chunk_path(directory, chunk_id).is_file()
        ]
        if missing:
            msg = (
                f"{len(missing)} chunk archives are missing from the NAS (first: {missing[0]});"
                " run download"
            )
            raise BuildError(msg)
        if writer is None:
            # Judged where the file goes: `articles/` can be its own disk (it is on the
            # reference box), and `data_dir`'s would then be the wrong one to measure.
            ensure_free_space(
                final.parent,
                config.min_free_disk_gb,
                "a new pages file",
                room_gb=math.ceil(snapshot.record_count * _BYTES_PER_PAGE / 1024**3),
            )
            writer = PageStoreWriter.create(building, snapshot, cleaner_version=CLEANER_VERSION)
        tracker.update(chunks_done=len(done), pages=writer.count())
        _fill(config, snapshot, writer, pending, tracker, clean)
        pages = writer.count()
        writer.finalize(final)
        tracker.update(phase="complete", pages=pages)
    except BaseException as exc:
        try:
            tracker.update(phase="failed", error=describe_failure(exc))
        except OSError:
            # The failure itself must reach the caller, not this second one (a full disk would
            # cause both). The state keeps saying "running"; this line and the raise say why.
            logger.warning(
                "pages: could not record the failure in the state file",
                extra={"component": "pagebuild", "event": "state_failed"},
            )
        raise
    finally:
        if writer is not None:
            writer.close()
    logger.info(
        "pages: built %s (%d pages)",
        final.name,
        pages,
        extra={"component": "pagebuild", "event": "pages_done"},
    )
    return final


def read_pages_state(data_dir: Path) -> PagesState:
    """Read the pages pass's state; never raises for what is or is not there.

    Args:
        data_dir: The service's local data directory.

    Returns:
        The state; an idle, empty one when no pass has run. A file that cannot be read or parsed
        also gives an idle state, with the problem in `error`. A lone surrogate in a text becomes
        `?`: JSON can spell one, and no page can encode it.
    """
    try:
        raw = json.loads(_state_file(data_dir).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not an object")  # handled below, with the other bad-file cases
        known = {field.name for field in fields(PagesState)}
        values: dict[str, Any] = {
            key: value.encode("utf-8", "replace").decode("utf-8")
            if isinstance(value, str)
            else value
            for key, value in raw.items()
            if key in known
        }
        return PagesState(**values)
    except FileNotFoundError:
        return PagesState()
    except (OSError, ValueError, TypeError, RecursionError):
        return PagesState(error="the pages state file is unreadable")


def _state_file(data_dir: Path) -> Path:
    """The state file's path."""
    return data_dir / "state" / "pages.json"


class _Tracker:
    """This run's state file, rewritten atomically on every change."""

    def __init__(
        self, data_dir: Path, snapshot: SnapshotMeta, utc_now: Callable[[], datetime]
    ) -> None:
        """Start as a running pass over `snapshot`; nothing is written until `update`."""
        self._path = _state_file(data_dir)
        self._utc_now = utc_now
        self._state = PagesState(
            snapshot_date=snapshot.date,
            phase="running",
            chunks_total=len(snapshot.chunk_ids),
            cleaner_version=CLEANER_VERSION,
        )

    def update(self, **changes: Any) -> None:
        """Replace fields, stamp the time and write the file (temp file, then rename)."""
        self._state = replace(
            self._state, **changes, updated_at=self._utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(asdict(self._state), indent=2), encoding="utf-8")
        temp.replace(self._path)


def _finished_pages(final: Path, snapshot: SnapshotMeta) -> PagesInfo | None:
    """The finished file's description if it needs no work, else None (build it again).

    A file at the final name holds every chunk its snapshot record lists (`finalize` refuses
    otherwise), so the recorded list is what it covers. One that is unusable, or from another
    snapshot or cleaner version, is left in place and replaced when the new one is whole.
    """
    try:
        info = pages_info(final)
    except PageStoreError:
        logger.warning(
            "pages: %s is unusable; building it again",
            final.name,
            extra={"component": "pagebuild", "event": "pages_unusable"},
        )
        return None
    if info is None:
        return None
    recorded = info.snapshot
    current = (
        (recorded.identifier, recorded.date) == (snapshot.identifier, snapshot.date)
        and info.cleaner_version == CLEANER_VERSION
        and set(snapshot.chunk_ids) <= set(recorded.chunk_ids)
    )
    return info if current else None


def _resume(building: Path, snapshot: SnapshotMeta) -> PageStoreWriter | None:
    """The unfinished file to go on with, or None; anything else at that name is deleted.

    Resumed only when it is for this snapshot (date and chunk list) and this cleaner version, so
    one file never holds the output of two. What is deleted was never served. A file that merely
    cannot be opened just now (`sqlite3.OperationalError`) is not deleted: the error propagates.
    """
    if not building.exists():
        return None
    try:
        writer = PageStoreWriter.open(building)
    except PageStoreError:
        pass  # damaged or not a pages file: discarded below, and said so
    else:
        recorded = writer.snapshot
        if (
            (recorded.identifier, recorded.date, recorded.chunk_ids)
            == (snapshot.identifier, snapshot.date, snapshot.chunk_ids)
            and writer.cleaner_version == CLEANER_VERSION
        ):
            return writer
        writer.close()
    logger.info(
        "pages: discarding %s, not an unfinished file of this snapshot and cleaner",
        building.name,
        extra={"component": "pagebuild", "event": "pages_discarded"},
    )
    discard_building(building)
    return None


def _fill(
    config: MirrorConfig,
    snapshot: SnapshotMeta,
    writer: PageStoreWriter,
    pending: list[str],
    tracker: _Tracker,
    clean: Callable[[str], CleanPage] | None,
) -> None:
    """Clean the pending chunks in workers and ingest each spool here, the single writer.

    Raises:
        BuildError: A chunk failed. The chunks that finished are in the file and marked done.
    """
    directory = snapshot_dir(config, snapshot)
    spool = config.data_dir / "tmp" / f"pages_{snapshot.tag}"
    shutil.rmtree(spool, ignore_errors=True)  # leftovers of a killed run
    spool.mkdir(parents=True)

    def ingest(chunk_id: str) -> None:
        """Load a chunk's spool into the file, delete it, then checkpoint the chunk."""
        spool_file = spool / f"{chunk_id}.pages"
        for batch in batched(_read_spool(spool_file), _INGEST_BATCH):
            writer.add_many(batch)
        spool_file.unlink()
        writer.mark_chunk_done(chunk_id)
        done, pages = len(writer.chunks_done()), writer.count()
        tracker.update(chunks_done=done, pages=pages)
        if done % _PROGRESS_EVERY == 0:
            logger.info(
                "pages: %d of %d chunks, %d pages",
                done,
                len(snapshot.chunk_ids),
                pages,
                extra={"component": "pagebuild", "event": "pages_progress"},
            )

    jobs = [
        (chunk_id, chunk_path(directory, chunk_id), spool / f"{chunk_id}.pages")
        for chunk_id in pending
    ]
    worker = partial(_spool_pages, clean=clean)
    failures = _run_jobs(jobs, config.parse_workers, ingest, worker=worker)
    shutil.rmtree(spool, ignore_errors=True)
    if failures:
        chunk_id, problem = failures[0]
        msg = (
            f"{len(failures)} of {len(pending)} chunks failed;"
            f" first: {chunk_id}: {describe_failure(problem)}"
        )
        raise BuildError(msg) from problem


def _spool_pages(
    source: str, spool_file: str, *, clean: Callable[[str], CleanPage] | None = None
) -> int:
    """Clean one chunk archive into a spool file of compressed pages (runs in a worker process).

    One record is held at a time. The file is written as `.partial` and renamed when whole, so
    the parent only ever reads a complete spool. Paths are strings because they cross a process
    boundary.

    Args:
        source: The chunk archive.
        spool_file: Where the spool goes.
        clean: The cleaner; None is `pagehtml.clean_page`.

    Returns:
        The number of pages written.

    Raises:
        BuildError: The cleaner raised on every record it was given. That is a broken cleaner,
            not odd pages, and marking the chunk done would let an empty file replace a good one.
        EOFError, OSError, tarfile.ReadError, zlib.error: As `parse.iter_chunk_records`.
    """
    cleaner = clean_page if clean is None else clean
    written = failed = 0
    failure = ""
    temp = spool_file + ".partial"
    with Path(temp).open("wb") as out:
        for record in iter_chunk_records(Path(source)):
            found = _page_source(record)
            if found is None:
                continue
            page_id, revision_id, html = found
            try:
                page = cleaner(html)
                blob = compress_html(page.html)
                contents = json.dumps(
                    [[s.level, s.text, s.anchor] for s in page.contents], ensure_ascii=False
                ).encode("utf-8")
                header = _FRAME.pack(page_id, revision_id, len(blob), len(contents))
            except Exception as exc:
                # Deliberately broad, as in the parse stage: the cleaner is meant to accept
                # anything, and one page it does not must not cost the chunk's 17,000. The count
                # is logged below; the class name only, since a message could quote the page.
                failed += 1
                failure = type(exc).__name__
                continue
            out.write(header)
            out.write(blob)
            out.write(contents)
            written += 1
    if failed:
        logger.warning(
            "pages: skipped %d records the cleaner raised on (last: %s)",
            failed,
            failure,
            extra={
                "component": "pagebuild",
                "event": "records_failed",
                "chunk": Path(source).name,
            },
        )
        if not written:
            msg = f"the cleaner failed on every record of the chunk ({failure})"
            raise BuildError(msg)
    Path(temp).replace(spool_file)
    return written


def _page_source(record: Mapping[str, object]) -> tuple[int, int, str] | None:
    """The page id, revision id and HTML of a record the mirror keeps, else None.

    The checks of `parse.parse_record`, which is not called because it also renders the article
    to text. A test holds the two to the same answer.
    """
    namespace = record.get("namespace")
    if isinstance(namespace, Mapping) and _as_int(namespace.get("identifier")) not in (None, 0):
        return None
    page_id = _as_int(record.get("identifier"))
    title = record.get("name")
    version = record.get("version")
    revision_id = _as_int(version.get("identifier")) if isinstance(version, Mapping) else None
    body = record.get("article_body")
    html = body.get("html") if isinstance(body, Mapping) else None
    if (
        page_id is None
        or revision_id is None
        or not isinstance(title, str)
        or not title.strip()
        or not isinstance(html, str)
        or not html.strip()
    ):
        return None
    return page_id, revision_id, html


def _read_spool(spool_file: Path) -> Iterator[PageRow]:
    """The rows of a spool file, one at a time.

    Raises:
        BuildError: The file ends inside a record.
        struct.error: The file ends inside a header.
    """
    with spool_file.open("rb") as raw:
        while header := raw.read(_FRAME.size):
            page_id, revision_id, html_bytes, contents_bytes = _FRAME.unpack(header)
            html = raw.read(html_bytes)
            contents = raw.read(contents_bytes)
            if len(html) != html_bytes or len(contents) != contents_bytes:
                msg = "a spool file is cut short"
                raise BuildError(msg)
            yield PageRow(page_id, revision_id, html, contents.decode("utf-8"))
