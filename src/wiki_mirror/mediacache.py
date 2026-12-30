"""The reader's image cache: the fetcher that fills it, and what the API process reads and tells it.

Two processes use this module. The fetcher (`run_media`, its own service and Unix user) is the
only code that requests images from Wikimedia: it saves the ones the reader was asked for, keeps
the cache under its size cap, re-checks old copies and publishes statistics. The API process uses
`MediaNotifier` to tell it what was viewed, over a local Unix datagram socket, and `read_cached`
and `read_media_stats` to read the result (`cached_file` only says where a copy would be). Every
address goes through `wiki_mirror.mediaurl`. Importing this module starts nothing.

See docs/ROADMAP.md "Phase 3: images".

Non-obvious constraints:

* **This is a security boundary.** The fetcher has egress to Wikimedia's media servers and handles
  data from the network; the API has neither (CLAUDE.md, constraint 6). The only request ever
  made is a `GET` of `mediaurl.upstream_url(ref)` for a ref that `mediaurl.from_local` accepted:
  no redirect is followed, no proxy is read from the environment, no cookie is kept.
* **Every datagram is untrusted input**, even though it comes from the API.
* **What the API reads back was written by the more exposed user**, so `read_cached` and
  `read_media_stats` follow no link that user could plant and never block.
* **The cache is the only trace of what was read**: the files, and `index.db`, which also holds
  each image's name and when it was last viewed (0600, so only the fetcher's user reads it). No
  log line and no statistic holds an image's name, path, key or URL, or the contact address;
  `httpx` and `httpcore` are held to WARNING because they log URLs and headers.
* **Each request is bounded by wall-clock time** (`SIGALRM`, `_deadline_alarm`). The read timeout
  bounds only one silence, so headers that drip in would hold the one connection for ever.
* **Everything else follows the process umask** (the unit's 0027): the API user, in the group,
  reads the cached files and `stats.json` and can write neither.
* **All state is in one thread.** A datagram that arrives during a request waits in the socket's
  queue; when that is full the notifier counts it as dropped, and the next view asks again.
* **A file is renamed into place before its row is written.** A crash in between leaves a file
  without a row, which the next start adopts; the other order could keep old bytes under a new
  `ETag` for good.
* **The queue is in memory only.** A restart forgets what was pending; the next view asks again.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import select
import signal
import socket
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from importlib import metadata
from pathlib import Path
from types import FrameType
from typing import Any, Final, Literal, NamedTuple

import httpx

from wiki_mirror.config import MirrorConfig
from wiki_mirror.mediaurl import (
    MEDIA_PREFIX,
    MediaRef,
    cache_key,
    content_type,
    from_local,
    local_url,
    upstream_url,
)

__all__ = [
    "CHECK_AFTER_SECONDS",
    "DEFAULT_PAUSE_SECONDS",
    "EVICT_TO_PERCENT",
    "FETCH_DEADLINE_SECONDS",
    "MAX_ATTEMPTS",
    "MAX_BACKOFF_SECONDS",
    "MAX_BODY_BYTES",
    "MAX_BYTES_PER_SECOND",
    "MAX_DATAGRAM_BYTES",
    "MAX_PAUSE_SECONDS",
    "MAX_PENDING",
    "MAX_THROTTLES",
    "MIN_PAUSE_SECONDS",
    "MIN_REQUEST_INTERVAL_SECONDS",
    "PUBLISH_INTERVAL_SECONDS",
    "MediaCache",
    "MediaJob",
    "MediaNotifier",
    "cached_file",
    "read_cached",
    "read_media_stats",
    "run_media",
]

logger = logging.getLogger("wiki_mirror.mediacache")

#: Longest datagram, bytes. A thumbnail's line holds its file name twice; at MediaWiki's 240-byte
#: title cap, fully percent-encoded, that is just under this.
MAX_DATAGRAM_BYTES: Final = 1500

#: Datagrams read before the loop turns back to its jobs, so a flood cannot starve fetching. Twice
#: the 512 the kernel queues for a socket under systemd (`net.unix.max_dgram_qlen`).
_DATAGRAMS_PER_TURN: Final = 1000

#: Most jobs waiting at once. An article uses about six images (docs/ROADMAP.md, Phase 3), so this
#: is some 800 articles, and 83 minutes of fetching at the pace below.
MAX_PENDING: Final = 5000

#: At least this long between the starts of two requests, seconds. Wikimedia's robot policy (read
#: 2026-12-29) asks for at most 2 connections, 25 Mbps and one cache miss a second on its media
#: servers; this is one connection and at most one request of any kind a second.
MIN_REQUEST_INTERVAL_SECONDS: Final = 1.0

#: The same policy's 25 Mbps, in bytes a second. A large body delays the next request for as long
#: as it would have taken at this rate.
MAX_BYTES_PER_SECOND: Final = 25_000_000 / 8

#: Timeouts of one request, seconds: a connection to a public CDN takes well under a second, and
#: a read that has been silent for 30 s is not coming.
_CONNECT_TIMEOUT_SECONDS: Final = 10.0
_READ_TIMEOUT_SECONDS: Final = 30.0

#: Longest one request may take as a whole, headers and body, seconds. The read timeout bounds
#: only each silence, so a server dripping bytes would hold the one connection for ever. 20 MiB
#: at 25 Mbps is 7 s.
FETCH_DEADLINE_SECONDS: Final = 120.0

#: Largest body stored. Thumbnails average 20-57 KB (docs/ROADMAP.md, Phase 3); 20 MiB leaves
#: room for a large original and stops an endless reply.
MAX_BODY_BYTES: Final = 20 * 1024 * 1024

#: A copy viewed this long after its last check is checked again (docs/ROADMAP.md, Phase 3).
CHECK_AFTER_SECONDS: Final = 30 * 86_400

#: Bounds of the pause after 429 or 503, and the pause when `Retry-After` is absent or unreadable,
#: seconds. A minute at least, so a `Retry-After: 0` cannot make a tight loop; an hour at most, so
#: a mistaken header cannot switch the fetcher off for days.
MIN_PAUSE_SECONDS: Final = 60.0
MAX_PAUSE_SECONDS: Final = 3600.0
DEFAULT_PAUSE_SECONDS: Final = 300.0

#: Refusals one job may draw before it is dropped. Each costs a pause of a minute or more, so ten
#: is at least ten minutes: a server that answers 503 to one image alone cannot keep it for ever.
MAX_THROTTLES: Final = 10

#: Back-off after an error, seconds: a minute, doubling, at most an hour; and the attempts before
#: the image is left alone for a day. Five reach 8 minutes, so the hour is only a ceiling.
_FIRST_BACKOFF_SECONDS: Final = 60.0
MAX_BACKOFF_SECONDS: Final = 3600.0
MAX_ATTEMPTS: Final = 5

#: How long an image that failed for good is left alone, seconds: a week when the server's answer
#: will not change soon (gone, wrong type, redirect, too large), a day when it might.
_REFUSED_FOR_SECONDS: Final = 7 * 86_400
_GAVE_UP_FOR_SECONDS: Final = 86_400

#: Bytes in one GB of `media_cache_gb`, as `build._BYTES_PER_GB` counts them.
_BYTES_PER_GB: Final = 1024**3

#: A full cache is emptied to this share of its cap, so that it is not evicting on every store.
EVICT_TO_PERCENT: Final = 95

#: Rows read at a time while evicting.
_EVICT_BATCH: Final = 100

#: `stats.json` is rewritten at most this often, seconds (the settings page needs no faster).
PUBLISH_INTERVAL_SECONDS: Final = 15.0

#: Longest the loop sleeps, so that `stop` and SIGTERM are seen within a second.
_MAX_WAIT_SECONDS: Final = 1.0

#: Largest `stats.json` a reader takes in. The real one is under 1 KB.
_MAX_STATS_BYTES: Final = 16 * 1024

#: Longest text passed on from `stats.json`, and longest `ETag` kept (Wikimedia's are 32 hex).
_MAX_TEXT_CHARS: Final = 200

_MEDIA_DIR: Final = "media"
_FILES_DIR: Final = "files"
_STATS_NAME: Final = "stats.json"

#: How `read_cached` opens each directory and the file: no link is followed at any step, and
#: opening a pipe planted in the file's place returns at once instead of waiting for a writer.
_OPEN_DIRECTORY: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_OPEN_FILE: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

#: The socket is for its owner and group (the API user is in the group), nobody else.
_SOCKET_MODE: Final = 0o660

#: The statuses that ask the client to slow down, and those that say the image is gone.
_THROTTLED: Final = frozenset({429, 503})
_GONE: Final = frozenset({404, 410})

_KEY: Final = re.compile(r"[0-9a-f]{64}")
_DIGITS: Final = re.compile(r"[0-9]+")

#: Counts that only grow; they live in `index.db` and so survive a restart.
_COUNTERS: Final = (
    "articles_viewed",
    "images_local",
    "images_remote",
    "downloaded_files",
    "downloaded_bytes",
    "rechecked",
    "updated",
    "removed_upstream",
    "evicted",
    "failures",
    "rejected",
    "queue_dropped",
)

#: What `stats.json` holds, by type; `read_media_stats` accepts nothing else.
_STATS_NUMBERS: Final = (*_COUNTERS, "queue_length", "cache_files", "cache_bytes", "cap_bytes")
_STATS_TEXTS: Final = ("reason", "paused_until", "updated_at", "last_throttle_at")
_STATES: Final = frozenset({"running", "paused", "off"})

_OFF_REASON: Final = (
    "media_contact is not set in mirror.yaml, so nothing is fetched; images without a local copy "
    "come from Wikimedia"
)
_STOPPED_REASON: Final = "the image fetcher is not running"

_SCHEMA: Final = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
CREATE TABLE IF NOT EXISTS files (
    key TEXT PRIMARY KEY, tail TEXT, bytes INTEGER NOT NULL, etag TEXT,
    fetched_at REAL NOT NULL, checked_at REAL NOT NULL, viewed_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS files_by_view ON files (viewed_at, key);
CREATE TABLE IF NOT EXISTS failed (key TEXT PRIMARY KEY, until REAL NOT NULL);
CREATE INDEX IF NOT EXISTS failed_by_until ON failed (until);
CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value);
"""


def _log_extra(event: str) -> dict[str, str]:
    """The structured fields of one log line."""
    return {"component": "media", "event": event}


# -- what the API process uses ----------------------------------------------------------------


def cached_file(data_dir: Path, ref: MediaRef) -> Path:
    """Where the copy of an image is, if the box holds one.

    Args:
        data_dir: The service's local data directory.
        ref: The image.

    Returns:
        `<data_dir>/media/files/<kk>/<key>`; the file may not exist. Everything from `files/` down
        belongs to the fetcher's user, so another process MUST NOT open this path: it reads the
        copy with `read_cached`, which follows nothing that user could plant.
    """
    return _file_of(data_dir, cache_key(ref))


def _file_of(data_dir: Path, key: str) -> Path:
    """The path of the copy cached under `key`."""
    return data_dir / _MEDIA_DIR / _FILES_DIR / key[:2] / key


def read_cached(data_dir: Path, ref: MediaRef) -> bytes | None:
    """The cached copy of an image, or None when there is none or it cannot be trusted.

    For the API process. `<data_dir>/media` is made by the installer inside a directory the
    fetcher cannot write, so it is the trusted starting point. Everything below belongs to the
    fetcher's user, which has internet access: each level is opened from the one above without
    following a link, and the file must belong to the media directory's owner, so a planted link,
    symbolic or hard, cannot make this read another of the API's files.

    Args:
        data_dir: The service's local data directory.
        ref: The image. One without a `content_type` is never stored, so it is not looked for.

    Returns:
        The whole body, at most `MAX_BODY_BYTES`; or None when the copy is absent, a link, not a
        regular file, another user's, empty, too large, unreadable or changing while it is read.
        Never raises.
    """
    if content_type(ref) is None:
        return None
    key = cache_key(ref)
    opened: list[int] = []
    try:
        opened.append(os.open(data_dir / _MEDIA_DIR, _OPEN_DIRECTORY))
        for name in (_FILES_DIR, key[:2]):
            opened.append(os.open(name, _OPEN_DIRECTORY, dir_fd=opened[-1]))
        opened.append(os.open(key, _OPEN_FILE, dir_fd=opened[-1]))
        status = os.fstat(opened[-1])
        if not stat.S_ISREG(status.st_mode) or not 0 < status.st_size <= MAX_BODY_BYTES:
            return None
        if status.st_nlink != 1 or status.st_uid != os.fstat(opened[0]).st_uid:
            # The fetcher renames one file into place and never links, so a second name or
            # another owner means a hard link to something else of the API's. The owner is what
            # holds, with or without the kernel's `protected_hardlinks`: a hard link keeps its
            # target's owner. The count alone does not, since a link can be opened and then
            # renamed over, which leaves one name by the time of `fstat`.
            return None
        # One byte more than the size just seen, so that a file changed since then is noticed.
        with os.fdopen(opened[-1], "rb", closefd=False) as handle:
            data = handle.read(status.st_size + 1)
        return data if len(data) == status.st_size else None
    except OSError:
        # Absent, a link, no permission or evicted a moment ago. Saying nothing is safe: the
        # caller redirects the browser to Wikimedia instead.
        return None
    finally:
        for descriptor in reversed(opened):
            with contextlib.suppress(OSError):
                # Nothing was written, so a failed close loses nothing; this must not raise.
                os.close(descriptor)


def read_media_stats(data_dir: Path) -> dict[str, Any] | None:
    """The fetcher's last published statistics, or None when there are none that can be trusted.

    The file is written by a more exposed user than its reader, so it is read with a size bound,
    must be a regular file (no symlink, no pipe that would block), every field is type-checked and
    a lone surrogate in a text becomes `?`.

    Args:
        data_dir: The service's local data directory.

    Returns:
        `state` ("running", "paused" or "off"), the texts `reason`, `paused_until`, `updated_at`
        and `last_throttle_at` (each may be None; times are `YYYY-MM-DDTHH:MM:SSZ`) and the
        counts; or None when the file is absent, unreadable, torn or of another shape. Never
        raises.

        "off" means no `media_contact` or a fetcher that stopped; `reason` says which. A killed
        process cannot say that it stopped and leaves its last state, such as "running", behind,
        so the settings page shows `updated_at`, the time of the last report. That is not a
        heartbeat: an idle fetcher has nothing new to write.
    """
    try:
        descriptor = os.open(
            data_dir / _MEDIA_DIR / _STATS_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        try:
            regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
            data = os.read(descriptor, _MAX_STATS_BYTES + 1) if regular else b""
        finally:
            os.close(descriptor)
        if not data or len(data) > _MAX_STATS_BYTES:
            return None
        raw = json.loads(data)
    except (OSError, ValueError, RecursionError):
        # Absent is normal before the fetcher's first start, and a damaged file is not worth
        # failing a page for; both read as "no statistics".
        return None
    if not isinstance(raw, dict):
        return None
    state = raw.get("state")
    if not isinstance(state, str) or state not in _STATES:
        return None
    stats: dict[str, Any] = {"state": state}
    for name in _STATS_NUMBERS:
        number = raw.get(name)
        if type(number) is not int or number < 0:
            return None
        stats[name] = number
    for name in _STATS_TEXTS:
        text = raw.get(name)
        if text is not None and not isinstance(text, str):
            return None
        if text is not None:
            # JSON can spell a lone surrogate, a str that no response can encode.
            text = text[:_MAX_TEXT_CHARS].encode("utf-8", "replace").decode("utf-8")
        stats[name] = text
    return stats


class MediaNotifier:
    """Tells the fetcher what was viewed: one datagram a call, never blocking, never raising.

    Safe to share between the API's worker threads. A message that cannot be sent (no fetcher,
    its queue full, the send refused, a name too long for the line) is only counted in `dropped`.
    That silence is safe: the image is still shown from Wikimedia or from the box, and the next
    view asks again. An `AF_UNIX` send is not network egress and writes no file.

    Attributes:
        dropped: Messages that could not be sent.
    """

    def __init__(self, socket_path: Path) -> None:
        """Make the sending socket; nothing is connected or sent until a call.

        Args:
            socket_path: The fetcher's socket (`MirrorConfig.media_socket`).
        """
        self._address = os.fspath(socket_path)
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._socket.setblocking(False)
        self._lock = threading.Lock()
        self.dropped = 0

    def wanted(self, ref: MediaRef) -> None:
        """Say that the browser was redirected to Wikimedia for this image."""
        self._send("W", ref)

    def served(self, ref: MediaRef) -> None:
        """Say that the local copy of this image was served."""
        self._send("H", ref)

    def article(self) -> None:
        """Say that an article page was shown."""
        self._send("A")

    def refresh(self, ref: MediaRef) -> bool:
        """Ask for this image to be checked now.

        Returns:
            Whether the message was sent; one that was not is counted in `dropped`. A caller
            with many images counts its own from this, as `dropped` is shared between threads.
        """
        return self._send("R", ref)

    def recheck_all(self) -> None:
        """Ask for every copy to be checked again, at the fetcher's normal pace."""
        self._send("C")

    def close(self) -> None:
        """Close the socket; later calls only count as dropped."""
        self._socket.close()

    def _send(self, letter: str, ref: MediaRef | None = None) -> bool:
        """Send one line: the letter, and for an image a space and its local address.

        Returns:
            Whether it was sent.
        """
        try:
            tail = "" if ref is None else f" {local_url(ref)[len(MEDIA_PREFIX) :]}"
            line = f"{letter}{tail}".encode("ascii")
            if len(line) <= MAX_DATAGRAM_BYTES:
                self._socket.sendto(line, self._address)
                return True
        except (OSError, ValueError):
            # Counted below; see the class docstring for why nothing else is done.
            pass
        with self._lock:
            self.dropped += 1
        return False


# -- the fetcher ------------------------------------------------------------------------------


@dataclass(slots=True)
class MediaJob:
    """One request the fetcher intends to make.

    Attributes:
        ref: The image.
        key: `mediaurl.cache_key(ref)`.
        recheck: Whether this checks a copy the cache holds; if the copy has gone by the time the
            job runs, the job is dropped.
        not_before: Earliest time to run it (seconds since the epoch), set by the back-off.
        attempts: Failed attempts so far.
        throttles: Times the server answered 429 or 503 to it.
    """

    ref: MediaRef
    key: str
    recheck: bool = False
    not_before: float = 0.0
    attempts: int = 0
    throttles: int = 0


class _Row(NamedTuple):
    """What the index knows about one cached file."""

    tail: str | None
    size: int
    etag: str | None
    checked_at: float


@dataclass(frozen=True, slots=True)
class _Reply:
    """What one request came to; `stored` means the body is complete in the temporary file."""

    outcome: Literal["stored", "unchanged", "gone", "refused", "throttled", "failed"]
    status: int
    size: int = 0
    etag: str | None = None
    retry_after: str | None = None


class MediaCache:
    """The fetcher's state and steps; `run_media` calls them in a loop.

    Every step takes `now` (seconds since the epoch), so tests drive it with a fake clock. All of
    it must be used from one thread.

    Attributes:
        requesting: True while a request is on the network, when SIGTERM may cut it short.
    """

    def __init__(
        self,
        config: MirrorConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        guard: Callable[[], contextlib.AbstractContextManager[object]] = contextlib.nullcontext,
    ) -> None:
        """Open the index, creating it if needed; nothing is requested or deleted.

        Args:
            config: Service settings (`data_dir`, `media_contact`, `media_cache_gb`). Without a
                contact there is no HTTP client and no job is ever handed out.
            transport: Test seam. Never set in production.
            clock: Seconds since the epoch, read while a request runs. A test seam.
            guard: Makes what each request runs inside, to bound it by wall-clock time;
                `run_media` passes `_deadline_alarm`. By default nothing, which tests keep.

        Raises:
            OSError: The media directory or the index file cannot be created.
            sqlite3.Error: `index.db` is not a usable database.
        """
        self._data_dir = config.data_dir
        self._media = config.data_dir / _MEDIA_DIR
        self._files = self._media / _FILES_DIR
        self._cap_bytes = config.media_cache_gb * _BYTES_PER_GB
        self._clock = clock
        self._guard = guard
        self.requesting = False
        # Only this directory and below: the data directory is another user's, and must exist.
        self._media.mkdir(exist_ok=True)
        self._files.mkdir(exist_ok=True)
        index = self._media / "index.db"
        # Made before SQLite would, so that it (and the WAL files, which copy its mode) is private.
        os.close(os.open(index, os.O_WRONLY | os.O_CREAT, 0o600))
        self._db = sqlite3.connect(index, isolation_level=None)
        try:
            self._db.executescript(_SCHEMA)
            # A database of another shape fails here, at start, rather than job by job.
            self._db.execute(
                "SELECT key, tail, bytes, etag, fetched_at, checked_at, viewed_at "
                "FROM files LIMIT 0"
            )
            self._load_state(clock())
        except sqlite3.Error:
            self._db.close()
            raise
        self._queue: OrderedDict[str, MediaJob] = OrderedDict()
        self._next_start = 0.0
        self._published: dict[str, Any] | None = None
        self._published_at: float | None = None
        self._client = (
            None
            if config.media_contact is None
            else _client(config.media_contact, transport=transport)
        )

    def _load_state(self, now: float) -> None:
        """Read what survives a restart: the totals, a pause and an unfinished re-check of all."""
        self._file_count, self._file_bytes = self._totals()
        # A restart must not cut a pause short; nor may a damaged value or a clock that went back
        # stretch it past the bound.
        self._paused_until = min(
            float(self._recall("paused_until") or 0.0), now + MAX_PAUSE_SECONDS
        )
        sweep = self._recall("sweep_at")
        self._sweep_at = None if sweep is None else float(sweep)
        self._sweep_after = str(self._recall("sweep_after") or "")

    def close(self) -> None:
        """Close the HTTP client and the index."""
        if self._client is not None:
            self._client.close()
        self._db.close()

    # -- what arrives -------------------------------------------------------------------------

    def handle(self, message: bytes, now: float) -> None:
        """Take in one datagram; anything that is not a well-formed message is counted and dropped.

        Args:
            message: The datagram as received.
            now: The time, seconds since the epoch.
        """
        if len(message) > MAX_DATAGRAM_BYTES or not message.isascii():
            self._count("rejected")
            return
        letter, space, tail = message.decode("ascii").partition(" ")
        if letter == "A" and not space:
            self._count("articles_viewed")
        elif letter == "C" and not space:
            self._recheck_all(now)
        elif letter in ("W", "H", "R") and (ref := from_local(tail)) is not None:
            self._viewed(letter, ref, now)
        else:
            self._count("rejected")

    def _viewed(self, letter: str, ref: MediaRef, now: float) -> None:
        """Count a W, H or R message and queue the request it calls for, if any."""
        if letter == "W":
            self._count("images_remote")
        elif letter == "H":
            self._count("images_local")
        if content_type(ref) is None:
            return  # never stored (an SVG original and the like): shown from Wikimedia
        key = cache_key(ref)
        row = self._row(key)
        if row is not None and not _file_of(self._data_dir, key).is_file():
            self._forget(key, row.size)
            row = None
        if row is not None:
            if letter != "R":
                # An adopted file has no address until a view brings it.
                self._db.execute(
                    "UPDATE files SET viewed_at = ?, tail = COALESCE(tail, ?) WHERE key = ?",
                    (now, local_url(ref)[len(MEDIA_PREFIX) :], key),
                )
            stale = letter == "H" and now - row.checked_at > CHECK_AFTER_SECONDS
            if letter != "R" and not stale:
                return
        failed = self._is_failed(key, now)
        if letter == "R" or not failed:
            # A refresh is a person asking, so an image being left alone is tried, once: with all
            # but one attempt spent, another failure leaves it alone again.
            attempts = MAX_ATTEMPTS - 1 if failed else 0
            job = MediaJob(ref, key, recheck=row is not None, attempts=attempts)
            self._enqueue(job, urgent=letter == "R")

    def _recheck_all(self, now: float) -> None:
        """Start (or restart) checking every copy, one at a time as the queue runs empty.

        A position in key order, not 100,000 queued jobs: each copy is taken up once, and one that
        fails is retried by its job's own bounded back-off.
        """
        self._sweep_at, self._sweep_after = now, ""
        self._remember("sweep_at", now)
        self._remember("sweep_after", "")

    def _enqueue(self, job: MediaJob, *, urgent: bool) -> None:
        """Add a job, once per image, at the front when urgent; a full queue drops and counts it."""
        pending = self._queue.get(job.key)
        if pending is None:
            if len(self._queue) >= MAX_PENDING:
                self._count("queue_dropped")
                return
            self._queue[job.key] = job
        else:
            pending.recheck = job.recheck  # the newer view knows whether a copy is still there
            if urgent:
                pending.not_before = 0.0
        if urgent:
            self._queue.move_to_end(job.key, last=False)

    # -- what is due --------------------------------------------------------------------------

    def next_job(self, now: float) -> MediaJob | None:
        """Take the next job that may start now.

        Args:
            now: The time, seconds since the epoch.

        Returns:
            The job, removed from the queue; or None while paused, inside the spacing between two
            requests, or when nothing is due.
        """
        # A wall clock set back must not stretch a wait past its bound.
        longest_spacing = max(MIN_REQUEST_INTERVAL_SECONDS, MAX_BODY_BYTES / MAX_BYTES_PER_SECOND)
        self._next_start = min(self._next_start, now + longest_spacing)
        self._paused_until = min(self._paused_until, now + MAX_PAUSE_SECONDS)
        if self._client is None or now < max(self._paused_until, self._next_start):
            return None
        for key, job in self._queue.items():
            if job.not_before <= now or job.not_before > now + MAX_BACKOFF_SECONDS:
                del self._queue[key]
                return job
        return self._next_swept(now)

    def _next_swept(self, now: float) -> MediaJob | None:
        """The next copy of a re-check of all, or None (none running, finished, or one skipped)."""
        if self._sweep_at is None:
            return None
        found = self._db.execute(
            "SELECT key, tail FROM files WHERE key > ? AND checked_at < ? AND tail IS NOT NULL "
            "ORDER BY key LIMIT 1",
            (self._sweep_after, self._sweep_at),
        ).fetchone()
        if found is None:
            self._sweep_at = None
            self._remember("sweep_at", None)
            return None
        key, tail = found
        # Moved on before the request, so no failure can bring the sweep back to this copy.
        self._sweep_after = key
        self._remember("sweep_after", key)
        ref = from_local(tail)
        if ref is None or cache_key(ref) != key or key in self._queue or self._is_failed(key, now):
            return None
        return MediaJob(ref, key, recheck=True)

    def delay(self, now: float) -> float:
        """How long the loop may sleep before a job could be due, seconds, at most one."""
        due = [job.not_before for job in self._queue.values()]
        if self._sweep_at is not None:
            due.append(now)
        if not due:
            return _MAX_WAIT_SECONDS
        ready = max(min(due), self._next_start, self._paused_until)
        return min(max(ready - now, 0.0), _MAX_WAIT_SECONDS)

    # -- one request --------------------------------------------------------------------------

    def perform(self, job: MediaJob, now: float) -> None:
        """Make a job's request and act on the answer; no failure of one job escapes.

        Args:
            job: A job `next_job` handed out.
            now: The time it starts, seconds since the epoch.
        """
        try:
            self._perform(job, now)
        except Exception as exc:
            # One job must not end the loop. The class only: an OSError's text holds the path.
            # The job is dropped, not requeued, so nothing can repeat without bound.
            logger.error(
                "media: a job failed unexpectedly (%s)",
                type(exc).__name__,
                extra=_log_extra("job_error"),
            )
            with contextlib.suppress(sqlite3.Error):
                # A failing database is already in the line above; counting it must not raise.
                self._count("failures")

    def _perform(self, job: MediaJob, now: float) -> None:
        """`perform` without its safety net."""
        row = self._row(job.key)
        if job.recheck and row is None:
            return  # evicted or removed since it was queued
        path = _file_of(self._data_dir, job.key)
        path.parent.mkdir(exist_ok=True)
        temp = path.with_name(f".{job.key}.tmp")
        etag = row.etag if row is not None and job.recheck and path.is_file() else None
        self._next_start = now + MIN_REQUEST_INTERVAL_SECONDS
        try:
            try:
                reply = self._request(job.ref, etag, temp, now + FETCH_DEADLINE_SECONDS)
            except (httpx.HTTPError, _Overdue) as exc:
                done = max(now, self._clock())
                why = "over the deadline" if isinstance(exc, _Overdue) else type(exc).__name__
                self._retry(job, done, why)
                return
            done = max(now, self._clock())
            self._next_start = max(self._next_start, now + reply.size / MAX_BYTES_PER_SECOND)
            logger.debug(
                "media: status %d, %d bytes, %.1f s",
                reply.status,
                reply.size,
                done - now,
                extra=_log_extra("request"),
            )
            self._act(job, row, reply, temp, done)
        finally:
            temp.unlink(missing_ok=True)

    def _request(self, ref: MediaRef, etag: str | None, temp: Path, deadline: float) -> _Reply:
        """Ask Wikimedia for one image; a good body is written to `temp` and flushed to disk.

        Args:
            ref: The image; its `upstream_url` is the only address requested.
            etag: The copy's fingerprint, sent as `If-None-Match`; None for a plain fetch.
            temp: Where the body goes.
            deadline: The body must be complete by this time, seconds since the epoch.

        Raises:
            httpx.HTTPError: No usable answer (refused connection, timeout, broken reply).
            _Overdue: The guard's wall-clock bound passed, wherever the request stood.
        """
        client = self._client
        assert client is not None  # next_job hands out nothing without one
        headers = {} if etag is None else {"If-None-Match": etag}
        self.requesting = True
        try:
            with (
                self._guard(),
                client.stream("GET", upstream_url(ref), headers=headers) as response,
            ):
                # No cookie is ever sent back: it would tie one request to the next.
                client.cookies.clear()
                status = response.status_code
                if status in _THROTTLED:
                    wait_for = response.headers.get("retry-after")
                    return _Reply("throttled", status, retry_after=wait_for)
                if status in _GONE:
                    return _Reply("gone", status)
                if status == httpx.codes.NOT_MODIFIED and etag is not None:
                    return _Reply("unchanged", status)
                if 300 <= status < 400:
                    return _Reply("refused", status)
                if status != httpx.codes.OK:
                    return _Reply("failed", status)
                kind = response.headers.get("content-type", "").partition(";")[0]
                # Identity was asked for, so a coded body is a wrong reply; refusing it also
                # keeps the size cap below from being applied to anything that expands.
                coding = response.headers.get("content-encoding", "identity")
                if kind.strip().lower() != content_type(ref) or coding.lower() != "identity":
                    return _Reply("refused", status)
                return self._save(response, temp, deadline)
        finally:
            self.requesting = False

    def _save(self, response: httpx.Response, temp: Path, deadline: float) -> _Reply:
        """Stream an accepted body into `temp`, within the size cap and the deadline."""
        status = response.status_code
        size = 0
        with temp.open("wb") as handle:
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    return _Reply("refused", status, size=size)
                if self._clock() > deadline:
                    return _Reply("failed", status, size=size)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if size == 0:
            return _Reply("failed", status)  # an empty file would be served as a broken image
        etag = response.headers.get("etag")
        if etag is not None and not (
            len(etag) <= _MAX_TEXT_CHARS and etag.isascii() and etag.isprintable()
        ):
            etag = None  # could not be sent back as a header
        return _Reply("stored", status, size=size, etag=etag)

    def _act(self, job: MediaJob, row: _Row | None, reply: _Reply, temp: Path, done: float) -> None:
        """Apply a reply to the cache, the index and the queue."""
        if reply.outcome in ("stored", "unchanged"):
            # It answers again (a refresh tried it), so it is no longer left alone.
            self._db.execute("DELETE FROM failed WHERE key = ?", (job.key,))
        if reply.outcome == "stored":
            self._store(job, row, reply, temp, done)
        elif reply.outcome == "unchanged":
            self._db.execute("UPDATE files SET checked_at = ? WHERE key = ?", (done, job.key))
            self._count("rechecked")
        elif reply.outcome == "gone" and job.recheck and row is not None:
            self._remove(job.key, row.size)
            self._count("removed_upstream")
            self._count("rechecked")
        elif reply.outcome in ("gone", "refused"):
            # A copy already held stays: only "gone" says it should not be shown.
            self._count("failures")
            self._fail_for_good(job.key, done, _REFUSED_FOR_SECONDS)
            logger.info(
                "media: an image is left alone for %d days (status %d)",
                _REFUSED_FOR_SECONDS // 86_400,
                reply.status,
                extra=_log_extra("refused"),
            )
        elif reply.outcome == "throttled":
            self._throttle(job, reply, done)
        else:
            self._retry(job, done, f"status {reply.status}")

    def _store(
        self, job: MediaJob, row: _Row | None, reply: _Reply, temp: Path, done: float
    ) -> None:
        """Rename the body into place, record it, and make room if the cache is now too large."""
        temp.replace(_file_of(self._data_dir, job.key))
        # `viewed_at` of a copy being replaced is kept: a re-check is not a view.
        self._db.execute(
            "INSERT INTO files (key, tail, bytes, etag, fetched_at, checked_at, viewed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET tail = excluded.tail, "
            "bytes = excluded.bytes, etag = excluded.etag, fetched_at = excluded.fetched_at, "
            "checked_at = excluded.checked_at",
            (
                job.key,
                local_url(job.ref)[len(MEDIA_PREFIX) :],
                reply.size,
                reply.etag,
                done,
                done,
                done,
            ),
        )
        self._file_count += row is None
        self._file_bytes += reply.size - (0 if row is None else row.size)
        self._count("downloaded_files")
        self._count("downloaded_bytes", reply.size)
        if job.recheck:
            self._count("rechecked")
            self._count("updated")
        self.evict(done)

    def _throttle(self, job: MediaJob, reply: _Reply, done: float) -> None:
        """Pause every request as the server asks, and put the job back at the end of the queue."""
        pause = _pause_seconds(reply.retry_after, done)
        self._paused_until = done + pause
        self._remember("paused_until", self._paused_until)
        self._remember("last_throttle_at", done)
        logger.warning(
            "media: Wikimedia answered %d; pausing for %.0f s",
            reply.status,
            pause,
            extra=_log_extra("throttled"),
        )
        job.throttles += 1
        if job.throttles < MAX_THROTTLES:
            self._enqueue(job, urgent=False)
        else:
            self._count("failures")  # dropped, not left alone: the next view asks again

    def _retry(self, job: MediaJob, done: float, why: str) -> None:
        """Put a failed job back with exponential back-off, or give it up after `MAX_ATTEMPTS`.

        Args:
            job: The job that failed.
            done: When it failed.
            why: A status or an exception class name, for the log; never a message or an address.
        """
        self._count("failures")
        job.attempts += 1
        logger.info(
            "media: request failed (%s), attempt %d of %d",
            why,
            job.attempts,
            MAX_ATTEMPTS,
            extra=_log_extra("failed"),
        )
        if job.attempts >= MAX_ATTEMPTS:
            self._fail_for_good(job.key, done, _GAVE_UP_FOR_SECONDS)
            return
        backoff = _FIRST_BACKOFF_SECONDS * 2 ** (job.attempts - 1)
        job.not_before = done + min(backoff, MAX_BACKOFF_SECONDS)
        self._enqueue(job, urgent=False)

    # -- the cache ----------------------------------------------------------------------------

    def evict(self, now: float) -> None:  # noqa: ARG002 - every step takes the time
        """While the cache is over its cap, delete the copies viewed longest ago, down to 95%."""
        if self._file_bytes <= self._cap_bytes:
            return
        target = self._cap_bytes * EVICT_TO_PERCENT // 100
        evicted = 0
        while self._file_bytes > target:
            oldest = self._db.execute(
                "SELECT key, bytes FROM files ORDER BY viewed_at, key LIMIT ?", (_EVICT_BATCH,)
            ).fetchall()
            if not oldest:
                break
            for key, size in oldest:
                if self._file_bytes <= target:
                    break
                self._remove(key, size)
                evicted += 1
        self._count("evicted", evicted)
        logger.info(
            "media: the cache was full; %d copies deleted", evicted, extra=_log_extra("evicted")
        )

    def reconcile(self, now: float, stop: threading.Event | None = None) -> None:
        """Make the files and the index agree after whatever ended the last run; then evict.

        One pass over the 256 directories. A file with no row (a crash between rename and commit)
        is adopted as never checked; anything else without one (temporary files, links, other
        names) is deleted; a row with no file is dropped.

        Args:
            now: The time, seconds since the epoch.
            stop: Ends the pass early when set; the next start redoes it.
        """
        adopted = removed = dropped = 0
        for entry in list(os.scandir(self._files)):
            if not entry.is_dir(follow_symlinks=False):
                Path(entry.path).unlink()
                removed += 1
        for number in range(256):
            if stop is not None and stop.is_set():
                break
            prefix = f"{number:02x}"
            # One directory's rows at a time, so memory does not grow with the cache.
            unseen = dict(
                self._db.execute(
                    # "g" sorts after every hex digit.
                    "SELECT key, bytes FROM files WHERE key >= ? AND key < ?",
                    (prefix, f"{prefix}g"),
                )
            )
            directory = self._files / prefix
            entries = list(os.scandir(directory)) if directory.is_dir() else []
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    continue
                regular = entry.is_file(follow_symlinks=False)
                if regular and unseen.pop(entry.name, None) is not None:
                    continue
                if regular and entry.name.startswith(prefix) and _KEY.fullmatch(entry.name):
                    status = entry.stat(follow_symlinks=False)
                    self._db.execute(
                        "INSERT INTO files VALUES (?, NULL, ?, NULL, ?, 0, ?)",
                        (entry.name, status.st_size, status.st_mtime, min(status.st_mtime, now)),
                    )
                    adopted += 1
                else:
                    Path(entry.path).unlink()
                    removed += 1
            for key in unseen:
                self._db.execute("DELETE FROM files WHERE key = ?", (key,))
                dropped += 1
        self._db.execute("DELETE FROM failed WHERE until <= ?", (now,))
        self._file_count, self._file_bytes = self._totals()
        logger.info(
            "media: %d copies, %d bytes; %d adopted, %d stray files deleted, %d rows dropped",
            self._file_count,
            self._file_bytes,
            adopted,
            removed,
            dropped,
            extra=_log_extra("reconciled"),
        )
        self.evict(now)

    def _totals(self) -> tuple[int, int]:
        """How many copies the index holds, and their bytes."""
        sums = "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM files"
        count, size = self._db.execute(sums).fetchone()
        return int(count), int(size)

    def _row(self, key: str) -> _Row | None:
        """The index's row for a key, or None."""
        found = self._db.execute(
            "SELECT tail, bytes, etag, checked_at FROM files WHERE key = ?", (key,)
        ).fetchone()
        return None if found is None else _Row(*found)

    def _forget(self, key: str, size: int) -> None:
        """Drop a copy's row and take it off the totals."""
        self._db.execute("DELETE FROM files WHERE key = ?", (key,))
        self._file_count -= 1
        self._file_bytes -= size

    def _remove(self, key: str, size: int) -> None:
        """Delete a copy: the file first, so a crash in between leaves only a row to drop."""
        _file_of(self._data_dir, key).unlink(missing_ok=True)
        self._forget(key, size)

    def _is_failed(self, key: str, now: float) -> bool:
        """Whether an image is still being left alone."""
        found = self._db.execute("SELECT until FROM failed WHERE key = ?", (key,)).fetchone()
        return found is not None and found[0] > now

    def _fail_for_good(self, key: str, now: float, seconds: float) -> None:
        """Leave an image alone for `seconds`; expired entries go, so the table stays bounded."""
        self._db.execute("DELETE FROM failed WHERE until <= ?", (now,))
        self._db.execute("INSERT OR REPLACE INTO failed VALUES (?, ?)", (key, now + seconds))

    def _count(self, name: str, by: int = 1) -> None:
        """Add to one of the persisted counters."""
        self._db.execute(
            "INSERT INTO counters VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
            (name, by),
        )

    def _recall(self, name: str) -> Any:
        """A value kept across restarts, or None."""
        found = self._db.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
        return None if found is None else found[0]

    def _remember(self, name: str, value: float | str | None) -> None:
        """Keep a value across restarts; None forgets it."""
        if value is None:
            self._db.execute("DELETE FROM state WHERE name = ?", (name,))
        else:
            self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (name, value))

    # -- statistics ---------------------------------------------------------------------------

    def publish(self, now: float, *, force: bool = False, stopped: bool = False) -> None:
        """Write `stats.json` if something changed and the last write is 15 s old.

        Args:
            now: The time, seconds since the epoch.
            force: Write whatever the age and whether or not anything changed (start and stop).
            stopped: This is the last write of a run: say "off", because the fetcher is ending.
        """
        if (
            not force
            and self._published_at is not None
            and 0 <= now - self._published_at < PUBLISH_INTERVAL_SECONDS
        ):
            return
        try:
            snapshot = self._snapshot(now, stopped=stopped)
            if not force and snapshot == self._published:
                return
            # Set first, so that a disk that refuses the write is tried again in 15 s, not at once.
            self._published_at = now
            temp = self._media / f".{_STATS_NAME}.tmp"
            temp.write_text(json.dumps({**snapshot, "updated_at": _utc(now)}), encoding="utf-8")
            temp.replace(self._media / _STATS_NAME)
        except (OSError, sqlite3.Error) as exc:
            logger.warning(
                "media: the statistics could not be written (%s)",
                type(exc).__name__,
                extra=_log_extra("publish_error"),
            )
            return
        self._published = snapshot

    def _snapshot(self, now: float, *, stopped: bool) -> dict[str, Any]:
        """The statistics as they stand, without `updated_at`: counts and times, no names."""
        counts = dict(self._db.execute("SELECT name, value FROM counters"))
        throttled = self._recall("last_throttle_at")
        reason = _STOPPED_REASON if stopped else _OFF_REASON if self._client is None else None
        paused = reason is None and now < self._paused_until
        return {
            "state": "off" if reason is not None else "paused" if paused else "running",
            "reason": reason,
            "paused_until": _utc(self._paused_until) if paused else None,
            **{name: counts.get(name, 0) for name in _COUNTERS},
            "queue_length": len(self._queue),
            "cache_files": self._file_count,
            "cache_bytes": self._file_bytes,
            "cap_bytes": self._cap_bytes,
            "last_throttle_at": None if throttled is None else _utc(float(throttled)),
        }


def _utc(seconds: float) -> str:
    """A time as `YYYY-MM-DDTHH:MM:SSZ`."""
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pause_seconds(retry_after: str | None, now: float) -> float:
    """How long to pause for a `Retry-After` value (seconds or an HTTP date), within the bounds."""
    text = (retry_after or "").strip()
    if _DIGITS.fullmatch(text):
        seconds = float(text)  # a float, because it takes any number of digits
    else:
        try:
            when = parsedate_to_datetime(text)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            seconds = when.timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_PAUSE_SECONDS  # absent or unreadable
    return min(max(seconds, MIN_PAUSE_SECONDS), MAX_PAUSE_SECONDS)


def _client(contact: str, *, transport: httpx.BaseTransport | None) -> httpx.Client:
    """The one HTTP client: one connection, TLS verified, no redirect, nothing from the environment.

    The User-Agent has the form Wikimedia's User-Agent policy (read 2026-12-29) asks for.

    Args:
        contact: `MirrorConfig.media_contact`.
        transport: Test seam. Never set in production.
    """
    # Both log URLs (httpx at INFO, httpcore with headers at DEBUG): image names and the contact.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        version = metadata.version("sfn-wiki-mirror")
    except metadata.PackageNotFoundError:
        version = "0"  # a source tree that was never installed; the contact still identifies it
    return httpx.Client(
        headers={
            "User-Agent": (
                f"sfn-wiki-mirror/{version} ({contact}) python-httpx/{httpx.__version__}"
            ),
            "Accept-Encoding": "identity",
        },
        timeout=httpx.Timeout(_READ_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS),
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        verify=True,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
    )


# -- the process ------------------------------------------------------------------------------


class _StartError(Exception):
    """The fetcher cannot start; the message is a plain sentence with nothing private in it."""


class _Terminated(BaseException):
    """SIGTERM arrived during a request. A `BaseException`, so no job handler swallows it."""


class _Overdue(BaseException):
    """A request ran past its wall-clock bound.

    A `BaseException`, so that no handler inside the HTTP libraries takes it for an error of
    their own; `MediaCache._perform` catches it by name.
    """


@contextlib.contextmanager
def _deadline_alarm() -> Iterator[None]:
    """Raise `_Overdue` in the block once `FETCH_DEADLINE_SECONDS` of wall-clock time have passed.

    It covers what no httpx timeout does: response headers that drip in and `103` replies without
    end. The timer is disarmed however the block ends. Off the main thread, where no handler can
    be set, it does nothing (as `_sigterm_sets`); the service's loop runs on the main thread.

    Raises:
        _Overdue: Inside the block, when the time is up.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def expire(signum: int, frame: FrameType | None) -> None:  # noqa: ARG001 - signal API
        """Interrupt whatever the request is doing."""
        raise _Overdue

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, FETCH_DEADLINE_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL if previous is None else previous)


def run_media(
    config: MirrorConfig,
    *,
    stop: threading.Event | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.time,
    wait: Callable[[float], None] | None = None,
) -> int:
    """Run the image fetcher until `stop` is set or SIGTERM arrives.

    Without `media_contact` it publishes the state "off" and returns at once, having bound no
    socket and opened no connection.

    Args:
        config: Service settings (`data_dir`, `media_contact`, `media_cache_gb`, `media_socket`).
        stop: Ends the loop when set.
        transport: Test seam. Never set in production.
        clock: Seconds since the epoch. A test seam.
        wait: Sleeps for at most the given seconds; by default until a datagram arrives. A test
            seam.

    Returns:
        The process's exit status: 0 after a clean stop or when off, 1 when it cannot run.
    """
    stop = threading.Event() if stop is None else stop
    media = config.data_dir / _MEDIA_DIR
    try:
        media.mkdir(exist_ok=True)
        with _only_instance(media):
            if config.media_contact is None:
                with contextlib.closing(MediaCache(config, clock=clock)) as cache:
                    cache.publish(clock(), force=True)
                logger.info("media: off, %s", _OFF_REASON, extra=_log_extra("off"))
                return 0
            with (
                _listening(config.media_socket) as server,
                contextlib.closing(
                    MediaCache(config, transport=transport, clock=clock, guard=_deadline_alarm)
                ) as cache,
            ):
                try:
                    _serve(cache, server, stop, clock, wait)
                finally:
                    # Or the settings page would go on reading "running" after the process ended.
                    cache.publish(clock(), force=True, stopped=True)
    except _StartError as exc:
        logger.error("media: cannot start: %s", exc, extra=_log_extra("start_error"))
        return 1
    except Exception as exc:
        # The end of the process, whatever it was. The class only, and no traceback: an error's
        # text can hold a cached file's path or a URL.
        logger.error(
            "media: failed (%s); check data_dir/media and the socket's directory",
            type(exc).__name__,
            extra=_log_extra("fatal"),
        )
        return 1
    logger.info("media: stopped", extra=_log_extra("stopped"))
    return 0


def _serve(
    cache: MediaCache,
    server: socket.socket,
    stop: threading.Event,
    clock: Callable[[], float],
    wait: Callable[[float], None] | None,
) -> None:
    """The loop: take in datagrams, run the job that is due, publish, sleep."""

    def until_datagram(seconds: float) -> None:
        """Sleep until a datagram is waiting or `seconds` have passed."""
        select.select([server], [], [], seconds)

    sleep = until_datagram if wait is None else wait
    # `_Terminated` cuts a request short; the handler has set `stop`, and nothing is left half
    # done (the temporary file is removed on the way out).
    with contextlib.suppress(_Terminated), _sigterm_sets(stop, cache):
        cache.reconcile(clock(), stop)
        cache.publish(clock(), force=True)
        while not stop.is_set():
            _receive(cache, server, clock())
            now = clock()
            job = cache.next_job(now)
            if job is not None:
                cache.perform(job, now)
            cache.publish(clock())
            if job is None and not stop.is_set():
                sleep(cache.delay(clock()))


def _receive(cache: MediaCache, server: socket.socket, now: float) -> None:
    """Hand the waiting datagrams to the cache, at most `_DATAGRAMS_PER_TURN` of them."""
    for _ in range(_DATAGRAMS_PER_TURN):
        try:
            # One byte over the limit, so that a longer datagram is seen to be too long.
            message = server.recv(MAX_DATAGRAM_BYTES + 1)
        except BlockingIOError:
            return
        try:
            cache.handle(message, now)
        except Exception as exc:
            # No message may end the loop. The class only: the text can hold a path.
            logger.error(
                "media: a message could not be handled (%s)",
                type(exc).__name__,
                extra=_log_extra("message_error"),
            )


@contextlib.contextmanager
def _sigterm_sets(stop: threading.Event, cache: MediaCache) -> Iterator[None]:
    """Turn SIGTERM into `stop`, cutting a running request short, for the length of the block."""
    if threading.current_thread() is not threading.main_thread():
        yield  # only the main thread may set a handler; such a caller stops it with `stop`
        return

    def terminate(signum: int, frame: FrameType | None) -> None:  # noqa: ARG001 - signal API
        """Set `stop`; interrupt a request, which could otherwise block for 30 s."""
        stop.set()
        if cache.requesting:
            cache.requesting = False
            raise _Terminated

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        # None means a handler that was not set from Python, which cannot be put back.
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


@contextlib.contextmanager
def _only_instance(media: Path) -> Iterator[None]:
    """Hold `media/lock`: a second fetcher would double the pace and delete the first's downloads.

    Raises:
        _StartError: Another fetcher holds it. The kernel drops the lock however a holder dies.
    """
    descriptor = os.open(media / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            msg = "another image fetcher is already running"
            raise _StartError(msg) from None
        yield
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def _listening(path: Path) -> Iterator[socket.socket]:
    """Bind the datagram socket at `path`, mode 0660, non-blocking; remove it afterwards.

    Args:
        path: `MirrorConfig.media_socket`. Its directory is systemd's to make.

    Raises:
        _StartError: The directory is missing, or `path` is something other than a socket (only
            a stale socket is removed, never a file a wrong setting points at).
        OSError: The socket cannot be bound.
    """
    if not path.parent.is_dir():
        msg = "the directory of media_socket does not exist (the systemd unit makes it)"
        raise _StartError(msg)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        pass  # nothing left over from an earlier run
    else:
        if not stat.S_ISSOCK(mode):
            msg = "media_socket names something that is not a socket"
            raise _StartError(msg)
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(os.fspath(path))
        try:
            path.chmod(_SOCKET_MODE)
            server.setblocking(False)
            yield server
        finally:
            path.unlink(missing_ok=True)
