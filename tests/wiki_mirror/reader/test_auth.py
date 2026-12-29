"""Qualifies the reader's sign-in: the path rules, the cookie, `next`, sign-in and sign-out.

The helpers are checked alone, and the routes through the whole app, guard included, over an empty
snapshot holder. Failure paths named here: a wrong key (401, no cookie, the key in no page or log
line), the primary key (403: it cannot sign a browser in), a body that is not a form or is too
large (400, no cookie), a cookie header that is absent, malformed or shadowed, an `Origin` from
elsewhere or unreadable, a revoked key signing out, and every open-redirect attempt on `next` (the
reader's home instead). The guard's own rules (which paths take the cookie, which posts are refused
as cross-site) are in `tests/wiki_mirror/test_api.py`.

See docs/ROADMAP.md "The reader".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from tests.fixtures.clock import FrozenClock
from tests.fixtures.wiki_mirror_fakes import API_KEY, StubServed, make_config
from wiki_mirror.api import create_app
from wiki_mirror.keys import RECHECK_SECONDS, ClientKeys, hash_key, revoke_client
from wiki_mirror.reader.auth import (
    COOKIE_MAX_AGE,
    COOKIE_NAME,
    is_cross_site,
    is_public_path,
    is_reader_path,
    keys_from_cookie,
    safe_next,
    sign_in_redirect,
)
from wiki_mirror.reader.templating import SECURITY_HEADERS

#: The key of the listed client `browser`: the primary key cannot sign a browser in.
_READER_KEY = "r" * 40

#: The sentence the sign-in page shows for each thing that can go wrong.
_SENTENCES = {
    "key": "That key was not accepted.",
    "primary": "The primary key cannot be used here.",
    "form": "The form could not be read. Go back and try again.",
}

#: Locations that must never be followed: other hosts, and paths that leave the reader.
_HOSTILE_NEXT = [
    "//evil.example",
    "https://evil.example",
    "/\\evil",
    "/reader/\\evil.example",
    "/v1/wiki/health",
    "/reader/../v1/wiki/health",
    "/reader/%2e%2e/v1/wiki/health",
    "/reader/.%2E/v1/wiki/health",
    "/reader/..?q=1",
    "/reader/..#top",
    "/reader//evil.example",
    "/reader/\t../v1",
    "/reader/x\r\nSet-Cookie: a=b",
    "/reader",
    "/readerx",
    "reader/",
    " /reader/",
    "/reader/sign-in",
    "/reader/sign-in?next=%2Freader%2F",
    "/reader/sign-out",
    "/reader/sign-out/",
    "/reader/" + "a" * 2000,
    "",
    None,
]


def _client(
    tmp_path: Path,
    *,
    key: str = _READER_KEY,
    base_url: str = "http://testserver",
    clock: Callable[[], float] | None = None,
) -> TestClient:
    """A browser-like client that does not follow redirects, over an app with no snapshot.

    Args:
        tmp_path: Holds the clients file, which lists `key` as client `browser`.
        key: The listed client's key.
        base_url: Decides the request's scheme.
        clock: The clients file's recheck clock, for a test that revokes a key.
    """
    path = tmp_path / "clients.json"
    path.write_text(json.dumps({"browser": hash_key(key)}), encoding="utf-8")
    config = make_config(tmp_path, clients_file=path)
    keys = ClientKeys(path, API_KEY) if clock is None else ClientKeys(path, API_KEY, clock=clock)
    app = create_app(config, StubServed(None), lambda: {}, keys=keys)  # type: ignore[arg-type]
    return TestClient(app, base_url=base_url, follow_redirects=False)


def _cookie_attributes(header: str) -> tuple[str, set[str]]:
    """A `Set-Cookie` header as its `name=value` pair and its attributes, lower-cased."""
    pair, *attributes = [part.strip() for part in header.split(";")]
    return pair, {attribute.lower() for attribute in attributes}


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    """Everything any logger recorded: the formatted text and every record's fields."""
    return caplog.text + "".join(str(vars(record)) for record in caplog.records)


def _shown(page: str) -> set[str]:
    """Which of the problem sentences `page` shows."""
    text = " ".join(page.split())
    return {name for name, sentence in _SENTENCES.items() if sentence in text}


# -- paths and origins ------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/reader", True),
        ("/reader/", True),
        ("/reader/wiki/Zeppelin", True),
        ("/readerx", False),
        ("/reader.json", False),
        ("/v1/reader/x", False),
        ("/", False),
        ("/mcp", False),
    ],
)
def test_is_reader_path_matches_only_the_reader_and_below(path: str, expected: bool) -> None:
    assert is_reader_path(path) is expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/reader/sign-in", True),
        ("/reader/sign-out", True),
        ("/reader/static/reader.css", True),
        ("/reader/static/img/logo.svg", True),
        ("/reader/sign-in/", False),
        ("/reader/sign-inx", False),
        ("/reader/sign-out/", False),
        ("/reader/static", False),
        ("/reader/staticx/a.css", False),
        ("/reader/static/../settings", False),
        ("/reader/", False),
        ("/static/reader.css", False),
    ],
)
def test_is_public_path_is_sign_in_sign_out_and_static_files_only(
    path: str, expected: bool
) -> None:
    assert is_public_path(path) is expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("origin", "host", "expected"),
    [
        (None, "testserver", False),
        ("http://testserver", "testserver", False),
        ("https://TestServer", "testserver", False),
        ("http://[fd00::1]:8000", "[fd00::1]:8000", False),
        ("http://evil.example", "testserver", True),
        ("http://testserver:81", "testserver", True),
        ("http://testserver", "testserver:81", True),
        ("http://testserver@evil.example", "testserver", True),
        ("null", "testserver", True),
        ("null", "", True),
        ("", "", True),
        ("http://[", "testserver", True),
    ],
)
def test_is_cross_site_compares_the_origin_with_the_host(
    origin: str | None, host: str, expected: bool
) -> None:
    assert is_cross_site(origin, host) is expected


# -- the cookie -------------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "header",
    [
        "",
        "other=1; theme=dark",
        ";;;=;",
        "wm_reader",
        "wm_reader=",
        "xwm_reader=abc",
        "wm_reader_old=abc",
    ],
)
def test_keys_from_cookie_absent_or_malformed_is_empty(header: str) -> None:
    assert keys_from_cookie(header) == ()


@pytest.mark.unit
def test_keys_from_cookie_decodes_the_reader_cookie_among_others() -> None:
    assert keys_from_cookie("theme=dark; wm_reader=a%3Bb%20c; z=1") == ("a;b c",)


@pytest.mark.unit
def test_keys_from_cookie_keeps_each_value_in_order_without_the_empty_ones() -> None:
    header = "wm_reader=first; wm_reader=; wm_reader=second"
    assert keys_from_cookie(header) == ("first", "second")


@pytest.mark.unit
def test_keys_from_cookie_stops_at_four() -> None:
    header = "; ".join(f"wm_reader=k{n}" for n in range(9))
    assert keys_from_cookie(header) == ("k0", "k1", "k2", "k3")


# -- next -------------------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "location",
    [
        "/reader/",
        "/reader/wiki/Zeppelin",
        "/reader/wiki/C%23",
        "/reader/search?q=a+b",
        "/reader/search?q=https://example.org/../x",
        "/reader/wiki/Zeppelin#History",
        "/reader/wiki/...",
    ],
)
def test_safe_next_local_reader_location_is_kept(location: str) -> None:
    assert safe_next(location) == location


@pytest.mark.unit
@pytest.mark.parametrize("location", _HOSTILE_NEXT)
def test_safe_next_open_redirect_attempt_falls_back_to_home(location: str | None) -> None:
    assert safe_next(location) == "/reader/"


@pytest.mark.unit
def test_sign_in_redirect_overlong_location_is_dropped_from_next() -> None:
    response = sign_in_redirect("/reader/" + "a" * 2000, b"")
    assert response.headers["Location"] == "/reader/sign-in"


# -- sign-in ----------------------------------------------------------------------------------


@pytest.mark.contract
def test_sign_in_with_a_valid_key_redirects_and_sets_the_cookie(tmp_path: Path) -> None:
    response = _client(tmp_path).post(
        "/reader/sign-in", data={"key": f"  {_READER_KEY}\n", "next": "/reader/search?q=a+b"}
    )
    pair, attributes = _cookie_attributes(response.headers["Set-Cookie"])
    assert (response.status_code, response.headers["Location"]) == (303, "/reader/search?q=a+b")
    assert response.headers["Cache-Control"] == "no-store"
    assert pair == f"{COOKIE_NAME}={_READER_KEY}"
    assert attributes == {
        "httponly",
        "samesite=lax",
        "path=/reader",
        f"max-age={COOKIE_MAX_AGE}",
    }


@pytest.mark.contract
def test_sign_in_over_https_marks_the_cookie_secure(tmp_path: Path) -> None:
    client = _client(tmp_path, base_url="https://testserver")
    response = client.post("/reader/sign-in", data={"key": _READER_KEY})
    _, attributes = _cookie_attributes(response.headers["Set-Cookie"])
    assert "secure" in attributes


@pytest.mark.contract
def test_sign_in_cookie_is_accepted_on_the_next_request_and_nowhere_else(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client.post("/reader/sign-in", data={"key": _READER_KEY})
    assert client.get("/reader/sign-in").headers["Location"] == "/reader/"
    assert client.get("/v1/wiki/health").status_code == 401


@pytest.mark.contract
def test_sign_in_of_a_listed_client_logs_its_name_and_no_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(tmp_path)
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/reader/sign-in", data={"key": _READER_KEY}, headers={"X-Request-ID": "req-in"}
        )
    record = next(r for r in caplog.records if getattr(r, "event", None) == "reader_sign_in")
    assert response.status_code == 303
    assert record.levelno == logging.INFO
    assert record.getMessage() == "reader sign-in request=req-in client=browser"
    assert _READER_KEY not in _logged(caplog)


@pytest.mark.contract
def test_sign_in_with_a_wrong_key_is_401_and_never_repeats_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(tmp_path)
    wrong = "wrong-" + "w" * 40
    with caplog.at_level(logging.DEBUG):
        response = client.post("/reader/sign-in", data={"key": wrong, "next": "/reader/wiki/X"})
    record = next(r for r in caplog.records if getattr(r, "event", None) == "reader_sign_in_failed")
    assert response.status_code == 401
    assert "Set-Cookie" not in response.headers
    assert _shown(response.text) == {"key"}
    # A second try still goes where the first one was headed.
    assert 'name="next" value="/reader/wiki/X"' in response.text
    assert wrong not in response.text
    assert record.levelno == logging.WARNING
    assert wrong not in _logged(caplog)


@pytest.mark.contract
def test_sign_in_with_the_primary_key_is_403_and_names_the_command(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(tmp_path)
    with caplog.at_level(logging.DEBUG):
        response = client.post("/reader/sign-in", data={"key": API_KEY, "next": "/reader/wiki/X"})
    record = next(r for r in caplog.records if getattr(r, "event", None) == "reader_sign_in_failed")
    assert response.status_code == 403
    assert "Set-Cookie" not in response.headers
    assert _shown(response.text) == {"primary"}
    assert "wiki-mirror key add reader" in response.text
    assert 'name="next" value="/reader/wiki/X"' in response.text
    assert API_KEY not in response.text
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith(" reason=primary")
    assert API_KEY not in _logged(caplog)


@pytest.mark.contract
def test_sign_in_with_no_key_field_is_401_without_a_cookie(tmp_path: Path) -> None:
    response = _client(tmp_path).post("/reader/sign-in", data={"next": "/reader/"})
    assert response.status_code == 401
    assert "Set-Cookie" not in response.headers


@pytest.mark.contract
@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/json", f'{{"key": "{_READER_KEY}"}}'),
        ("multipart/form-data; boundary=x", f"key={_READER_KEY}"),
        ("application/x-www-form-urlencoded", f"key={_READER_KEY}&next=" + "a" * 5000),
    ],
    ids=["json", "multipart", "oversized"],
)
def test_sign_in_with_an_unreadable_form_is_400_and_does_not_blame_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content_type: str, body: str
) -> None:
    client = _client(tmp_path)
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/reader/sign-in", content=body, headers={"Content-Type": content_type}
        )
    assert response.status_code == 400
    assert "Set-Cookie" not in response.headers
    assert _shown(response.text) == {"form"}
    assert _READER_KEY not in response.text
    assert any(getattr(r, "event", None) == "reader_sign_in_failed" for r in caplog.records)
    assert _READER_KEY not in _logged(caplog)


@pytest.mark.contract
def test_sign_in_with_a_key_that_needs_quoting_round_trips_through_the_cookie(
    tmp_path: Path,
) -> None:
    key = 'p@ss; word="x",\\ y=%41 é' + "k" * 20
    client = _client(tmp_path, key=key)
    response = client.post("/reader/sign-in", data={"key": key})
    pair, _ = _cookie_attributes(response.headers["Set-Cookie"])
    assert pair == f"{COOKIE_NAME}={quote(key, safe='')}"
    # The jar sends the cookie back: a signed-in browser is moved on from the sign-in page.
    assert client.get("/reader/sign-in").status_code == 303


@pytest.mark.contract
@pytest.mark.parametrize("location", [n for n in _HOSTILE_NEXT if n is not None])
def test_sign_in_post_open_redirect_attempt_lands_on_home(tmp_path: Path, location: str) -> None:
    response = _client(tmp_path).post(
        "/reader/sign-in", data={"key": _READER_KEY, "next": location}
    )
    assert (response.status_code, response.headers["Location"]) == (303, "/reader/")


@pytest.mark.contract
def test_sign_in_page_when_already_signed_in_redirects_onward(tmp_path: Path) -> None:
    client = _client(tmp_path)
    headers = {"Cookie": f"{COOKIE_NAME}={_READER_KEY}"}
    onward = client.get("/reader/sign-in?next=%2Freader%2Fwiki%2FX", headers=headers)
    hostile = client.get("/reader/sign-in?next=%2F%2Fevil.example", headers=headers)
    assert (onward.status_code, onward.headers["Location"]) == (303, "/reader/wiki/X")
    assert hostile.headers["Location"] == "/reader/"


@pytest.mark.contract
def test_sign_in_page_with_a_shadowing_cookie_first_still_sees_the_signed_in_one(
    tmp_path: Path,
) -> None:
    headers = {"Cookie": f"{COOKIE_NAME}=bad; {COOKIE_NAME}={_READER_KEY}"}
    response = _client(tmp_path).get("/reader/sign-in", headers=headers)
    assert (response.status_code, response.headers["Location"]) == (303, "/reader/")


@pytest.mark.contract
@pytest.mark.parametrize("key", ["z" * 40, API_KEY], ids=["stale", "primary"])
def test_sign_in_page_with_a_cookie_that_signs_nobody_in_shows_the_form(
    tmp_path: Path, key: str
) -> None:
    headers = {"Cookie": f"{COOKIE_NAME}={key}"}
    response = _client(tmp_path).get("/reader/sign-in?next=%2Freader%2Fwiki%2FX", headers=headers)
    assert response.status_code == 200
    assert 'name="next" value="/reader/wiki/X"' in response.text
    assert _shown(response.text) == set()


@pytest.mark.contract
@pytest.mark.parametrize(
    ("method", "request_args", "status"),
    [
        ("get", {}, 200),
        ("post", {"content": "x", "headers": {"Content-Type": "text/plain"}}, 400),
        ("post", {"data": {"key": "w" * 40}}, 401),
        ("post", {"data": {"key": API_KEY}}, 403),
        ("post", {"data": {"key": _READER_KEY}, "headers": {"Origin": "null"}}, 403),
    ],
    ids=["page", "unreadable", "wrong-key", "primary", "cross-site"],
)
def test_sign_in_answer_carries_the_request_id(
    tmp_path: Path, method: str, request_args: dict[str, Any], status: int
) -> None:
    headers = {**request_args.get("headers", {}), "X-Request-ID": "req-sign-in"}
    response = _client(tmp_path).request(
        method, "/reader/sign-in", **{**request_args, "headers": headers}
    )
    assert (response.status_code, response.headers["X-Request-ID"]) == (status, "req-sign-in")


@pytest.mark.contract
def test_sign_in_page_carries_the_security_headers_and_no_script(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/reader/sign-in")
    assert response.status_code == 200
    assert {name: response.headers[name] for name in SECURITY_HEADERS} == dict(SECURITY_HEADERS)
    for forbidden in ("<script", "<style", "style="):
        assert forbidden not in response.text


@pytest.mark.contract
def test_sign_in_page_escapes_a_hostile_next(tmp_path: Path) -> None:
    hostile = '/reader/"><script>alert(1)</script>'
    response = _client(tmp_path).get("/reader/sign-in", params={"next": hostile})
    assert "<script" not in response.text
    assert "&lt;script&gt;" in response.text


# -- sign-out ---------------------------------------------------------------------------------


def _assert_signed_out(response: Any) -> None:
    """The one answer to a sign-out: clear the cookie and go to the sign-in page."""
    pair, attributes = _cookie_attributes(response.headers["Set-Cookie"])
    assert (response.status_code, response.headers["Location"]) == (303, "/reader/sign-in")
    assert response.headers["Cache-Control"] == "no-store"
    assert pair == f'{COOKIE_NAME}=""'
    assert {"max-age=0", "path=/reader"} <= attributes


@pytest.mark.contract
def test_sign_out_clears_the_cookie_and_redirects_to_sign_in(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client.post("/reader/sign-in", data={"key": _READER_KEY})
    _assert_signed_out(client.post("/reader/sign-out"))
    # The browser dropped it, so the sign-in page shows the form again.
    assert client.get("/reader/sign-in").status_code == 200


@pytest.mark.contract
def test_sign_out_with_a_revoked_key_still_clears_the_cookie(
    tmp_path: Path, frozen_clock: FrozenClock
) -> None:
    client = _client(tmp_path, clock=frozen_clock.monotonic)
    client.post("/reader/sign-in", data={"key": _READER_KEY})
    revoke_client(tmp_path / "clients.json", "browser")
    frozen_clock.advance(RECHECK_SECONDS + 1)
    _assert_signed_out(client.post("/reader/sign-out"))


@pytest.mark.contract
def test_sign_out_with_no_cookie_clears_the_cookie_and_redirects(tmp_path: Path) -> None:
    _assert_signed_out(_client(tmp_path).post("/reader/sign-out"))
