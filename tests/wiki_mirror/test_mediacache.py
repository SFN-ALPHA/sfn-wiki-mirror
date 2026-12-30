"""Qualifies the image cache: its datagrams, fetcher rules, files, statistics and privacy.

The fake Wikimedia is an `httpx.MockTransport` whose replies are the ones recorded from the real
media servers on 2026-12-29: a JPEG thumbnail with an unquoted `etag` and a `last-modified`, and
`400 text/html; charset=utf-8` for a width that is not served. Time is a fake clock; nothing
sleeps and nothing leaves the machine. The socket tests use a real datagram socket under
`tmp_path`, by a relative name, because an `AF_UNIX` path is limited to about 107 bytes.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from wiki_mirror import mediacache
from wiki_mirror.config import MirrorConfig
from wiki_mirror.mediacache import (
    CHECK_AFTER_SECONDS,
    FETCH_DEADLINE_SECONDS,
    MAX_DATAGRAM_BYTES,
    MAX_THROTTLES,
    MediaCache,
    MediaJob,
    MediaNotifier,
    cached_file,
    read_cached,
    read_media_stats,
    run_media,
)
from wiki_mirror.mediaurl import (
    MEDIA_PREFIX,
    MediaRef,
    cache_key,
    from_local,
    local_url,
    upstream_url,
)

CONTACT = "ops@example.org"
THUMB = "thumb/commons/thumb/a/a9/Example.jpg/250px-Example.jpg"
ETAG = "bac8acdda36f9e4f768deae87cabe6c5"
BODY = b"\xff\xd8\xff\xe0 a jpeg"
START = 1_800_000_000.0
DAY = 86_400


class Clock:
    """Seconds since the epoch, moved only by the test."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        """The time."""
        return self.now


def image(body: bytes = BODY, *, etag: str = ETAG, kind: str = "image/jpeg") -> httpx.Response:
    """The reply the media servers give for a thumbnail."""
    headers = {
        "content-type": kind,
        "etag": etag,
        "last-modified": "Mon, 28 Dec 2026 14:35:33 GMT",
    }
    return httpx.Response(200, headers=headers, content=body)


def status(code: int, **headers: str) -> httpx.Response:
    """A reply that is not an image."""
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    return httpx.Response(code, headers={"content-type": "text/html; charset=utf-8", **names})


class Wikimedia:
    """The media servers: records each request and answers the queued replies, then images."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.replies: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one request."""
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else image()
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply()
        return reply


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def wikimedia() -> Wikimedia:
    return Wikimedia()


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MirrorConfig:
    monkeypatch.chdir(tmp_path)
    return MirrorConfig(data_dir=tmp_path, media_contact=CONTACT, media_socket=Path("n.sock"))


@pytest.fixture
def make_cache(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock
) -> Iterator[Callable[..., MediaCache]]:
    made: list[MediaCache] = []

    def make(**changes: Any) -> MediaCache:
        cache = MediaCache(
            config.model_copy(update=changes),
            transport=httpx.MockTransport(wikimedia),
            clock=clock,
        )
        made.append(cache)
        return cache

    yield make
    for cache in made:
        cache.close()


@pytest.fixture
def cache(make_cache: Callable[..., MediaCache]) -> MediaCache:
    return make_cache()


@pytest.fixture
def umask_0027() -> Iterator[None]:
    previous = os.umask(0o027)
    yield
    os.umask(previous)


def ref(tail: str = THUMB) -> MediaRef:
    found = from_local(tail)
    assert found is not None
    return found


def named(name: str) -> MediaRef:
    return ref(f"thumb/commons/thumb/a/a9/{name}/250px-{name}")


def line(letter: str, image_ref: MediaRef) -> bytes:
    return f"{letter} {local_url(image_ref)[len(MEDIA_PREFIX) :]}".encode("ascii")


def run_due(cache: MediaCache, clock: Clock) -> MediaJob | None:
    job = cache.next_job(clock.now)
    if job is not None:
        cache.perform(job, clock.now)
    return job


def run_for(cache: MediaCache, clock: Clock, turns: int, step: float = 1.0) -> None:
    for _ in range(turns):
        run_due(cache, clock)
        clock.now += step


def fetch(cache: MediaCache, clock: Clock, image_ref: MediaRef) -> None:
    cache.handle(line("W", image_ref), clock.now)
    assert run_due(cache, clock) is not None
    clock.now += 10


def stats(cache: MediaCache, clock: Clock, data_dir: Path) -> dict[str, Any]:
    cache.publish(clock.now, force=True)
    found = read_media_stats(data_dir)
    assert found is not None
    return found


def row(data_dir: Path, image_ref: MediaRef) -> tuple[Any, ...] | None:
    connection = sqlite3.connect(data_dir / "media" / "index.db")
    try:
        return connection.execute(
            "SELECT tail, bytes, etag, fetched_at, checked_at, viewed_at FROM files WHERE key = ?",
            (cache_key(image_ref),),
        ).fetchone()
    finally:
        connection.close()


def temporary_files(data_dir: Path) -> list[Path]:
    return list((data_dir / "media" / "files").rglob("*.tmp"))


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# -- what the API process reads ------------------------------------------------------------------


@pytest.mark.unit
def test_cached_file_is_under_the_keys_first_two_characters(tmp_path: Path) -> None:
    key = cache_key(ref())
    assert cached_file(tmp_path, ref()) == tmp_path / "media" / "files" / key[:2] / key


def _plant(data_dir: Path, body: bytes) -> Path:
    path = cached_file(data_dir, ref())
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    return path


@pytest.mark.unit
def test_read_cached_returns_the_bytes_of_the_copy(tmp_path: Path) -> None:
    _plant(tmp_path, BODY)
    assert read_cached(tmp_path, ref()) == BODY


@pytest.mark.unit
def test_read_cached_copy_with_a_second_hard_link_is_none(tmp_path: Path) -> None:
    path = _plant(tmp_path, BODY)
    os.link(path, tmp_path / "other-name")
    assert read_cached(tmp_path, ref()) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("other", "expected"), [(0, BODY), (1, None)], ids=["same owner", "another owner"]
)
def test_read_cached_copy_is_served_only_when_the_media_directorys_owner_owns_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: int, expected: bytes | None
) -> None:
    # A hard link keeps its target's owner. A test cannot chown, so the directory's is faked.
    _plant(tmp_path, BODY)
    media = (tmp_path / "media").stat().st_ino
    fstat = os.fstat

    def reported(descriptor: int) -> os.stat_result:
        status = fstat(descriptor)
        if status.st_ino != media:
            return status
        values = list(status)
        values[stat.ST_UID] += other
        return os.stat_result(values)

    monkeypatch.setattr(mediacache.os, "fstat", reported)
    assert read_cached(tmp_path, ref()) == expected


@pytest.mark.unit
@pytest.mark.parametrize("made", [".", "media", "media/files"])
def test_read_cached_absent_copy_is_none(tmp_path: Path, made: str) -> None:
    (tmp_path / made).mkdir(parents=True, exist_ok=True)
    assert read_cached(tmp_path, ref()) is None


@pytest.mark.unit
@pytest.mark.parametrize("up", [0, 1, 2], ids=["file", "two-character directory", "files"])
def test_read_cached_symlink_at_any_level_is_none(tmp_path: Path, up: int) -> None:
    path = cached_file(tmp_path, ref())
    link = (path, path.parent, path.parent.parent)[up]
    # The target has the layout and the names of the real thing, so only the link is wrong.
    target = tmp_path / "elsewhere" / link.name
    real = target / path.relative_to(link)
    real.parent.mkdir(parents=True)
    real.write_bytes(b"another file the API can read")
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    assert path.read_bytes() == b"another file the API can read"
    assert read_cached(tmp_path, ref()) is None


@pytest.mark.unit
@pytest.mark.parametrize("plant", [Path.mkdir, os.mkfifo, Path.touch])
def test_read_cached_directory_pipe_or_empty_file_is_none(
    tmp_path: Path, plant: Callable[[Path], None]
) -> None:
    path = cached_file(tmp_path, ref())
    path.parent.mkdir(parents=True)
    plant(path)
    assert read_cached(tmp_path, ref()) is None


@pytest.mark.unit
@pytest.mark.parametrize(("extra", "served"), [(0, True), (1, False)])
def test_read_cached_copy_over_the_cap_is_none(tmp_path: Path, extra: int, served: bool) -> None:
    with _plant(tmp_path, b"").open("r+b") as handle:
        handle.truncate(mediacache.MAX_BODY_BYTES + extra)  # sparse: no 20 MiB is written
    assert (read_cached(tmp_path, ref()) is not None) is served


@pytest.mark.unit
def test_read_cached_copy_that_changes_while_it_is_read_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _plant(tmp_path, b"12345")
    fstat = os.fstat

    def then_grow(descriptor: int) -> os.stat_result:
        status = fstat(descriptor)
        with path.open("ab") as handle:
            handle.write(b"6")
        return status

    monkeypatch.setattr(mediacache.os, "fstat", then_grow)
    assert read_cached(tmp_path, ref()) is None


@pytest.mark.unit
def test_read_cached_ref_without_a_content_type_does_not_touch_the_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("nothing is opened for an image that is never stored")

    with monkeypatch.context() as patch:
        patch.setattr(mediacache.os, "open", refuse)
        assert read_cached(tmp_path, ref("upload/commons/a/a9/Example.svg")) is None


@pytest.mark.unit
def test_read_cached_leaves_no_descriptor_open(tmp_path: Path) -> None:
    def descriptors() -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    before = descriptors()
    assert read_cached(tmp_path, ref()) is None  # no media/
    path = _plant(tmp_path, BODY)
    assert read_cached(tmp_path, ref()) == BODY
    path.write_bytes(b"")
    assert read_cached(tmp_path, ref()) is None  # refused after every level was opened
    path.unlink()
    assert read_cached(tmp_path, ref()) is None  # the last open fails
    assert descriptors() == before


def _valid_stats() -> dict[str, Any]:
    numbers = dict.fromkeys(mediacache._STATS_NUMBERS, 3)
    texts = dict.fromkeys(mediacache._STATS_TEXTS, None)
    return {"state": "running", **numbers, **texts}


def _write_stats(data_dir: Path, text: str) -> None:
    (data_dir / "media").mkdir()
    (data_dir / "media" / "stats.json").write_text(text, encoding="utf-8")


@pytest.mark.unit
def test_read_media_stats_missing_file_is_none(tmp_path: Path) -> None:
    assert read_media_stats(tmp_path) is None


@pytest.mark.unit
def test_read_media_stats_valid_file_is_returned_without_unknown_fields(tmp_path: Path) -> None:
    _write_stats(tmp_path, json.dumps({**_valid_stats(), "surprise": "x"}))
    assert read_media_stats(tmp_path) == _valid_stats()


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "",
        '{"state": "runn',
        "[1, 2]",
        "[" * 8000,
        json.dumps({**_valid_stats(), "state": "sleeping"}),
        json.dumps({**_valid_stats(), "state": ["running"]}),
        json.dumps({**_valid_stats(), "cache_bytes": "3"}),
        json.dumps({**_valid_stats(), "cache_bytes": True}),
        json.dumps({**_valid_stats(), "failures": -1}),
        json.dumps({**_valid_stats(), "reason": 4}),
        json.dumps({**_valid_stats(), "padding": "x" * 20_000}),
    ],
)
def test_read_media_stats_torn_or_malformed_file_is_none(tmp_path: Path, text: str) -> None:
    _write_stats(tmp_path, text)
    assert read_media_stats(tmp_path) is None


@pytest.mark.unit
@pytest.mark.parametrize("name", mediacache._STATS_TEXTS)
def test_read_media_stats_lone_surrogate_in_a_text_is_replaced(tmp_path: Path, name: str) -> None:
    _write_stats(tmp_path, json.dumps({**_valid_stats(), name: "a \ud800 b"}))
    found = read_media_stats(tmp_path)
    assert found is not None
    assert found[name] == "a ? b"


@pytest.mark.unit
def test_read_media_stats_symlink_is_not_followed(tmp_path: Path) -> None:
    (tmp_path / "media").mkdir()
    (tmp_path / "elsewhere").write_text(json.dumps(_valid_stats()), encoding="utf-8")
    (tmp_path / "media" / "stats.json").symlink_to(tmp_path / "elsewhere")
    assert read_media_stats(tmp_path) is None


@pytest.mark.unit
def test_read_media_stats_pipe_does_not_block(tmp_path: Path) -> None:
    (tmp_path / "media").mkdir()
    os.mkfifo(tmp_path / "media" / "stats.json")
    assert read_media_stats(tmp_path) is None


# -- the notifier --------------------------------------------------------------------------------


@pytest.fixture
def receiver(config: MirrorConfig) -> Iterator[socket.socket]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(os.fspath(config.media_socket))
        server.setblocking(False)
        yield server


@pytest.fixture
def notifier(config: MirrorConfig) -> Iterator[MediaNotifier]:
    made = MediaNotifier(config.media_socket)
    yield made
    made.close()


def _send_each(notifier: MediaNotifier, image_ref: MediaRef) -> None:
    notifier.wanted(image_ref)
    notifier.served(image_ref)
    notifier.article()
    notifier.refresh(image_ref)
    notifier.recheck_all()


@pytest.mark.contract
def test_notifier_sends_one_datagram_for_each_message(
    receiver: socket.socket, notifier: MediaNotifier
) -> None:
    _send_each(notifier, ref())
    received = [receiver.recv(4096) for _ in range(5)]
    tail = THUMB.encode("ascii")
    assert received == [b"W " + tail, b"H " + tail, b"A", b"R " + tail, b"C"]
    assert notifier.dropped == 0
    with pytest.raises(BlockingIOError):
        receiver.recv(4096)


@pytest.mark.contract
def test_notifier_without_a_socket_file_counts_each_message_as_dropped(
    notifier: MediaNotifier,
) -> None:
    _send_each(notifier, ref())
    assert notifier.dropped == 5


@pytest.mark.contract
def test_notifier_socket_file_nobody_listens_on_counts_each_message_as_dropped(
    config: MirrorConfig, notifier: MediaNotifier
) -> None:
    # What a killed fetcher leaves behind, in a directory that is kept across its restarts.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old:
        old.bind("n.sock")
    assert config.media_socket.is_socket()
    _send_each(notifier, ref())
    assert notifier.dropped == 5


@pytest.mark.contract
def test_notifier_receiver_that_is_not_reading_drops_instead_of_blocking(
    receiver: socket.socket, notifier: MediaNotifier
) -> None:
    for _ in range(100_000):
        notifier.wanted(ref())
        if notifier.dropped:
            break
    assert notifier.dropped == 1
    notifier.article()
    assert notifier.dropped == 2


@pytest.mark.contract
def test_notifier_refresh_says_whether_the_message_was_sent(
    receiver: socket.socket, notifier: MediaNotifier
) -> None:
    assert notifier.refresh(ref()) is True
    notifier.close()
    assert notifier.refresh(ref()) is False


@pytest.mark.contract
def test_notifier_after_close_drops_without_raising(config: MirrorConfig) -> None:
    notifier = MediaNotifier(config.media_socket)
    notifier.close()
    notifier.article()
    assert notifier.dropped == 1


@pytest.mark.contract
def test_notifier_line_over_the_limit_is_not_sent(
    receiver: socket.socket, notifier: MediaNotifier
) -> None:
    notifier.wanted(named("é" * 230 + ".jpg"))
    assert notifier.dropped == 1
    with pytest.raises(BlockingIOError):
        receiver.recv(4096)


@pytest.mark.contract
def test_notifier_longest_mediawiki_name_fits_the_line(
    receiver: socket.socket, notifier: MediaNotifier
) -> None:
    name = "é" * 118 + ".jpg"  # 240 bytes, MediaWiki's title cap
    longest = ref(f"upload/commons/thumb/a/a9/{name}/lossy-page1-250px-{name}.jpg")
    notifier.wanted(longest)
    assert len(receiver.recv(4096)) <= MAX_DATAGRAM_BYTES
    assert notifier.dropped == 0


@pytest.mark.contract
def test_notifier_counts_drops_from_many_threads(notifier: MediaNotifier) -> None:
    def send() -> None:
        for _ in range(200):
            notifier.article()

    threads = [threading.Thread(target=send) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert notifier.dropped == 1600


# -- datagrams -----------------------------------------------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize(
    "message",
    [
        b"",
        b"W",
        b"W ",
        b"w " + THUMB.encode(),
        b"X " + THUMB.encode(),
        b"A x",
        b"C " + THUMB.encode(),
        b"W ../../etc/passwd",
        b"H /etc/passwd",
        b"R thumb/commons/%2E%2E/%2E%2E/passwd",
        b"W thumb/commons/thumb/a/a9/Example.jpg/220px-Example.jpg",
        b"W evil/commons/a/a9/Example.jpg",
        "W thumb/commons/a/a9/é.jpg".encode(),
        b"\xff\xfe",
        line("W", named("é" * 230 + ".jpg")),
    ],
)
def test_handle_hostile_datagram_is_counted_and_dropped(
    cache: MediaCache,
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    message: bytes,
) -> None:
    cache.handle(message, clock.now)
    assert run_due(cache, clock) is None
    found = stats(cache, clock, tmp_path)
    assert (found["rejected"], found["queue_length"], wikimedia.requests) == (1, 0, [])


@pytest.mark.contract
def test_handle_counts_articles_and_images_shown(
    cache: MediaCache, clock: Clock, tmp_path: Path
) -> None:
    cache.handle(b"A", clock.now)
    cache.handle(line("W", ref()), clock.now)
    cache.handle(line("H", named("B.jpg")), clock.now)
    found = stats(cache, clock, tmp_path)
    assert (found["articles_viewed"], found["images_remote"], found["images_local"]) == (1, 1, 1)


@pytest.mark.contract
def test_handle_ref_without_a_content_type_is_only_counted(
    cache: MediaCache, clock: Clock, tmp_path: Path
) -> None:
    cache.handle(line("W", ref("upload/commons/a/a9/Example.svg")), clock.now)
    found = stats(cache, clock, tmp_path)
    assert (found["images_remote"], found["queue_length"], found["rejected"]) == (1, 0, 0)


@pytest.mark.contract
def test_handle_same_image_twice_queues_one_job(
    cache: MediaCache, clock: Clock, tmp_path: Path
) -> None:
    for _ in range(3):
        cache.handle(line("W", ref()), clock.now)
    assert stats(cache, clock, tmp_path)["queue_length"] == 1


@pytest.mark.contract
def test_handle_full_queue_drops_new_work_and_counts_it(
    cache: MediaCache, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mediacache.MAX_PENDING == 5000
    monkeypatch.setattr(mediacache, "MAX_PENDING", 2)
    for name in ("A.jpg", "B.jpg", "C.jpg"):
        cache.handle(line("W", named(name)), clock.now)
    found = stats(cache, clock, tmp_path)
    assert (found["queue_length"], found["queue_dropped"]) == (2, 1)


# -- a fetch -------------------------------------------------------------------------------------


@pytest.mark.contract
def test_perform_stores_the_body_its_etag_and_the_times(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    cache.handle(line("W", ref()), clock.now)
    run_due(cache, clock)
    assert read_cached(tmp_path, ref()) == BODY
    assert row(tmp_path, ref()) == (THUMB, len(BODY), ETAG, START, START, START)
    found = stats(cache, clock, tmp_path)
    assert (found["downloaded_files"], found["downloaded_bytes"]) == (1, len(BODY))
    assert (found["cache_files"], found["cache_bytes"]) == (1, len(BODY))
    assert temporary_files(tmp_path) == []


@pytest.mark.contract
def test_perform_requests_exactly_the_upstream_url_with_the_policy_user_agent(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia
) -> None:
    odd = named("Ünï (1) '&=x!.jpg")
    fetch(cache, clock, odd)
    (request,) = wikimedia.requests
    assert request.method == "GET"
    assert str(request.url) == upstream_url(odd)
    assert re.fullmatch(
        r"sfn-wiki-mirror/[0-9][0-9A-Za-z.+-]* \(ops@example\.org\) python-httpx/[0-9.]+",
        request.headers["user-agent"],
    )
    assert request.headers["accept-encoding"] == "identity"
    assert "if-none-match" not in request.headers


@pytest.mark.contract
def test_client_ignores_the_environment_follows_no_redirect_and_times_out(
    config: MirrorConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://192.0.2.1:3128")
    # Built as in production, with a real transport; nothing is sent.
    with contextlib.closing(MediaCache(config)) as cache:
        client = cache._client
        assert client is not None
        assert (client.trust_env, client.follow_redirects) == (False, False)
        assert client._mounts == {}
        assert client.timeout == httpx.Timeout(30.0, connect=10.0)


@pytest.mark.contract
def test_perform_sends_no_cookie_back(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia
) -> None:
    reply = image()
    reply.headers["set-cookie"] = "who=me; Domain=wikimedia.org; Path=/"
    wikimedia.replies.append(reply)
    fetch(cache, clock, ref())
    fetch(cache, clock, named("B.jpg"))
    assert "cookie" not in wikimedia.requests[1].headers


@pytest.mark.contract
def test_perform_files_under_umask_0027_are_readable_by_the_group_only(
    umask_0027: None,
    make_cache: Callable[..., MediaCache],
    clock: Clock,
    tmp_path: Path,
) -> None:
    cache = make_cache()
    fetch(cache, clock, ref())
    cache.publish(clock.now, force=True)
    assert mode(cached_file(tmp_path, ref())) == 0o640
    assert mode(tmp_path / "media" / "stats.json") == 0o640
    assert mode(cached_file(tmp_path, ref()).parent) == 0o750
    assert mode(tmp_path / "media" / "index.db") == 0o600


@pytest.mark.contract
@pytest.mark.parametrize("code", [404, 410])
def test_perform_gone_on_a_first_fetch_leaves_the_image_alone_for_a_week(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path, code: int
) -> None:
    wikimedia.replies.append(status(code))
    fetch(cache, clock, ref())
    assert not cached_file(tmp_path, ref()).exists()
    clock.now = START + 7 * DAY - 1
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is None
    clock.now = START + 7 * DAY + 1
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is not None
    assert stats(cache, clock, tmp_path)["removed_upstream"] == 0


@pytest.mark.contract
@pytest.mark.parametrize(
    "reply",
    [
        lambda: image(kind="text/html; charset=utf-8"),
        lambda: image(kind="image/png"),
        lambda: status(301, location="https://example.org/a.jpg"),
        lambda: status(302, location="https://thumb.wikimedia.org/b.jpg"),
        lambda: status(304),
        lambda: httpx.Response(
            200,
            headers={"content-type": "image/jpeg", "content-encoding": "gzip"},
            content=iter([b"x"]),
        ),
    ],
)
def test_perform_wrong_reply_is_failed_for_good_and_not_followed(
    cache: MediaCache,
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    reply: Callable[[], httpx.Response],
) -> None:
    wikimedia.replies.append(reply)
    fetch(cache, clock, ref())
    run_for(cache, clock, 5, step=3600)
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is None
    assert len(wikimedia.requests) == 1
    assert not cached_file(tmp_path, ref()).exists()
    assert stats(cache, clock, tmp_path)["failures"] == 1


@pytest.mark.contract
def test_perform_content_type_is_compared_without_parameters_or_case(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    wikimedia.replies.append(image(kind="IMAGE/JPEG; x=y"))
    fetch(cache, clock, ref())
    assert cached_file(tmp_path, ref()).exists()


@pytest.mark.contract
def test_perform_body_over_the_cap_is_abandoned_and_failed_for_good(
    cache: MediaCache,
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert mediacache.MAX_BODY_BYTES == 20 * 1024 * 1024
    monkeypatch.setattr(mediacache, "MAX_BODY_BYTES", 10)
    wikimedia.replies.append(image(b"x" * 11))
    fetch(cache, clock, ref())
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is None
    assert not cached_file(tmp_path, ref()).exists()
    assert temporary_files(tmp_path) == []


@pytest.mark.contract
@pytest.mark.parametrize(
    "reply",
    [
        lambda: status(500),
        lambda: status(400),
        lambda: status(403),
        lambda: image(b""),
    ],
)
def test_perform_other_status_backs_off_then_gives_up_for_a_day(
    cache: MediaCache,
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    reply: Callable[[], httpx.Response],
) -> None:
    wikimedia.replies.extend([reply] * 5)
    cache.handle(line("W", ref()), clock.now)
    for backoff in (60, 120, 240, 480):
        assert run_due(cache, clock) is not None
        assert cache.next_job(clock.now + backoff - 1) is None
        clock.now += backoff
    assert run_due(cache, clock) is not None
    clock.now += 3600
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is None
    assert (len(wikimedia.requests), stats(cache, clock, tmp_path)["failures"]) == (5, 5)
    clock.now += DAY
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is not None


@pytest.mark.contract
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectTimeout("t"),
        httpx.ReadTimeout("t"),
        httpx.ConnectError("refused"),
        httpx.RemoteProtocolError("cut off"),
    ],
)
def test_perform_timeout_or_connection_error_puts_the_job_back(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path, error: Exception
) -> None:
    wikimedia.replies.append(error)
    cache.handle(line("W", ref()), clock.now)
    run_due(cache, clock)
    assert cache.next_job(clock.now + 59) is None
    clock.now += 60
    assert run_due(cache, clock) is not None
    assert cached_file(tmp_path, ref()).exists()


@pytest.mark.contract
def test_perform_body_slower_than_the_deadline_is_abandoned(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    def dripping() -> Iterator[bytes]:
        yield b"a"
        clock.now += FETCH_DEADLINE_SECONDS + 1
        yield b"b"

    wikimedia.replies.append(
        httpx.Response(200, headers={"content-type": "image/jpeg"}, content=dripping())
    )
    cache.handle(line("W", ref()), clock.now)
    run_due(cache, clock)
    assert not cached_file(tmp_path, ref()).exists()
    assert temporary_files(tmp_path) == []
    assert stats(cache, clock, tmp_path)["failures"] == 1


def _expires_in_the_body() -> httpx.Response:
    """A reply whose wall-clock bound passes after part of the body has arrived."""

    def body() -> Iterator[bytes]:
        yield b"partial"
        raise mediacache._Overdue

    return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=body())


@pytest.mark.contract
@pytest.mark.parametrize(
    "expiry", [mediacache._Overdue(), _expires_in_the_body], ids=["headers", "body"]
)
def test_perform_request_over_the_wall_clock_bound_backs_off_and_leaves_no_partial_file(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path, expiry: Any
) -> None:
    wikimedia.replies.append(expiry)
    cache.handle(line("W", ref()), clock.now)
    run_due(cache, clock)
    assert not cached_file(tmp_path, ref()).exists()
    assert temporary_files(tmp_path) == []
    assert stats(cache, clock, tmp_path)["failures"] == 1
    assert cache.next_job(clock.now + 59) is None
    clock.now += 60
    assert run_due(cache, clock) is not None
    assert cached_file(tmp_path, ref()).exists()


@pytest.mark.contract
def test_perform_request_runs_inside_the_guard_from_the_headers_to_the_last_byte(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock
) -> None:
    order: list[str] = []

    @contextlib.contextmanager
    def guard() -> Iterator[None]:
        order.append("armed")
        yield
        order.append("disarmed")

    def body() -> Iterator[bytes]:
        order.append("body")
        yield BODY

    def reply() -> httpx.Response:
        order.append("headers")
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=body())

    wikimedia.replies.append(reply)
    transport = httpx.MockTransport(wikimedia)
    made = MediaCache(config, transport=transport, clock=clock, guard=guard)
    with contextlib.closing(made) as cache:
        fetch(cache, clock, ref())
    assert order == ["armed", "headers", "body", "disarmed"]


@pytest.mark.unit
def test_deadline_alarm_arms_the_timer_for_the_block_and_disarms_it_after() -> None:
    before = signal.getsignal(signal.SIGALRM)
    with mediacache._deadline_alarm():
        remaining, repeat = signal.getitimer(signal.ITIMER_REAL)
    assert 0 < remaining <= FETCH_DEADLINE_SECONDS
    assert repeat == 0
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) is before


@pytest.mark.unit
@pytest.mark.parametrize(
    ("end", "raised"),
    [
        (lambda: signal.raise_signal(signal.SIGALRM), mediacache._Overdue),
        (lambda: int("not a number"), ValueError),
    ],
    ids=["expiry", "another error"],
)
def test_deadline_alarm_block_that_raises_leaves_no_timer_and_restores_the_handler(
    end: Callable[[], object], raised: type[BaseException]
) -> None:
    before = signal.getsignal(signal.SIGALRM)
    with pytest.raises(raised), mediacache._deadline_alarm():
        end()
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) is before


@pytest.mark.unit
def test_deadline_alarm_off_the_main_thread_arms_nothing() -> None:
    seen: list[tuple[float, float]] = []

    def use() -> None:
        with mediacache._deadline_alarm():
            seen.append(signal.getitimer(signal.ITIMER_REAL))

    thread = threading.Thread(target=use)
    thread.start()
    thread.join(timeout=10)
    assert seen == [(0.0, 0.0)]


@pytest.mark.contract
def test_perform_unexpected_error_is_counted_logged_by_class_and_does_not_escape(
    cache: MediaCache,
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    wikimedia.replies.append(RuntimeError("private detail"))
    fetch(cache, clock, ref())
    assert "RuntimeError" in caplog.text
    assert "private detail" not in caplog.text
    fetch(cache, clock, named("B.jpg"))
    found = stats(cache, clock, tmp_path)
    assert (found["failures"], found["downloaded_files"]) == (1, 1)
    assert temporary_files(tmp_path) == []


@pytest.mark.contract
@pytest.mark.parametrize("unusable", ["é", "x" * 201])
def test_perform_etag_that_cannot_be_sent_back_is_not_kept(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path, unusable: str
) -> None:
    headers = [(b"content-type", b"image/jpeg"), (b"etag", unusable.encode("utf-8"))]
    wikimedia.replies.append(httpx.Response(200, headers=headers, content=BODY))
    fetch(cache, clock, ref())
    found = row(tmp_path, ref())
    assert found is not None
    assert found[2] is None


# -- the pace and the pause ----------------------------------------------------------------------


@pytest.mark.contract
def test_next_job_leaves_one_second_between_the_starts_of_two_requests(
    cache: MediaCache, clock: Clock
) -> None:
    assert mediacache.MIN_REQUEST_INTERVAL_SECONDS == 1.0
    cache.handle(line("W", named("A.jpg")), clock.now)
    cache.handle(line("W", named("B.jpg")), clock.now)
    run_due(cache, clock)
    assert cache.next_job(clock.now + 0.999) is None
    assert cache.delay(clock.now + 0.25) == 0.75
    assert cache.next_job(clock.now + 1.0) is not None


@pytest.mark.contract
def test_next_job_after_a_large_body_keeps_to_the_bandwidth_limit(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mediacache.MAX_BYTES_PER_SECOND == 25_000_000 / 8
    monkeypatch.setattr(mediacache, "MAX_BYTES_PER_SECOND", 10)
    wikimedia.replies.append(image(b"x" * 50))
    cache.handle(line("W", named("A.jpg")), clock.now)
    cache.handle(line("W", named("B.jpg")), clock.now)
    run_due(cache, clock)
    assert cache.next_job(clock.now + 4.9) is None
    assert cache.next_job(clock.now + 5.0) is not None


@pytest.mark.contract
@pytest.mark.parametrize("code", [429, 503])
@pytest.mark.parametrize(
    ("retry_after", "pause"),
    [
        ("120", 120),
        ("0", 60),
        ("86400", 3600),
        ("9" * 400, 3600),
        (None, 300),
        ("soon", 300),
        ("-5", 300),
        (format_datetime(datetime.fromtimestamp(START + 600, UTC), usegmt=True), 600),
    ],
)
def test_perform_throttled_pauses_every_request_and_keeps_the_job(
    cache: MediaCache,
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    code: int,
    retry_after: str | None,
    pause: int,
) -> None:
    headers = {} if retry_after is None else {"retry_after": retry_after}
    wikimedia.replies.append(status(code, **headers))
    cache.handle(line("W", ref()), clock.now)
    run_due(cache, clock)
    cache.handle(line("W", named("B.jpg")), clock.now)
    found = stats(cache, clock, tmp_path)
    assert (found["state"], found["queue_length"], found["failures"]) == ("paused", 2, 0)
    assert found["last_throttle_at"] == "2027-01-15T08:00:00Z"
    assert found["paused_until"] == datetime.fromtimestamp(START + pause, UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert cache.next_job(START + pause - 1) is None
    assert len(wikimedia.requests) == 1
    clock.now = START + pause
    run_for(cache, clock, 3)
    assert len(wikimedia.requests) == 3
    assert cached_file(tmp_path, ref()).exists()
    assert stats(cache, clock, tmp_path)["state"] == "running"


@pytest.mark.contract
def test_perform_image_that_is_always_throttled_is_dropped_after_a_bound(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    wikimedia.replies.extend([status(503, retry_after="60") for _ in range(30)])
    cache.handle(line("W", ref()), clock.now)
    run_for(cache, clock, 30, step=60)
    assert len(wikimedia.requests) == MAX_THROTTLES
    assert stats(cache, clock, tmp_path)["queue_length"] == 0


@pytest.mark.contract
def test_restart_does_not_cut_a_pause_short(
    make_cache: Callable[..., MediaCache], clock: Clock, wikimedia: Wikimedia
) -> None:
    first = make_cache()
    wikimedia.replies.append(status(429, retry_after="600"))
    first.handle(line("W", ref()), clock.now)
    run_due(first, clock)
    first.close()
    second = make_cache()
    second.handle(line("W", ref()), clock.now)
    assert second.next_job(START + 599) is None
    assert second.next_job(START + 600) is not None


@pytest.mark.contract
def test_next_job_clock_set_back_does_not_stretch_a_pause_past_an_hour(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia
) -> None:
    wikimedia.replies.append(status(429, retry_after="3600"))
    cache.handle(line("W", ref()), clock.now)
    run_due(cache, clock)
    clock.now -= 30 * DAY
    assert cache.next_job(clock.now) is None
    assert cache.next_job(clock.now + 3600) is not None


# -- re-checks -----------------------------------------------------------------------------------


@pytest.mark.contract
def test_handle_served_copy_updates_viewed_at_and_is_not_checked_while_fresh(
    cache: MediaCache, clock: Clock, tmp_path: Path
) -> None:
    fetch(cache, clock, ref())
    clock.now = START + CHECK_AFTER_SECONDS
    cache.handle(line("H", ref()), clock.now)
    assert run_due(cache, clock) is None
    found = row(tmp_path, ref())
    assert found is not None
    assert found[5] == clock.now


@pytest.mark.contract
def test_recheck_of_an_old_copy_answered_304_only_moves_checked_at(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    fetch(cache, clock, ref())
    clock.now = START + 31 * DAY
    wikimedia.replies.append(status(304))
    cache.handle(line("H", ref()), clock.now)
    run_due(cache, clock)
    assert wikimedia.requests[1].headers["if-none-match"] == ETAG
    assert row(tmp_path, ref()) == (THUMB, len(BODY), ETAG, START, clock.now, clock.now)
    found = stats(cache, clock, tmp_path)
    assert (found["rechecked"], found["updated"], found["downloaded_files"]) == (1, 0, 1)


@pytest.mark.contract
def test_recheck_answered_200_replaces_the_copy(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    fetch(cache, clock, ref())
    clock.now = START + 31 * DAY
    wikimedia.replies.append(image(b"a newer and longer image", etag="newer"))
    cache.handle(line("H", ref()), clock.now)
    run_due(cache, clock)
    assert cached_file(tmp_path, ref()).read_bytes() == b"a newer and longer image"
    assert row(tmp_path, ref()) == (THUMB, 24, "newer", clock.now, clock.now, clock.now)
    found = stats(cache, clock, tmp_path)
    assert (found["rechecked"], found["updated"], found["downloaded_files"]) == (1, 1, 2)
    assert (found["cache_files"], found["cache_bytes"]) == (1, 24)


@pytest.mark.contract
@pytest.mark.parametrize("code", [404, 410])
def test_recheck_answered_gone_deletes_the_copy_and_its_row(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path, code: int
) -> None:
    fetch(cache, clock, ref())
    wikimedia.replies.append(status(code))
    cache.handle(line("R", ref()), clock.now)
    run_due(cache, clock)
    assert not cached_file(tmp_path, ref()).exists()
    assert row(tmp_path, ref()) is None
    found = stats(cache, clock, tmp_path)
    assert (found["removed_upstream"], found["cache_files"], found["cache_bytes"]) == (1, 0, 0)


@pytest.mark.contract
def test_recheck_answered_with_a_wrong_type_keeps_the_copy_and_waits_a_week(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    fetch(cache, clock, ref())
    clock.now = START + 31 * DAY
    wikimedia.replies.append(image(kind="text/html"))
    cache.handle(line("H", ref()), clock.now)
    run_due(cache, clock)
    clock.now += 10
    cache.handle(line("H", ref()), clock.now)
    assert run_due(cache, clock) is None
    assert cached_file(tmp_path, ref()).read_bytes() == BODY


@pytest.mark.contract
def test_refresh_checks_a_fresh_copy_ahead_of_the_queue(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia
) -> None:
    fetch(cache, clock, ref())
    cache.handle(line("W", named("B.jpg")), clock.now)
    cache.handle(line("R", ref()), clock.now)
    job = run_due(cache, clock)
    assert job is not None
    assert (job.ref, job.recheck) == (ref(), True)
    assert wikimedia.requests[1].headers["if-none-match"] == ETAG


@pytest.mark.contract
def test_refresh_of_an_image_left_alone_tries_it_once_and_leaves_it_alone_again(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia
) -> None:
    wikimedia.replies += [status(404), status(500)]
    fetch(cache, clock, ref())
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is None  # a view does not try it
    cache.handle(line("R", ref()), clock.now)
    assert run_due(cache, clock) is not None
    cache.handle(line("W", ref()), clock.now)
    clock.now += 2 * mediacache.MAX_BACKOFF_SECONDS
    assert run_due(cache, clock) is None  # one attempt: no back-off, no retry
    assert len(wikimedia.requests) == 2


@pytest.mark.contract
def test_refresh_that_fetches_an_image_left_alone_ends_its_being_left_alone(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    wikimedia.replies.append(status(404))
    fetch(cache, clock, ref())
    cache.handle(line("R", ref()), clock.now)
    assert run_due(cache, clock) is not None
    cached_file(tmp_path, ref()).unlink()  # gone again, as after eviction
    clock.now += 10
    cache.handle(line("W", ref()), clock.now)
    assert run_due(cache, clock) is not None


@pytest.mark.contract
def test_recheck_of_a_copy_evicted_since_it_was_queued_sends_nothing(
    make_cache: Callable[..., MediaCache],
    clock: Clock,
    wikimedia: Wikimedia,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mediacache, "_BYTES_PER_GB", len(BODY) + 1)
    cache = make_cache(media_cache_gb=1)
    fetch(cache, clock, ref())
    clock.now = START + 31 * DAY
    cache.handle(line("W", named("B.jpg")), clock.now)
    cache.handle(line("H", ref()), clock.now)
    clock.now += 1
    run_for(cache, clock, 3, step=2)
    assert len(wikimedia.requests) == 2


@pytest.mark.contract
def test_recheck_all_takes_each_copy_once_at_the_normal_pace(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    for name in ("A.jpg", "B.jpg", "C.jpg"):
        fetch(cache, clock, named(name))
    wikimedia.replies.extend([status(304) for _ in range(3)])
    cache.handle(b"C", clock.now)
    assert run_due(cache, clock) is not None
    assert cache.next_job(clock.now + 0.5) is None
    clock.now += 1
    run_for(cache, clock, 10)
    assert len(wikimedia.requests) == 6
    assert len({str(request.url) for request in wikimedia.requests[3:]}) == 3
    assert all("if-none-match" in request.headers for request in wikimedia.requests[3:])
    assert stats(cache, clock, tmp_path)["rechecked"] == 3
    assert cache.delay(clock.now) == 1.0


@pytest.mark.contract
def test_recheck_all_with_a_failing_server_stops_at_the_bounds(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia
) -> None:
    fetch(cache, clock, named("A.jpg"))
    fetch(cache, clock, named("B.jpg"))
    wikimedia.replies.extend([status(500) for _ in range(100)])
    cache.handle(b"C", clock.now)
    run_for(cache, clock, 100, step=600)
    assert len(wikimedia.requests) == 2 + 2 * mediacache.MAX_ATTEMPTS


@pytest.mark.contract
def test_recheck_all_continues_after_a_restart(
    make_cache: Callable[..., MediaCache], clock: Clock, wikimedia: Wikimedia
) -> None:
    first = make_cache()
    fetch(first, clock, named("A.jpg"))
    fetch(first, clock, named("B.jpg"))
    first.handle(b"C", clock.now)
    run_due(first, clock)
    first.close()
    clock.now += 10
    second = make_cache()
    run_for(second, clock, 5)
    assert len(wikimedia.requests) == 4
    assert len({str(request.url) for request in wikimedia.requests[2:]}) == 2


@pytest.mark.contract
def test_handle_copy_whose_file_is_missing_is_fetched_again(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    fetch(cache, clock, ref())
    cached_file(tmp_path, ref()).unlink()
    cache.handle(line("H", ref()), clock.now)
    job = run_due(cache, clock)
    assert job is not None
    assert not job.recheck
    assert "if-none-match" not in wikimedia.requests[1].headers
    assert stats(cache, clock, tmp_path)["cache_files"] == 1


# -- the cap -------------------------------------------------------------------------------------


@pytest.fixture
def small_cache(
    make_cache: Callable[..., MediaCache], monkeypatch: pytest.MonkeyPatch
) -> MediaCache:
    monkeypatch.setattr(mediacache, "_BYTES_PER_GB", 1000)
    return make_cache(media_cache_gb=1)


@pytest.mark.contract
def test_evict_deletes_the_copies_viewed_longest_ago(
    small_cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    wikimedia.replies.extend([image(b"x" * 300) for _ in range(4)])
    for name in ("A.jpg", "B.jpg", "C.jpg"):
        fetch(small_cache, clock, named(name))
    small_cache.handle(line("H", named("A.jpg")), clock.now)
    fetch(small_cache, clock, named("D.jpg"))
    kept = {name: cached_file(tmp_path, named(f"{name}.jpg")).exists() for name in "ABCD"}
    assert kept == {"A": True, "B": False, "C": True, "D": True}
    assert row(tmp_path, named("B.jpg")) is None


@pytest.mark.contract
def test_evict_goes_down_to_95_percent_of_the_cap(
    small_cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    wikimedia.replies.extend([image(b"x" * 100) for _ in range(11)])
    for number in range(10):
        fetch(small_cache, clock, named(f"{number}.jpg"))
    assert stats(small_cache, clock, tmp_path)["evicted"] == 0
    fetch(small_cache, clock, named("10.jpg"))
    found = stats(small_cache, clock, tmp_path)
    assert (found["evicted"], found["cache_files"], found["cache_bytes"]) == (2, 9, 900)
    assert found["cap_bytes"] == 1000


@pytest.mark.contract
def test_reconcile_applies_a_cap_that_was_lowered(
    make_cache: Callable[..., MediaCache],
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = make_cache()
    fetch(first, clock, named("A.jpg"))
    fetch(first, clock, named("B.jpg"))
    first.close()
    monkeypatch.setattr(mediacache, "_BYTES_PER_GB", len(BODY) + 2)
    second = make_cache(media_cache_gb=1)
    second.reconcile(clock.now)
    assert not cached_file(tmp_path, named("A.jpg")).exists()
    assert cached_file(tmp_path, named("B.jpg")).exists()


# -- start-up and restarts -----------------------------------------------------------------------


@pytest.mark.contract
def test_reconcile_adopts_orphans_and_deletes_strays(
    make_cache: Callable[..., MediaCache], clock: Clock, tmp_path: Path
) -> None:
    first = make_cache()
    fetch(first, clock, named("kept.jpg"))
    fetch(first, clock, named("lost.jpg"))
    first.close()
    cached_file(tmp_path, named("lost.jpg")).unlink()
    orphan = cached_file(tmp_path, named("orphan.jpg"))
    orphan.parent.mkdir(exist_ok=True)
    orphan.write_bytes(b"12345")
    linked = cached_file(tmp_path, named("linked.jpg"))
    linked.parent.mkdir(exist_ok=True)
    (tmp_path / "secret").write_text("secret", encoding="utf-8")
    linked.symlink_to(tmp_path / "secret")
    strays = [
        orphan.with_name(f".{orphan.name}.tmp"),
        orphan.with_name("not-a-key"),
        tmp_path / "media" / "files" / "stray",
    ]
    for stray in strays:
        stray.write_bytes(b"junk")

    second = make_cache()
    second.reconcile(clock.now)

    assert orphan.exists()
    assert cached_file(tmp_path, named("kept.jpg")).exists()
    assert not linked.is_symlink()
    assert (tmp_path / "secret").exists()
    assert [stray.exists() for stray in strays] == [False, False, False]
    assert row(tmp_path, named("lost.jpg")) is None
    adopted = row(tmp_path, named("orphan.jpg"))
    assert adopted is not None
    assert (adopted[0], adopted[1], adopted[2], adopted[4]) == (None, 5, None, 0)
    assert stats(second, clock, tmp_path)["cache_files"] == 2


@pytest.mark.contract
def test_reconcile_adopted_copy_is_checked_when_next_viewed(
    cache: MediaCache, clock: Clock, wikimedia: Wikimedia, tmp_path: Path
) -> None:
    orphan = cached_file(tmp_path, ref())
    orphan.parent.mkdir()
    orphan.write_bytes(b"12345")
    cache.reconcile(clock.now)
    cache.handle(line("H", ref()), clock.now)
    job = run_due(cache, clock)
    assert job is not None
    assert job.recheck
    assert "if-none-match" not in wikimedia.requests[0].headers
    found = row(tmp_path, ref())
    assert found is not None
    assert (found[0], found[1]) == (THUMB, len(BODY))


@pytest.mark.contract
def test_counters_survive_a_restart(
    make_cache: Callable[..., MediaCache], clock: Clock, tmp_path: Path
) -> None:
    first = make_cache()
    first.handle(b"A", clock.now)
    fetch(first, clock, ref())
    first.close()
    second = make_cache()
    found = stats(second, clock, tmp_path)
    assert (found["articles_viewed"], found["images_remote"], found["downloaded_files"]) == (
        1,
        1,
        1,
    )
    assert (found["cache_files"], found["queue_length"]) == (1, 0)


# -- statistics and privacy ----------------------------------------------------------------------


@pytest.mark.contract
def test_publish_writes_at_most_every_15_seconds_and_only_on_a_change(
    cache: MediaCache, clock: Clock, tmp_path: Path
) -> None:
    def published() -> tuple[int, str]:
        found = read_media_stats(tmp_path)
        assert found is not None
        return found["articles_viewed"], found["updated_at"]

    cache.publish(clock.now)
    assert published() == (0, "2027-01-15T08:00:00Z")
    cache.handle(b"A", clock.now)
    cache.publish(clock.now + 14)
    assert published() == (0, "2027-01-15T08:00:00Z")
    cache.publish(clock.now + 15)
    assert published() == (1, "2027-01-15T08:00:15Z")
    cache.publish(clock.now + 100)
    assert published() == (1, "2027-01-15T08:00:15Z")


@pytest.mark.contract
def test_publish_that_cannot_write_is_logged_and_does_not_raise(
    cache: MediaCache, clock: Clock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "media" / "stats.json").mkdir()
    cache.publish(clock.now)
    assert "statistics could not be written" in caplog.text


@pytest.mark.contract
def test_no_image_name_key_or_contact_reaches_a_log_or_the_statistics(
    make_cache: Callable[..., MediaCache],
    clock: Clock,
    wikimedia: Wikimedia,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(mediacache, "_BYTES_PER_GB", len(BODY) + 1)
    cache = make_cache(media_cache_gb=1)
    cache.reconcile(clock.now)
    wikimedia.replies.extend(
        [
            image(),
            image(),
            status(404),
            status(500),
            httpx.ConnectError(f"cannot reach {upstream_url(named('Zebra.jpg'))}"),
            status(429),
            OSError(2, "gone", str(cached_file(tmp_path, named("Zebra.jpg")))),
            status(302, location=upstream_url(named("Zebra.jpg"))),
        ]
    )
    for number in range(8):
        cache.handle(line("W", named(f"Zebra{number}.jpg")), clock.now)
    cache.handle(b"W Zebra/../etc", clock.now)
    run_for(cache, clock, 40, step=400)
    cache.publish(clock.now, force=True)

    written = (tmp_path / "media" / "stats.json").read_text(encoding="utf-8")
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    assert len(wikimedia.requests) >= 8
    keys = [cache_key(named(f"Zebra{number}.jpg")) for number in range(8)]
    for secret in ("Zebra", "example.org", "wikimedia.org", *keys):
        assert secret not in written
        assert secret not in logged


# -- the process ---------------------------------------------------------------------------------


class Turns:
    """The loop's `wait`: moves the clock, then does the next scripted thing, then stops."""

    def __init__(self, clock: Clock, stop: threading.Event, *steps: Callable[[], None]) -> None:
        self.clock = clock
        self.stop = stop
        self.steps = list(steps)
        self.waited: list[float] = []

    def __call__(self, seconds: float) -> None:
        """One turn of the loop."""
        self.waited.append(seconds)
        self.clock.now += seconds
        if self.steps:
            self.steps.pop(0)()
        else:
            self.stop.set()


def run(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    *steps: Callable[[], None],
) -> int:
    stop = threading.Event()
    return run_media(
        config,
        stop=stop,
        transport=httpx.MockTransport(wikimedia),
        clock=clock,
        wait=Turns(clock, stop, *steps),
    )


@pytest.mark.contract
def test_run_media_without_a_contact_is_off_and_opens_nothing(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("no socket and no client when off")

    monkeypatch.setattr(mediacache.socket, "socket", refuse)
    monkeypatch.setattr(mediacache.httpx, "Client", refuse)
    caplog.set_level(logging.INFO, logger="wiki_mirror.mediacache")
    off = config.model_copy(update={"media_contact": None})

    assert run(off, wikimedia, clock) == 0

    assert not (tmp_path / "n.sock").exists()
    assert wikimedia.requests == []
    found = read_media_stats(tmp_path)
    assert found is not None
    assert found["state"] == "off"
    assert "media_contact" in found["reason"]
    assert len(caplog.records) == 1


@pytest.mark.contract
def test_run_media_saves_an_image_it_is_told_of_and_stops_cleanly(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    tmp_path: Path,
    notifier: MediaNotifier,
) -> None:
    seen: dict[str, int] = {}

    def view() -> None:
        seen["mode"] = mode(tmp_path / "n.sock")
        notifier.wanted(ref())
        notifier.article()

    assert run(config, wikimedia, clock, view) == 0

    assert seen["mode"] == 0o660
    assert cached_file(tmp_path, ref()).read_bytes() == BODY
    assert not (tmp_path / "n.sock").exists()
    found = read_media_stats(tmp_path)
    assert found is not None
    assert (found["downloaded_files"], found["articles_viewed"]) == (1, 1)


STOPPED = ("off", "the image fetcher is not running")


def reported(data_dir: Path) -> tuple[str, str | None]:
    found = read_media_stats(data_dir)
    assert found is not None
    return found["state"], found["reason"]


@pytest.mark.contract
def test_run_media_statistics_say_off_after_a_stop_and_running_after_the_next_start(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock, tmp_path: Path
) -> None:
    seen: list[tuple[str, str | None]] = []

    def look() -> None:
        seen.append(reported(tmp_path))

    assert run(config, wikimedia, clock, look) == 0
    assert reported(tmp_path) == STOPPED
    assert run(config, wikimedia, clock, look) == 0
    assert seen == [("running", None), ("running", None)]
    assert reported(tmp_path) == STOPPED


@pytest.mark.contract
def test_run_media_stopped_while_paused_says_off_and_keeps_the_last_throttle(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    tmp_path: Path,
    notifier: MediaNotifier,
) -> None:
    wikimedia.replies.append(status(429, retry_after="600"))
    assert run(config, wikimedia, clock, lambda: notifier.wanted(ref())) == 0
    found = read_media_stats(tmp_path)
    assert found is not None
    assert (found["state"], found["paused_until"]) == ("off", None)
    assert found["last_throttle_at"] is not None


@pytest.mark.contract
def test_run_media_replaces_a_stale_socket(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock, notifier: MediaNotifier
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old:
        old.bind("n.sock")
    assert run(config, wikimedia, clock, lambda: notifier.wanted(ref())) == 0
    assert len(wikimedia.requests) == 1


@pytest.mark.contract
def test_run_media_stale_socket_that_cannot_be_removed_exits_1(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as old:
        old.bind("n.sock")
    unlink = Path.unlink

    def refuse_the_socket(path: Path, missing_ok: bool = False) -> None:
        if path == config.media_socket:
            raise PermissionError("private detail")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse_the_socket)
    assert run(config, wikimedia, clock) == 1
    assert "media: failed (PermissionError)" in caplog.text
    assert "private detail" not in caplog.text
    assert wikimedia.requests == []


@pytest.mark.contract
def test_run_media_missing_socket_directory_fails_with_a_plain_message(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lost = config.model_copy(update={"media_socket": Path("nowhere/n.sock")})
    assert run(lost, wikimedia, clock) == 1
    assert "directory of media_socket does not exist" in caplog.text


@pytest.mark.contract
def test_run_media_socket_path_that_is_a_file_fails_and_keeps_the_file(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock, tmp_path: Path
) -> None:
    (tmp_path / "n.sock").write_text("precious", encoding="utf-8")
    assert run(config, wikimedia, clock) == 1
    assert (tmp_path / "n.sock").read_text(encoding="utf-8") == "precious"


@pytest.mark.contract
def test_run_media_second_instance_fails_and_touches_nothing(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock, tmp_path: Path
) -> None:
    (tmp_path / "media").mkdir()
    descriptor = os.open(tmp_path / "media" / "lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        assert run(config, wikimedia, clock) == 1
    finally:
        os.close(descriptor)
    assert not (tmp_path / "n.sock").exists()
    assert not (tmp_path / "media" / "index.db").exists()


@pytest.mark.contract
@pytest.mark.parametrize("contact", [CONTACT, None])
def test_run_media_unusable_index_exits_1(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    tmp_path: Path,
    contact: str | None,
) -> None:
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "index.db").write_bytes(b"this is not a database at all" * 100)
    broken = config.model_copy(update={"media_contact": contact})
    assert run(broken, wikimedia, clock) == 1


@pytest.mark.contract
def test_run_media_message_that_cannot_be_handled_does_not_end_the_loop(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    notifier: MediaNotifier,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    handle = MediaCache.handle

    def fail_on_articles(self: MediaCache, message: bytes, now: float) -> None:
        if message == b"A":
            raise sqlite3.OperationalError("disk is full")
        handle(self, message, now)

    monkeypatch.setattr(MediaCache, "handle", fail_on_articles)

    def view() -> None:
        notifier.article()
        notifier.wanted(ref())

    assert run(config, wikimedia, clock, view) == 0
    assert len(wikimedia.requests) == 1
    assert "OperationalError" in caplog.text


@pytest.mark.contract
def test_run_media_stop_already_set_returns_at_once(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock
) -> None:
    stop = threading.Event()
    stop.set()
    assert run_media(config, stop=stop, transport=httpx.MockTransport(wikimedia), clock=clock) == 0
    assert wikimedia.requests == []


@pytest.mark.contract
def test_run_media_by_default_waits_for_the_socket_at_most_a_second(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = threading.Event()
    waits: list[tuple[int, float]] = []

    def select(read: list[socket.socket], write: list[Any], err: list[Any], seconds: float) -> None:
        waits.append((len(read), seconds))
        stop.set()

    monkeypatch.setattr(mediacache.select, "select", select)
    assert run_media(config, stop=stop, transport=httpx.MockTransport(wikimedia), clock=clock) == 0
    assert waits == [(1, 1.0)]


@pytest.mark.contract
def test_run_media_sigterm_while_waiting_stops_and_restores_the_handler(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock, tmp_path: Path
) -> None:
    before = signal.getsignal(signal.SIGTERM)
    after_signal: list[int] = []

    def terminate() -> None:
        signal.raise_signal(signal.SIGTERM)

    assert run(config, wikimedia, clock, terminate, lambda: after_signal.append(1)) == 0
    assert after_signal == []
    assert signal.getsignal(signal.SIGTERM) is before
    assert reported(tmp_path) == STOPPED


@pytest.mark.contract
def test_run_media_sigterm_during_a_request_cuts_it_short(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    tmp_path: Path,
    notifier: MediaNotifier,
) -> None:
    reached: list[int] = []

    def terminated() -> Iterator[bytes]:
        yield b"partial"
        signal.raise_signal(signal.SIGTERM)
        reached.append(1)
        yield b"rest"

    wikimedia.replies.append(
        httpx.Response(200, headers={"content-type": "image/jpeg"}, content=terminated())
    )
    before = signal.getsignal(signal.SIGTERM)

    assert run(config, wikimedia, clock, lambda: notifier.wanted(ref())) == 0

    assert reached == []
    assert signal.getsignal(signal.SIGTERM) is before
    assert not cached_file(tmp_path, ref()).exists()
    assert temporary_files(tmp_path) == []
    found = read_media_stats(tmp_path)
    assert found is not None
    assert found["downloaded_files"] == 0
    assert reported(tmp_path) == STOPPED


@pytest.mark.contract
def test_run_media_request_over_the_wall_clock_bound_does_not_end_the_loop(
    config: MirrorConfig,
    wikimedia: Wikimedia,
    clock: Clock,
    tmp_path: Path,
    notifier: MediaNotifier,
) -> None:
    armed: list[float] = []

    def expire() -> httpx.Response:
        armed.append(signal.getitimer(signal.ITIMER_REAL)[0])
        signal.raise_signal(signal.SIGALRM)  # what the timer would do, without the wait
        raise AssertionError("the alarm did not interrupt the request")

    wikimedia.replies.append(expire)
    first, second = named("A.jpg"), named("B.jpg")

    def view() -> None:
        notifier.wanted(first)
        notifier.wanted(second)

    assert run(config, wikimedia, clock, view, lambda: None, lambda: None) == 0

    assert 0 < armed[0] <= FETCH_DEADLINE_SECONDS
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert not cached_file(tmp_path, first).exists()
    assert cached_file(tmp_path, second).exists()
    found = read_media_stats(tmp_path)
    assert found is not None
    assert (found["failures"], found["downloaded_files"]) == (1, 1)


@pytest.mark.contract
def test_run_media_outside_the_main_thread_stops_on_the_event(
    config: MirrorConfig, wikimedia: Wikimedia, clock: Clock
) -> None:
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(run(config, wikimedia, clock)))
    thread.start()
    thread.join(timeout=10)
    assert result == [0]
