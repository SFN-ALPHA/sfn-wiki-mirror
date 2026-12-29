"""The reader's browser sign-in: the cookie, the paths it opens, and the sign-in and out routes.

How it fits: `api._Guard` calls the helpers here to decide who reaches `/reader/`, and
`api.create_app` includes the router from `build_auth_router`. The routes check a key with
`keys.ClientKeys.authenticate`, read the posted form with `reader.forms.read_form` and make the
page with `reader.templating.render`.

Design pointer: docs/ROADMAP.md "The reader".

Non-obvious constraints:

* **A browser cannot send a bearer header on a click**, so a cookie stands in for it, on
  `/reader` paths and nowhere else. The cookie holds the client key itself (there is no session
  store: this process writes nothing), so a revoked key stops working at once, and whoever holds
  the cookie holds the key.
* **The primary key cannot sign a browser in.** It cannot be revoked (`wiki-mirror key revoke`)
  and every agent's configuration holds it, so it must not sit in a browser. As a bearer header it
  works as everywhere else.
* **Plain HTTP is expected.** The service runs on a LAN without TLS, so the cookie is `Secure` only
  when the request itself came over https; a `Secure` cookie would never come back over http.
* **Cookies are shared by every service on the host name**, whatever its port, so another one can
  set a `wm_reader` cookie that the browser sends ahead of ours. Each is tried (`keys_from_cookie`).
* **Sign-in, sign-out and the static files need no key** (`is_public_path`). Another site cannot
  post to them in a person's browser: the guard refuses a mismatched `Origin` (`is_cross_site`).
* **`next` is attacker-controlled** (any link can carry it), so `safe_next` lets through only a
  location inside the reader.
* A key is never logged, written back into a page or put in a URL.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Final, Literal
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Request, Response
from starlette.responses import HTMLResponse, RedirectResponse

from wiki_mirror.keys import PRIMARY_CLIENT, ClientKeys
from wiki_mirror.reader.forms import FormError, read_form
from wiki_mirror.reader.templating import render

#: The cookie that holds a signed-in browser's client key, percent-encoded.
COOKIE_NAME: Final = "wm_reader"

#: Seconds a browser keeps the cookie: thirty days, so a person signs in about once a month.
#: Revoking the key ends it sooner.
COOKIE_MAX_AGE: Final = 30 * 24 * 60 * 60

#: Where a person lands when nothing safer was asked for.
HOME_PATH: Final = "/reader/"

#: The sign-in page and the form's target.
SIGN_IN_PATH: Final = "/reader/sign-in"

#: Where the sign-out button posts.
SIGN_OUT_PATH: Final = "/reader/sign-out"

#: The stylesheet and other fixed files.
STATIC_PREFIX: Final = "/reader/static/"

#: The reader's root: the cookie's `Path`, so a browser never sends it to `/v1` or `/mcp`.
_READER_ROOT: Final = "/reader"

#: The most `wm_reader` cookies tried on one request. A browser sends one per path and domain that
#: set one, so ours and a few shadowing ones are possible; each costs a comparison with every
#: stored key, so a request does not get to choose how many.
_MAX_COOKIE_KEYS: Final = 4

#: The longest `next` kept. A reader URL with a long title or question is a few hundred
#: characters.
_MAX_NEXT_CHARS: Final = 2000

#: What stays unencoded when a decoded path is encoded again (RFC 3986 path characters).
_PATH_SAFE: Final = "/:@!$&'()*+,;="

#: Why the sign-in page is shown again; the template holds the sentence for each.
_Problem = Literal["key", "primary", "form"]

logger = logging.getLogger("wiki_mirror.reader.auth")


def is_reader_path(path: str) -> bool:
    """Whether `path` belongs to the reader: `/reader` itself or anything below it.

    Args:
        path: The request's percent-decoded path.
    """
    return path == _READER_ROOT or path.startswith(HOME_PATH)


def is_public_path(path: str) -> bool:
    """Whether `path` is served with no key: sign-in, sign-out and the static files.

    Sign-out is here so that a browser holding a revoked key can still drop its cookie.

    Args:
        path: The request's percent-decoded path.
    """
    if path in (SIGN_IN_PATH, SIGN_OUT_PATH):
        return True
    # A `..` segment is never public: no route normalises a path today, but a keyless prefix must
    # not be a way to name something outside itself, whatever comes to serve the files.
    return path.startswith(STATIC_PREFIX) and ".." not in path.split("/")


def is_cross_site(origin: str | None, host: str) -> bool:
    """Whether a request was posted by a page from somewhere other than this service.

    A browser names the posting page in `Origin`, which a page cannot forge. A client that is not a
    browser sends none, and has no one else's cookie to lend.

    Args:
        origin: The `Origin` header, or None when there is none.
        host: The `Host` header: the name and port the request was sent to.

    Returns:
        True when `Origin` is present and its host and port are not `host`; `null` (a sandboxed or
        local page) and an unreadable value count as elsewhere.
    """
    if origin is None:
        return False
    try:
        source = urlsplit(origin).netloc
    except ValueError:
        return True
    return not source or source.lower() != host.lower()


def keys_from_cookie(cookie_header: str) -> tuple[str, ...]:
    """The keys the reader's cookies carry in a raw `Cookie` header.

    Args:
        cookie_header: The header as sent, possibly empty and possibly holding other cookies.

    Returns:
        The percent-decoded value of each `wm_reader` cookie in the order sent, empty ones left
        out, at most `_MAX_COOKIE_KEYS` of them.
    """
    found: list[str] = []
    for pair in cookie_header.split(";"):
        name, separator, value = pair.partition("=")
        if separator and name.strip() == COOKIE_NAME and value.strip():
            found.append(unquote(value.strip()))
            if len(found) == _MAX_COOKIE_KEYS:
                break
    return tuple(found)


def client_from_cookie(keys: ClientKeys, cookie_header: str) -> str | None:
    """The client the reader's cookie signs a request in as, or None.

    The one reading of the cookie, shared by the guard and the sign-in page so they cannot
    disagree about who is signed in (which would redirect one to the other for ever).

    Args:
        keys: Who may call.
        cookie_header: The raw `Cookie` header.

    Returns:
        The client of the first cookie that authenticates as a listed one. The primary key in a
        cookie counts for nothing (module docstring).
    """
    for key in keys_from_cookie(cookie_header):
        client = keys.authenticate(key)
        if client is not None and client != PRIMARY_CLIENT:
            return client
    return None


def safe_next(candidate: str | None) -> str:
    """Where to send a person after sign-in: `candidate` if it is inside the reader.

    This is the open-redirect defence, so it rejects what a browser would read as another host or
    as a path outside the reader, instead of trying to repair it.

    Args:
        candidate: A location from a query string or a form, percent-encoded as in a URL.

    Returns:
        `candidate` unchanged when it is a local reader location, otherwise `HOME_PATH`.
    """
    if candidate is None or len(candidate) > _MAX_NEXT_CHARS or not candidate.startswith(HOME_PATH):
        return HOME_PATH
    # Browsers read a backslash as a slash, and drop tabs and newlines before parsing.
    if "\\" in candidate or any(unicodedata.category(char) == "Cc" for char in candidate):
        return HOME_PATH
    path = re.split(r"[?#]", candidate, maxsplit=1)[0]
    # Each segment is decoded first because browsers treat `%2e%2e` as `..`.
    if "//" in path or any(unquote(segment) == ".." for segment in path.split("/")):
        return HOME_PATH
    # Sending a person who just signed in back to sign-in or sign-out would be a loop.
    if unquote(path).rstrip("/") in (SIGN_IN_PATH, SIGN_OUT_PATH):
        return HOME_PATH
    return candidate


def sign_in_redirect(path: str, query_string: bytes) -> RedirectResponse:
    """The answer to a browser that asked for a reader page with no key.

    Args:
        path: The request's path as the server decoded it.
        query_string: The raw query string.

    Returns:
        A 303 to the sign-in page, carrying `next` when `safe_next` accepts what was asked for.
    """
    # The server percent-decoded the path, so encode it again: a `?` or `#` in a title would
    # otherwise cut the location short.
    target = quote(path, safe=_PATH_SAFE)
    if query_string:
        target = f"{target}?{query_string.decode('latin-1')}"
    if safe_next(target) != target:
        return _redirect(SIGN_IN_PATH)
    return _redirect(f"{SIGN_IN_PATH}?next={quote(target, safe='')}")


def _redirect(location: str) -> RedirectResponse:
    """A 303 that no cache keeps: each depends on, sets or clears the cookie."""
    return RedirectResponse(location, status_code=303, headers={"Cache-Control": "no-store"})


def _set_cookie(response: Response, request: Request, value: str, max_age: int) -> None:
    """Set or clear the reader's cookie on `response`.

    Setting and clearing share this so the name and `Path` cannot differ, which would leave the
    old cookie in the browser.

    Args:
        response: The response that carries the `Set-Cookie` header.
        request: The request answered; its scheme decides `Secure`.
        value: The percent-encoded key, or `""` to clear.
        max_age: Seconds to keep it; 0 removes it.
    """
    response.set_cookie(
        COOKIE_NAME,
        value,
        max_age=max_age,
        path=_READER_ROOT,
        # Plain HTTP on a LAN is the normal deployment; see the module docstring.
        secure=request.url.scheme == "https",
        httponly=True,
        # Not `strict`: that would show the sign-in form to a signed-in person who followed a link
        # here from another site or app. `lax` still withholds the cookie from another site's
        # posts and subresources.
        samesite="lax",
    )


def _sign_in_page(target: str, *, problem: _Problem | None = None) -> HTMLResponse:
    """The sign-in form, with the status that goes with what went wrong.

    Args:
        target: Where to go after sign-in, already passed through `safe_next`.
        problem: Why the last attempt was refused, or None for a first visit.
    """
    status = {None: 200, "form": 400, "key": 401, "primary": 403}[problem]
    return render("sign_in.html", {"next": target, "problem": problem}, status=status)


def _log_failure(request_id: str, reason: str) -> None:
    """Log a refused sign-in.

    Args:
        request_id: The request's id.
        reason: A fixed word or sentence; never anything derived from what was posted.
    """
    logger.warning(
        "reader sign-in failed request=%s reason=%s",
        request_id,
        reason,
        extra={
            "component": "reader",
            "event": "reader_sign_in_failed",
            "request_id": request_id,
            "reason": reason,
        },
    )


def build_auth_router(keys: ClientKeys) -> APIRouter:
    """The sign-in and sign-out routes.

    Args:
        keys: Who may sign in: the listed clients the guard accepts, not the primary key.

    Returns:
        A router for `api.create_app` to include. The guard lets these routes through without a
        key.
    """
    router = APIRouter()

    @router.get(SIGN_IN_PATH)
    def sign_in_form(request: Request) -> Response:
        """The sign-in form, or straight on for a browser that is already signed in."""
        target = safe_next(request.query_params.get("next"))
        if client_from_cookie(keys, request.headers.get("cookie", "")) is not None:
            return _redirect(target)
        return _sign_in_page(target)

    @router.post(SIGN_IN_PATH)
    async def sign_in(request: Request) -> Response:
        """Check the posted key: set the cookie and go on, or show the form again."""
        request_id: str = request.state.request_id
        try:
            fields = await read_form(request)
        except FormError as unreadable:
            # The reason is one of `forms`' fixed sentences, never anything that was posted.
            _log_failure(request_id, str(unreadable))
            return _sign_in_page(HOME_PATH, problem="form")
        target = safe_next(fields.get("next"))
        key = fields.get("key", "").strip()
        client = keys.authenticate(key)
        if client is None:
            _log_failure(request_id, "key")
            return _sign_in_page(target, problem="key")
        if client == PRIMARY_CLIENT:
            _log_failure(request_id, "primary")
            return _sign_in_page(target, problem="primary")
        logger.info(
            "reader sign-in request=%s client=%s",
            request_id,
            client,
            extra={
                "component": "reader",
                "event": "reader_sign_in",
                "request_id": request_id,
                "client": client,
            },
        )
        response = _redirect(target)
        # Encoded so that no key, however it was made, can break the header or add an attribute.
        _set_cookie(response, request, quote(key, safe=""), COOKIE_MAX_AGE)
        return response

    @router.post(SIGN_OUT_PATH)
    def sign_out(request: Request) -> Response:
        """Clear the cookie and go to the sign-in page, whether or not its key still works."""
        response = _redirect(SIGN_IN_PATH)
        _set_cookie(response, request, "", 0)
        return response

    return router
