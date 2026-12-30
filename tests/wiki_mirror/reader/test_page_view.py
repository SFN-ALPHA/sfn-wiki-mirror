"""Qualifies `reader.pages`' page view, image route, image tools and their settings sections.

`test_pages.py` covers the rest of the reader. Security behaviour first: the one value sent as
markup, the per-page Content-Security-Policy, what the image route answers and redirects to, what
reaches the image fetcher, and the stylesheet keeping article content in its box.

The router runs in a small app of its own, with a middleware standing in for the API's guard (the
guard itself, the cookie and cross-site posts are `test_api.py`'s), over a real article store and
a pages file written by `PageStoreWriter` from the real cleaner's output. The notifier is real and
sends to a datagram socket under `tmp_path`, named relatively because an `AF_UNIX` path is limited
to about 107 bytes. No sleep, no network.

Failure paths named: no pages file, no row, another revision, a cleaner no longer served, an
unusable file (each the text view, saying which), hostile image paths (404, nothing told), a
navigation or a request without `Accept` (nothing told), a planted link in the cache (not
followed), a refresh without a form, for an unknown title or an unstored page, a pages pass that
failed or stopped, missing and oversized statistics, and markup in any of these (escaped).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import Response

from tests.fixtures.clock import FrozenClock
from tests.fixtures.wiki_mirror_fakes import make_article, make_config, served_over
from wiki_mirror.mediacache import MediaCache, MediaNotifier, cached_file
from wiki_mirror.mediaurl import from_local
from wiki_mirror.pagebuild import PagesState
from wiki_mirror.pagehtml import (
    _RESERVED_IDS,
    ALLOWED_CLASSES,
    CLEANER_VERSION,
    RESERVED_CLASSES,
    article_path,
    clean_page,
)
from wiki_mirror.pagestore import (
    PageRow,
    PageStoreWriter,
    building_path,
    compress_html,
    pages_path,
)
from wiki_mirror.parse import parse_record
from wiki_mirror.reader import pages
from wiki_mirror.reader.article import anchor_for
from wiki_mirror.reader.pages import article_url, build_pages_router
from wiki_mirror.reader.prefs import Prefs, encode
from wiki_mirror.reader.templating import SECURITY_HEADERS, TEMPLATE_DIR
from wiki_mirror.records import Article, SnapshotMeta
from wiki_mirror.serving import ServedSnapshot

_NOW = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)

_HOSTILE = '<script>alert(1)</script> "><img src=x>'

#: A fixture record that has images, headings, references and a navigation box.
_RECORD = "2018 in Lithuania"

#: The images of the hand-made page, as the reader names them.
_SMALL = "upload/commons/thumb/a/a9/Zeppelin.jpg/250px-Zeppelin.jpg"
_LARGE = "upload/commons/thumb/a/a9/Zeppelin.jpg/500px-Zeppelin.jpg"
_DRAWING = "upload/commons/a/a9/Logo.svg"

#: Wikipedia's HTML for the hand-made article: headings at two levels, a figure with a `srcset`,
#: an SVG original, and text that spells an image attribute without being one.
_HTML = f"""<html><body>
<section><p><b>Zeppelin airship</b> is a <a href="./Mercury">rigid</a> airship.</p>
<figure class="mw-default-size"><a href="./File:Zeppelin.jpg" class="mw-file-description">
<img src="//upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Zeppelin.jpg/250px-Zeppelin.jpg"
 srcset="//upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Zeppelin.jpg/500px-Zeppelin.jpg 2x"
 width="250" height="150"></a><figcaption>In flight</figcaption></figure></section>
<section><h2 id="Early_history">Early history</h2><h3 id="First_flight">First flight</h3>
<p>Text such as src="/reader/media/upload/commons/a/a9/Written.jpg" is only text.</p></section>
<section><h2 id="Legacy">Legacy</h2>
<img src="//upload.wikimedia.org/wikipedia/{_DRAWING.removeprefix('upload/')}"></section>
</body></html>"""

_IMAGE_ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
_NAVIGATION_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

_STRICT = SECURITY_HEADERS["Content-Security-Policy"]
_WITH_WIKIMEDIA = (
    "default-src 'none'; style-src 'self'; "
    "img-src 'self' https://upload.wikimedia.org https://thumb.wikimedia.org; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)

_BUILD_HINT = "Text view only. Run wiki-mirror pages-now on the box to build them."


def _app(
    served: ServedSnapshot,
    data_dir: Path,
    notifier: MediaNotifier,
    health_source: Callable[[], dict[str, Any]] = dict,
) -> FastAPI:
    """The reader's router alone, with the request state the API's guard would set."""
    app = FastAPI()

    @app.middleware("http")
    async def identify(request: Request, call_next: Callable[[Request], object]) -> Response:
        request.state.request_id = "req-1"
        request.state.client = "tester"
        return await call_next(request)  # type: ignore[misc]

    app.include_router(
        build_pages_router(
            served,
            health_source,
            data_dir=data_dir,
            notifier=notifier,
            utc_now=lambda: _NOW,
        )
    )
    return app


@dataclass
class _Mirror:
    """A served snapshot, the reader over it and the fetcher's end of the socket."""

    client: TestClient
    app: FastAPI
    served: ServedSnapshot
    data_dir: Path
    snapshot: SnapshotMeta
    articles: dict[str, Article]
    #: The fixture record's HTML as Wikipedia writes it.
    record_html: str
    inbox: socket.socket

    def sent(self) -> list[str]:
        """The datagrams the fetcher has received since the last call."""
        messages = []
        while True:
            try:
                messages.append(self.inbox.recv(2000).decode("ascii"))
            except BlockingIOError:
                return messages

    def build_pages(
        self,
        *titles: str,
        cleaner_version: int = CLEANER_VERSION,
        revision: int = 0,
        html: str | None = None,
    ) -> Path:
        """Write the snapshot's pages file with these articles' pages, replacing any other.

        Args:
            *titles: Which of `articles` get a page.
            cleaner_version: The version the file records.
            revision: Added to each article's revision id.
            html: Used for every page instead of the article's own.
        """
        final = pages_path(self.data_dir, self.snapshot)
        writer = PageStoreWriter.create(
            building_path(final), self.snapshot, cleaner_version=cleaner_version
        )
        rows = []
        for title in titles:
            article = self.articles[title]
            own = self.record_html if title == _RECORD else _HTML
            page = clean_page(own if html is None else html)
            contents = json.dumps([[s.level, s.text, s.anchor] for s in page.contents])
            rows.append(
                PageRow(
                    article.page_id,
                    article.revision_id + revision,
                    compress_html(page.html),
                    contents,
                )
            )
        writer.add_many(rows)
        for chunk_id in self.snapshot.chunk_ids:
            writer.mark_chunk_done(chunk_id)
        writer.finalize(final)
        return final

    def plant(self, address: str, body: bytes = b"\xff\xd8\xff a jpeg") -> Path:
        """Put a copy of the image into the cache, as the fetcher would."""
        ref = from_local(address)
        assert ref is not None
        path = cached_file(self.data_dir, ref)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path


@pytest.fixture
def mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frozen_clock: FrozenClock,
    wme_records: dict[str, dict[str, Any]],
) -> Iterator[_Mirror]:
    record = wme_records[_RECORD]
    from_record = parse_record(record)
    assert from_record is not None
    articles = [
        make_article(1, "Zeppelin airship", {"": "A rigid airship.", "Early history": "First."}),
        make_article(2, "Mercury", {"": "Mercury is a planet."}, redirects=("Quicksilver",)),
        make_article(3, f"Bad {_HOSTILE}", {"": "Hostile."}, redirects=(f"Alias {_HOSTILE}",)),
        from_record,
    ]
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as inbox:
        inbox.bind("n.sock")
        inbox.setblocking(False)
        notifier = MediaNotifier(Path("n.sock"))
        served, _, config = served_over(tmp_path, articles, clock=frozen_clock.monotonic)
        with served.lease() as serving:
            assert serving is not None
            snapshot = serving.store.snapshot
        app = _app(served, config.data_dir, notifier)
        yield _Mirror(
            client=TestClient(app, follow_redirects=False),
            app=app,
            served=served,
            data_dir=config.data_dir,
            snapshot=snapshot,
            articles={article.title: article for article in articles},
            record_html=record["article_body"]["html"],
            inbox=inbox,
        )
        served.close()
        notifier.close()


def _cookie(**prefs: str) -> dict[str, str]:
    """A request header carrying these preferences."""
    return {"cookie": f"wm_prefs={encode(Prefs(**prefs))}"}


# -- the article route --------------------------------------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize("title", ["Zeppelin airship", _RECORD])
def test_article_with_a_stored_page_sends_it_as_markup_inside_wm_page(
    mirror: _Mirror, title: str
) -> None:
    mirror.build_pages("Zeppelin airship", _RECORD)
    cleaned = clean_page(mirror.record_html if title == _RECORD else _HTML)
    response = mirror.client.get(article_url(title))
    assert response.status_code == 200
    assert f'<div class="wm-page">{cleaned.html}</div>' in response.text
    assert f"<h1>{title}</h1>" in response.text
    assert "From Wikipedia, the free encyclopedia" in response.text
    assert "snapshot of 2026-10-01" in response.text
    assert "?oldid=" in response.text
    assert "CC BY-SA 4.0" in response.text
    assert "Shown as text" not in response.text


@pytest.mark.contract
def test_article_page_view_escapes_everything_but_the_stored_page(mirror: _Mirror) -> None:
    title = f"Bad {_HOSTILE}"
    mirror.build_pages(title)
    response = mirror.client.get(article_url(f"Alias {_HOSTILE}"))
    assert response.status_code == 200
    outside = response.text.replace(clean_page(_HTML).html, "")
    assert "wm-page" in outside
    assert "<script" not in outside
    assert "<img" not in outside
    assert "Redirected from Alias &lt;script&gt;" in outside
    assert 'name="title" value="Bad &lt;script&gt;alert(1)&lt;/script&gt; &#34;&gt;' in outside


@pytest.mark.contract
def test_article_page_view_links_to_the_text_view_and_offers_a_refresh(mirror: _Mirror) -> None:
    mirror.build_pages("Zeppelin airship")
    text = mirror.client.get("/reader/wiki/Zeppelin_airship").text
    assert (
        '<a href="/reader/wiki/Zeppelin_airship?view=text">Text view (what agents read)</a>'
        in text
    )
    assert "Images are from Wikimedia Commons and English Wikipedia." in text
    assert 'action="/reader/tools/refresh-images"' in text
    assert '<input type="hidden" name="title" value="Zeppelin airship">' in text


@pytest.mark.contract
def test_article_page_view_nests_the_stored_contents_by_level(mirror: _Mirror) -> None:
    mirror.build_pages("Zeppelin airship")
    text = mirror.client.get("/reader/wiki/Zeppelin_airship").text
    side = text[text.index('<nav class="toc toc-side"') : text.index('<nav class="toc toc-inline"')]
    assert re.sub(r"\s+", "", side).endswith(
        '<ul><li><ahref="#Early_history">Earlyhistory</a>'
        '<ul><li><ahref="#First_flight">Firstflight</a></li></ul></li>'
        '<li><ahref="#Legacy">Legacy</a></li></ul></nav>'
    )


@pytest.mark.contract
def test_article_view_text_shows_the_text_and_links_back(mirror: _Mirror) -> None:
    mirror.build_pages("Zeppelin airship")
    response = mirror.client.get("/reader/wiki/Zeppelin_airship?view=text")
    assert response.status_code == 200
    assert "wm-page" not in response.text
    assert "A rigid airship." in response.text
    assert '<a href="/reader/wiki/Zeppelin_airship">Page view</a>' in response.text
    assert "Shown as text" not in response.text
    assert "refresh-images" not in response.text


def _no_file(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    del mirror, monkeypatch


def _no_row(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    mirror.build_pages("Mercury")


def _other_revision(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    mirror.build_pages("Zeppelin airship", revision=1)


def _old_cleaner(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror.build_pages("Zeppelin airship")
    monkeypatch.setattr(pages, "MIN_SERVED_CLEANER_VERSION", CLEANER_VERSION + 1)


def _unusable_file(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    mirror.build_pages("Zeppelin airship").write_bytes(b"not a database" * 100)


@pytest.mark.contract
@pytest.mark.parametrize(
    ("arrange", "line"),
    [
        (_no_file, "article pages have not been built yet. Images and links come with them."),
        (_no_row, "there is no stored page for this article."),
        (_other_revision, "there is no stored page for this article."),
        (_old_cleaner, "article pages cannot be used and have to be built again."),
        (_unusable_file, "article pages cannot be used and have to be built again."),
    ],
    ids=["no_file", "no_row", "other_revision", "old_cleaner", "unusable_file"],
)
def test_article_without_a_page_to_show_is_the_text_view_saying_why(
    mirror: _Mirror,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Callable[[_Mirror, pytest.MonkeyPatch], None],
    line: str,
) -> None:
    arrange(mirror, monkeypatch)
    response = mirror.client.get("/reader/wiki/Zeppelin_airship")
    assert response.status_code == 200
    assert line in response.text
    assert "A rigid airship." in response.text
    assert "wm-page" not in response.text
    assert "Page view" not in response.text
    assert response.headers["content-security-policy"] == _STRICT


@pytest.mark.contract
def test_article_unusable_pages_file_is_logged_by_class_without_the_title(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _unusable_file(mirror, monkeypatch)
    caplog.set_level(logging.DEBUG)
    mirror.client.get("/reader/wiki/Zeppelin_airship")
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "reader_pages_unusable"]
    assert (record.levelname, record.kind, record.request_id) == (
        "WARNING",
        "DatabaseError",
        "req-1",
    )
    ours = [r for r in caplog.records if r.name.startswith("wiki_mirror")]
    assert "Zeppelin" not in "\n".join(f"{r.getMessage()} {r.__dict__}" for r in ours)


@pytest.mark.contract
@pytest.mark.parametrize("url", ["/reader/wiki/Zeppelin_airship", "/reader/wiki/Mercury"])
def test_article_shown_in_either_view_tells_the_fetcher_once(mirror: _Mirror, url: str) -> None:
    mirror.build_pages("Zeppelin airship")
    assert mirror.client.get(url).status_code == 200
    assert mirror.sent() == ["A"]


@pytest.mark.contract
def test_article_not_found_tells_the_fetcher_nothing(mirror: _Mirror) -> None:
    assert mirror.client.get("/reader/wiki/Nothing").status_code == 404
    assert mirror.sent() == []


# -- the Content-Security-Policy ----------------------------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize(
    ("images", "policy"),
    [("on", _WITH_WIKIMEDIA), ("local", _STRICT), ("off", _STRICT)],
)
def test_page_view_policy_admits_wikimedia_images_only_when_they_are_on(
    mirror: _Mirror, images: str, policy: str
) -> None:
    mirror.build_pages("Zeppelin airship")
    response = mirror.client.get("/reader/wiki/Zeppelin_airship", headers=_cookie(images=images))
    assert "wm-page" in response.text
    assert response.headers["content-security-policy"] == policy
    assert response.headers["referrer-policy"] == "same-origin"
    assert response.headers["cache-control"] == "no-store"
    assert ('<body class="wm-images-off">' in response.text) is (images == "off")


@pytest.mark.contract
@pytest.mark.parametrize(
    "url",
    [
        "/reader/",
        "/reader/search?q=planet",
        "/reader/settings",
        "/reader/lab",
        "/reader/wiki/Zeppelin_airship?view=text",
        "/reader/wiki/Nothing",
        "/reader/nothing-here",
    ],
)
def test_every_other_page_keeps_todays_policy(mirror: _Mirror, url: str) -> None:
    mirror.build_pages("Zeppelin airship")
    response = mirror.client.get(url, headers=_cookie(images="on"))
    assert response.headers["content-security-policy"] == _STRICT


# -- the image route ----------------------------------------------------------------------------


def _image(mirror: _Mirror, address: str, accept: str = _IMAGE_ACCEPT, **prefs: str) -> Any:
    """Ask the reader for an image, as a browser showing a page does."""
    headers = {"accept": accept, **(_cookie(**prefs) if prefs else {})}
    return mirror.client.get(f"/reader/media/{address}", headers=headers)


@pytest.mark.contract
def test_media_cached_copy_is_served_as_an_inert_file(mirror: _Mirror) -> None:
    mirror.plant(_SMALL, b"\xff\xd8\xff the bytes")
    response = _image(mirror, _SMALL)
    assert (response.status_code, response.content) == (200, b"\xff\xd8\xff the bytes")
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert "location" not in response.headers
    assert mirror.sent() == [f"H {_SMALL}"]


@pytest.mark.contract
def test_media_without_a_copy_redirects_to_wikimedia_with_only_the_origin(
    mirror: _Mirror,
) -> None:
    response = _image(mirror, _SMALL)
    assert response.status_code == 302
    assert response.headers["location"] == (
        "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a9/Zeppelin.jpg/"
        "250px-Zeppelin.jpg"
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "origin"
    assert mirror.sent() == [f"W {_SMALL}"]


@pytest.mark.contract
@pytest.mark.parametrize(
    ("images", "cached", "status"),
    [("local", True, 200), ("local", False, 404), ("off", True, 404), ("off", False, 404)],
)
def test_media_follows_the_images_preference(
    mirror: _Mirror, images: str, cached: bool, status: int
) -> None:
    if cached:
        mirror.plant(_SMALL)
    response = _image(mirror, _SMALL, images=images)
    assert response.status_code == status
    assert "location" not in response.headers
    if status == 404:
        assert response.text == "Not found"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert mirror.sent() == []


@pytest.mark.contract
def test_media_without_a_content_type_redirects_and_is_not_read_from_the_cache(
    mirror: _Mirror,
) -> None:
    mirror.plant(_DRAWING, b"<svg onload=alert(1)>")
    response = _image(mirror, _DRAWING)
    assert response.status_code == 302
    assert response.content == b""


@pytest.mark.contract
def test_media_planted_link_in_the_cache_is_not_followed(mirror: _Mirror) -> None:
    secret = mirror.data_dir / "secret"
    secret.write_bytes(b"not for the browser")
    path = mirror.plant(_SMALL)
    path.unlink()
    path.symlink_to(secret)
    response = _image(mirror, _SMALL)
    assert response.status_code == 302
    assert b"not for the browser" not in response.content


@pytest.mark.contract
@pytest.mark.parametrize(
    ("accept", "told"),
    [
        (_IMAGE_ACCEPT, True),
        # No browser navigates with only this, and some image loads send no more.
        ("*/*", True),
        (_NAVIGATION_ACCEPT, False),
        ("TEXT/HTML", False),
        ("", False),
        (None, False),
    ],
    ids=["image", "any", "navigation", "navigation_upper", "empty", "missing"],
)
@pytest.mark.parametrize("cached", [True, False], ids=["copy", "redirect"])
def test_media_tells_the_fetcher_of_an_image_load_and_not_of_a_navigation(
    mirror: _Mirror, accept: str | None, told: bool, cached: bool
) -> None:
    if cached:
        mirror.plant(_SMALL)
    del mirror.client.headers["accept"]  # the test client's own `*/*`
    headers = {} if accept is None else {"accept": accept}
    response = mirror.client.get(f"/reader/media/{_SMALL}", headers=headers)
    assert response.status_code == (200 if cached else 302)
    letter = "H" if cached else "W"
    assert mirror.sent() == ([f"{letter} {_SMALL}"] if told else [])


#: Paths no image is named by, percent-encoded as a client sends them.
_HOSTILE_PATHS = {
    "encoded_slashes": b"upload/commons/a/a9%2F..%2F..%2Fx.jpg",
    "encoded_dots": b"upload/commons/%2e%2e/%2e%2e/x.jpg",
    "literal_dots": b"upload/commons/a/a9/../../../../wiki/Mercury",
    "protocol_relative": b"//evil.example/wikipedia/commons/a/a9/x.jpg",
    "after_the_host": b"upload//evil.example/a/a9/x.jpg",
    "absolute_url": b"https://evil.example/x.jpg",
    "encoded_url": b"https%3A%2F%2Fevil.example%2Fx.jpg",
    "other_host": b"evil.example/commons/a/a9/x.jpg",
    "backslash": b"upload\\commons\\a\\a9\\x.jpg",
    "encoded_backslash": b"upload/commons/a/a9/..%5C..%5Cx.jpg",
    "userinfo": b"upload@evil.example/commons/a/a9/x.jpg",
    "over_long": b"upload/commons/a/a9/" + b"x" * 4000 + b".jpg",
    "not_utf8": b"upload/commons/a/a9/%ff%fe.jpg",
    "raw_bytes": "upload/commons/a/a9/é.jpg".encode(),
    "twice_encoded": b"upload/commons/a/a9/x%2541.jpg",
    "fragment": b"upload/commons/a/a9/x%23.jpg",
    "odd_width": b"upload/commons/thumb/a/a9/Z.jpg/220px-Z.jpg",
    "nothing": b"",
}


def _raw_get(app: FastAPI, path: bytes) -> tuple[int, dict[str, str]]:
    """A `GET` with exactly this request path, which an HTTP client would normalise first."""
    messages: list[dict[str, Any]] = []
    incoming = iter([{"type": "http.request", "body": b"", "more_body": False}])

    async def receive() -> dict[str, Any]:
        return next(incoming, {"type": "http.disconnect"})

    async def send(message: Any) -> None:
        messages.append(message)

    raw_path, _, query = path.partition(b"?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": unquote(raw_path.decode("latin-1")),
        "raw_path": raw_path,
        "query_string": query,
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"accept", _IMAGE_ACCEPT.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    (start,) = [m for m in messages if m["type"] == "http.response.start"]
    return start["status"], {k.decode(): v.decode("latin-1") for k, v in start["headers"]}


@pytest.mark.contract
@pytest.mark.parametrize("path", _HOSTILE_PATHS.values(), ids=_HOSTILE_PATHS.keys())
def test_media_hostile_path_is_404_and_tells_the_fetcher_nothing(
    mirror: _Mirror, path: bytes
) -> None:
    status, headers = _raw_get(mirror.app, b"/reader/media/" + path)
    assert status == 404
    assert "location" not in headers
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert mirror.sent() == []


@pytest.mark.contract
def test_media_path_with_a_newline_inside_reaches_no_route(mirror: _Mirror) -> None:
    # The router's `path` stops at a newline, so the framework's own 404 answers.
    status, headers = _raw_get(mirror.app, b"/reader/media/upload/commons/a/a9/x%0d%0aa.jpg")
    assert status == 404
    assert "location" not in headers
    assert mirror.sent() == []


@pytest.mark.contract
def test_media_path_ending_in_a_newline_is_404_whichever_side_answers(mirror: _Mirror) -> None:
    # Starlette 1.7.0 (the pinned version) hands a path that ends in a newline to the route,
    # which refuses it; later versions match no route and answer with the framework's own 404,
    # which carries none of the route's headers (seen in CI, 2026-12-29). What must hold under
    # both: not found, no redirect, and the fetcher is told nothing.
    status, headers = _raw_get(mirror.app, b"/reader/media/upload/commons/a/a9/x.jpg%0a")
    assert status == 404
    assert "location" not in headers
    assert mirror.sent() == []


@pytest.mark.contract
@pytest.mark.parametrize(
    ("path", "target"),
    [
        (f"{_SMALL}?width=100&u=https://evil.example/", "Zeppelin.jpg/250px-Zeppelin.jpg"),
        (f"{_SMALL}?/../../../x.jpg", "Zeppelin.jpg/250px-Zeppelin.jpg"),
        ("upload/commons/a/a9/Why%3F.jpg", "a/a9/Why%3F.jpg"),
        ("upload/commons/a/a9/a%20b%22%3E%3C.jpg", "a/a9/a%20b%22%3E%3C.jpg"),
        ("upload/commons/a/a9/%40evil.example.jpg", "a/a9/%40evil.example.jpg"),
        ("thumb/en/a/a9/x.png", "a/a9/x.png"),
    ],
    ids=["query", "dots_in_query", "question_mark", "markup", "at_sign", "thumb_host"],
)
def test_media_redirect_target_is_always_a_wikimedia_image_address(
    mirror: _Mirror, path: str, target: str
) -> None:
    status, headers = _raw_get(mirror.app, f"/reader/media/{path}".encode())
    assert status == 302
    assert re.fullmatch(
        r"https://(upload|thumb)\.wikimedia\.org/wikipedia/(commons|en)/[A-Za-z0-9_.~%/-]+",
        headers["location"],
    )
    assert headers["location"].endswith(target)


@pytest.mark.contract
def test_media_logs_nothing_about_an_image(
    mirror: _Mirror, caplog: pytest.LogCaptureFixture
) -> None:
    mirror.plant(_SMALL)
    caplog.set_level(logging.DEBUG)
    _image(mirror, _SMALL)
    _image(mirror, _LARGE)
    assert [r for r in caplog.records if r.name.startswith("wiki_mirror")] == []


# -- the two tools ------------------------------------------------------------------------------


@pytest.mark.contract
def test_recheck_tool_tells_the_fetcher_and_returns_to_settings(mirror: _Mirror) -> None:
    response = mirror.client.post("/reader/tools/recheck-images", data={})
    assert (response.status_code, response.headers["location"]) == (303, "/reader/settings")
    assert response.headers["cache-control"] == "no-store"
    assert mirror.sent() == ["C"]


def _refresh(mirror: _Mirror, title: str) -> Any:
    """Post the page view's refresh form."""
    return mirror.client.post("/reader/tools/refresh-images", data={"title": title})


@pytest.mark.contract
def test_refresh_tool_asks_for_each_image_the_page_shows(mirror: _Mirror) -> None:
    mirror.build_pages("Zeppelin airship")
    response = _refresh(mirror, "Zeppelin airship")
    assert (response.status_code, response.headers["location"]) == (
        303,
        "/reader/wiki/Zeppelin_airship",
    )
    # Not the address the article's text merely spells out.
    assert mirror.sent() == [f"R {_SMALL}", f"R {_LARGE}", f"R {_DRAWING}"]


@pytest.mark.contract
def test_refresh_tool_asks_for_at_most_90_images_each_once(mirror: _Mirror) -> None:
    images = "".join(
        f'<img src="//upload.wikimedia.org/wikipedia/commons/a/a9/{number}.jpg">' * 2
        for number in range(91)
    )
    mirror.build_pages("Zeppelin airship", html=images)
    notifier = Mock(spec_set=MediaNotifier)
    client = TestClient(_app(mirror.served, mirror.data_dir, notifier), follow_redirects=False)
    client.post("/reader/tools/refresh-images", data={"title": "Zeppelin airship"})
    asked = [call.args[0].path for call in notifier.refresh.call_args_list]
    assert asked == [f"a/a9/{number}.jpg" for number in range(90)]


@pytest.mark.contract
@pytest.mark.parametrize(("listening", "dropped"), [(True, 0), (False, 3)])
def test_refresh_tool_logs_how_many_images_were_asked_and_how_many_were_dropped(
    mirror: _Mirror, caplog: pytest.LogCaptureFixture, listening: bool, dropped: int
) -> None:
    mirror.build_pages("Zeppelin airship")
    if not listening:
        Path("n.sock").unlink()  # no fetcher: every message is dropped
    with caplog.at_level(logging.INFO, logger=pages.logger.name):
        assert _refresh(mirror, "Zeppelin airship").status_code == 303
    (record,) = [r for r in caplog.records if getattr(r, "event", "") == "reader_refresh"]
    assert (record.__dict__["images"], record.__dict__["dropped"]) == (3, dropped)
    assert record.getMessage().endswith(f"images=3 dropped={dropped}")
    assert ".jpg" not in record.getMessage()


@pytest.mark.contract
@pytest.mark.parametrize("title", ["Mercury", "Quicksilver"])
def test_refresh_tool_without_a_stored_page_returns_to_the_article_asking_nothing(
    mirror: _Mirror, title: str
) -> None:
    mirror.build_pages("Zeppelin airship")
    response = _refresh(mirror, title)
    assert (response.status_code, response.headers["location"]) == (303, "/reader/wiki/Mercury")
    assert mirror.sent() == []


@pytest.mark.contract
@pytest.mark.parametrize("title", ["Nothing", "", _HOSTILE])
def test_refresh_tool_unknown_title_is_404_asking_nothing(mirror: _Mirror, title: str) -> None:
    response = _refresh(mirror, title)
    assert response.status_code == 404
    assert "<script>alert" not in response.text
    assert mirror.sent() == []


@pytest.mark.contract
def test_refresh_tool_post_that_is_not_a_form_is_400(mirror: _Mirror) -> None:
    response = mirror.client.post("/reader/tools/refresh-images", json={"title": "Mercury"})
    assert response.status_code == 400
    assert mirror.sent() == []


@pytest.mark.contract
@pytest.mark.parametrize("path", ["/reader/tools/recheck-images", "/reader/tools/refresh-images"])
def test_tools_answer_a_get_with_no_action(mirror: _Mirror, path: str) -> None:
    assert mirror.client.get(path).status_code in (404, 405)
    assert mirror.sent() == []


# -- the settings page --------------------------------------------------------------------------


def _section(mirror: _Mirror, heading: str) -> str:
    """One section of the settings page."""
    text = mirror.client.get("/reader/settings").text
    return text.split(f"<h2>{heading}</h2>")[1].split("</section>")[0]


def _pages_state(mirror: _Mirror, **changes: Any) -> None:
    """Write `state/pages.json` as `pagebuild` does."""
    state = PagesState(snapshot_date="2026-10-01", updated_at="2026-12-29T09:59:00Z", **changes)
    path = mirror.data_dir / "state" / "pages.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(asdict(state)), encoding="utf-8")


@pytest.mark.contract
def test_settings_pages_built_says_for_which_snapshot_and_how_many(mirror: _Mirror) -> None:
    mirror.build_pages("Zeppelin airship", "Mercury")
    section = _section(mirror, "Article pages")
    assert "Built for the snapshot of 2026-10-01 (articles: 2)." in section
    assert "Pages pass" not in section


@pytest.mark.contract
@pytest.mark.parametrize("arrange", [_no_file, _old_cleaner], ids=["no_file", "old_cleaner"])
def test_settings_pages_not_built_says_how_to_build_them(
    mirror: _Mirror,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Callable[[_Mirror, pytest.MonkeyPatch], None],
) -> None:
    arrange(mirror, monkeypatch)
    assert _BUILD_HINT in _section(mirror, "Article pages")


@pytest.mark.contract
def test_settings_pages_unusable_file_says_to_build_it_again(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unusable_file(mirror, monkeypatch)
    assert "cannot be used" in _section(mirror, "Article pages")


@pytest.mark.contract
def test_settings_pages_running_pass_shows_its_progress(mirror: _Mirror) -> None:
    _pages_state(mirror, phase="running", chunks_done=12, chunks_total=435)
    section = _section(mirror, "Article pages")
    assert "Being built for the snapshot of 2026-10-01" in section
    assert '<progress value="2.8" max="100">2.8%</progress>' in section
    assert "12 of 435 chunks" in section
    assert "2026-12-29 09:59 UTC" in section
    assert "Text view only until the pass that is running finishes." in section


@pytest.mark.contract
@pytest.mark.parametrize(
    ("updated_at", "stalled"),
    [("2026-12-29T09:30:00Z", False), ("2026-12-29T09:29:59Z", True), ("soon", True)],
    ids=["30_minutes", "over_30_minutes", "unreadable"],
)
def test_settings_pages_pass_silent_for_over_30_minutes_is_stopped(
    mirror: _Mirror, updated_at: str, stalled: bool
) -> None:
    state = {"phase": "running", "chunks_done": 1, "chunks_total": 2, "updated_at": updated_at}
    path = mirror.data_dir / "state" / "pages.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    section = _section(mirror, "Article pages")
    assert ("No progress since" in section) is stalled
    assert (_BUILD_HINT in section) is stalled


@pytest.mark.contract
def test_settings_pages_failed_pass_shows_its_error_escaped(mirror: _Mirror) -> None:
    _pages_state(mirror, phase="failed", error=f"a chunk failed {_HOSTILE}")
    section = _section(mirror, "Article pages")
    assert "The last pass failed (snapshot of 2026-10-01)" in section
    assert "a chunk failed &lt;script&gt;" in section
    assert "<script" not in section
    assert _BUILD_HINT in section


@pytest.mark.contract
def test_settings_pages_unreadable_state_file_says_so(mirror: _Mirror) -> None:
    path = mirror.data_dir / "state" / "pages.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("[", encoding="utf-8")
    assert "the pages state file is unreadable" in _section(mirror, "Article pages")


@pytest.mark.contract
def test_settings_pages_wrong_typed_state_values_show_unknown(mirror: _Mirror) -> None:
    path = mirror.data_dir / "state" / "pages.json"
    path.parent.mkdir(exist_ok=True)
    state = {"phase": "running", "chunks_done": "many", "chunks_total": True, "updated_at": 3}
    path.write_text(json.dumps(state), encoding="utf-8")
    section = _section(mirror, "Article pages")
    assert "unknown of unknown chunks" in section
    assert "<progress" not in section


def _publish_stats(mirror: _Mirror, contact: str | None = None, **values: object) -> None:
    """Write `media/stats.json` with the fetcher's own publisher, then set some values."""
    config = make_config(mirror.data_dir.parent, media_contact=contact)
    cache = MediaCache(config, transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    try:
        cache.publish(_NOW.timestamp(), force=True)
    finally:
        cache.close()
    path = mirror.data_dir / "media" / "stats.json"
    stats = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**stats, **values}), encoding="utf-8")


@pytest.mark.contract
def test_settings_images_without_statistics_say_not_running(mirror: _Mirror) -> None:
    section = _section(mirror, "Images")
    assert "Not running" in section
    assert "<progress" not in section
    assert "Articles viewed" not in section


@pytest.mark.contract
def test_settings_images_show_the_fetchers_counts_and_cache(mirror: _Mirror) -> None:
    _publish_stats(
        mirror,
        "ops@example.org",
        articles_viewed=1234,
        images_local=21,
        images_remote=22,
        downloaded_files=23,
        downloaded_bytes=3 * 1024**2,
        rechecked=24,
        updated=25,
        removed_upstream=26,
        evicted=27,
        failures=28,
        queue_length=29,
        cache_files=30,
        cache_bytes=5 * 1024**3,
        cap_bytes=20 * 1024**3,
        last_throttle_at="2026-12-28T08:07:00Z",
    )
    section = re.sub(r"\s+", " ", _section(mirror, "Images"))
    assert "<dd>Running </dd>" in section
    assert '<progress value="25.0" max="100">25.0%</progress> 5.0 GB of 20.0 GB (30 files)' in (
        section
    )
    for label, value in (
        ("Articles viewed", "1,234"),
        ("Images shown from this box", "21"),
        ("Images shown from Wikimedia", "22"),
        ("Downloaded", "23 files, 3.0 MB"),
        ("Re-checked", "24"),
        ("Updated", "25"),
        ("Removed upstream", "26"),
        ("Removed to stay under the cap", "27"),
        ("Failures", "28"),
        ("Waiting to be fetched", "29"),
        ("Last throttled by Wikimedia", "2026-12-28 08:07 UTC"),
        ("Last report", "2026-12-29 10:00 UTC"),
    ):
        assert f"<dt>{label}</dt> <dd>{value}</dd>" in section
    assert "ops@example.org" not in section


@pytest.mark.contract
def test_settings_images_paused_fetcher_says_until_when(mirror: _Mirror) -> None:
    _publish_stats(
        mirror, "ops@example.org", state="paused", paused_until="2026-12-29T10:05:00Z"
    )
    assert "Paused until 2026-12-29 10:05 UTC" in _section(mirror, "Images")


@pytest.mark.contract
def test_settings_images_off_fetcher_says_why(mirror: _Mirror) -> None:
    _publish_stats(mirror)
    section = _section(mirror, "Images")
    assert "Off" in section
    assert "media_contact is not set" in section
    assert "<dt>Last throttled by Wikimedia</dt>\n      <dd>never</dd>" in section


@pytest.mark.contract
def test_settings_images_hostile_statistics_are_escaped_and_do_not_break_the_page(
    mirror: _Mirror,
) -> None:
    huge = 10**400
    _publish_stats(
        mirror,
        state="off",
        reason=_HOSTILE,
        paused_until=_HOSTILE,
        last_throttle_at=_HOSTILE,
        downloaded_bytes=huge,
        cache_bytes=huge,
        cap_bytes=1,
    )
    section = _section(mirror, "Images")
    assert "<script" not in section
    assert "&lt;script&gt;" in section
    assert '<progress value="100.0" max="100">' in section


@pytest.mark.contract
def test_settings_statistics_with_a_lone_surrogate_answer_200(mirror: _Mirror) -> None:
    _publish_stats(mirror, state="off", reason="a \ud800 b")
    response = mirror.client.get("/reader/settings")
    assert response.status_code == 200
    assert "a ? b" in response.text


@pytest.mark.contract
@pytest.mark.parametrize("name", ["error", "snapshot_date"])
def test_settings_pages_state_with_a_lone_surrogate_answers_200(
    mirror: _Mirror, name: str
) -> None:
    path = mirror.data_dir / "state" / "pages.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"phase": "failed", name: "a \ud800 b"}), encoding="utf-8")
    response = mirror.client.get("/reader/settings")
    assert response.status_code == 200
    assert "a ? b" in response.text


@pytest.mark.contract
def test_settings_offers_the_images_choice_and_the_recheck_tool(mirror: _Mirror) -> None:
    text = mirror.client.get("/reader/settings").text
    assert 'value="on" checked> Local copies, and Wikimedia for the rest' in text
    assert 'value="local"> Local copies only' in text
    assert 'value="off"> No images' in text
    assert 'action="/reader/tools/recheck-images"' in text


@pytest.mark.contract
def test_settings_saved_images_preference_is_kept(mirror: _Mirror) -> None:
    response = mirror.client.post("/reader/settings", data={"images": "off"})
    assert response.headers["set-cookie"].startswith(f"wm_prefs={encode(Prefs(images='off'))};")


# -- the serving process's limits ---------------------------------------------------------------


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    """Every file and directory under `root` with its modification time and size."""
    return {
        str(path.relative_to(root)): (path.stat().st_mtime_ns, path.stat().st_size)
        for path in root.rglob("*")
    }


@pytest.mark.contract
def test_pages_images_and_tools_write_no_file_and_open_no_connection(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror.build_pages("Zeppelin airship")
    mirror.plant(_SMALL)
    _pages_state(mirror, phase="running", chunks_done=1, chunks_total=2)
    _publish_stats(mirror)
    before = _tree(mirror.data_dir)

    def refuse(*args: object) -> None:
        raise AssertionError("the reader tried to open a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    for url in (
        "/reader/wiki/Zeppelin_airship",
        "/reader/wiki/Zeppelin_airship?view=text",
        "/reader/settings",
    ):
        assert mirror.client.get(url).status_code == 200
    assert _image(mirror, _SMALL).status_code == 200
    assert _image(mirror, _LARGE).status_code == 302
    assert _refresh(mirror, "Zeppelin airship").status_code == 303
    assert mirror.client.post("/reader/tools/recheck-images", data={}).status_code == 303
    assert _tree(mirror.data_dir) == before


# -- addresses, names and the stylesheet --------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "title",
    [
        "Plain",
        "With some spaces",
        "AC/DC",
        "Why?",
        "100% sure",
        "C# (language)",
        "Rock & roll",
        'The "Best"',
        "It's",
        "Zürich 東京",
        "a<b>c",
    ],
)
@pytest.mark.parametrize("section", ["", "Early history", 'Why? 100% #1 & "more" é'])
def test_article_path_of_the_cleaner_equals_article_url_of_the_reader(
    title: str, section: str
) -> None:
    assert article_path(title, anchor_for(section) if section else "") == article_url(
        title, section
    )


def _template_names(attribute: str) -> set[str]:
    """Every literal value of an attribute in the templates, one word each."""
    found: set[str] = set()
    for path in TEMPLATE_DIR.glob("*.html"):
        source = re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        source = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", source)
        for value in re.findall(rf'\s{attribute}="([^"]*)"', source):
            found.update(value.split())
    return found


#: Classes the text view puts on its own elements that article content may carry too: the text
#: view holds no article markup, so there is nothing to imitate.
_SHARED_CLASSES = {"infobox", "infobox-title", "wikitable"}
#: The reader's classes that the cleaner does not list as reserved. No `wm-` name is accepted from
#: an article, which the test below checks.
_READER_WM_CLASSES = {"wm-page", "wm-images-off"}


@pytest.mark.unit
def test_every_class_in_the_templates_is_one_article_content_cannot_borrow() -> None:
    names = _template_names("class")
    assert names - RESERVED_CLASSES - _SHARED_CLASSES - _READER_WM_CLASSES == set()
    assert _SHARED_CLASSES <= ALLOWED_CLASSES
    assert not {name for name in ALLOWED_CLASSES if name.startswith("wm-")}


@pytest.mark.unit
def test_every_id_in_the_templates_is_one_article_content_cannot_take() -> None:
    # `Infobox` is the text view's anchor, where an article's own ids never are.
    assert _template_names("id") - _RESERVED_IDS == {"Infobox"}


@pytest.mark.unit
def test_no_template_turns_escaping_off() -> None:
    for path in TEMPLATE_DIR.glob("*.html"):
        source = path.read_text(encoding="utf-8")
        assert re.search(r"\|\s*safe\b|autoescape", source) is None, path.name


@pytest.mark.contract
def test_stylesheet_keeps_article_content_inside_its_box(mirror: _Mirror) -> None:
    sheet = mirror.client.get("/reader/static/reader.css").text
    (rule,) = re.findall(r"^\.wm-page \{([^}]*)\}", sheet, flags=re.MULTILINE)
    declarations = [line.strip() for line in rule.split(";") if line.strip()]
    # The later declaration wins where the browser knows it.
    assert declarations.index("overflow: hidden") + 1 == declarations.index("overflow: clip")
    # `clip` makes no formatting context of its own, so without this it would cut off a float.
    assert "display: flow-root" in declarations
    assert not [d for d in declarations if d.startswith("overflow-") or d == "overflow: visible"]
    assert len(re.findall(r"^\.wm-page \{", sheet, flags=re.MULTILINE)) == 1
