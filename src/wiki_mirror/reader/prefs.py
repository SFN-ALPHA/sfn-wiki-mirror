"""A browser's reader preferences, kept in a cookie so that nothing is written on the box.

How it fits: `reader.pages` reads them for every page it renders and every image it answers
(`read_prefs`), and the settings form saves them (`prefs_from_form`, `set_prefs_cookie`);
`templates/base.html` turns theme, text size and "no images" into attributes and a class the
stylesheet keys on.

Design pointer: docs/ROADMAP.md "The reader".

Non-obvious constraints:

* **The cookie is untrusted input.** Anyone can send anything: a field that is missing, unknown
  or malformed takes its default, and nothing here raises.
* **Every value is one of a fixed set**, so what a page shows or a search uses is never a string
  a client made up.
* **Not a credential.** It grants nothing; a form posted from another site to change it is
  refused by the guard like any cross-site post to the reader (`api._Guard`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Final
from urllib.parse import parse_qs, quote, unquote, urlencode

from starlette.requests import Request, cookie_parser
from starlette.responses import Response

from wiki_mirror.search import SEARCH_MODES

__all__ = [
    "AUTO_MODE",
    "IMAGE_CHOICES",
    "PREFS_COOKIE",
    "READER_MODES",
    "RESULT_COUNTS",
    "TEXT_SIZES",
    "THEMES",
    "Prefs",
    "encode",
    "prefs_from_form",
    "read_prefs",
    "set_prefs_cookie",
]

#: The cookie's name.
PREFS_COOKIE: Final = "wm_prefs"

#: Seconds a browser keeps it: one year.
_MAX_AGE: Final = 365 * 24 * 60 * 60

#: The longest cookie value read. An encoded `Prefs` is under 100 characters.
_MAX_VALUE_CHARS: Final = 256

#: The most fields read from the cookie; `Prefs` has five.
_MAX_FIELDS: Final = 8

#: `auto` follows the system's light or dark setting.
THEMES: Final = ("auto", "light", "dark")
TEXT_SIZES: Final = ("small", "normal", "large")
#: Results on a search page; 20 is the most the API allows (`SearchBody.limit`).
RESULT_COUNTS: Final = (10, 20)
#: The reader's own search method, which picks the best one it can run. It is not one of
#: `search.SEARCH_MODES`: the API and MCP do not offer it.
AUTO_MODE: Final = "auto"
#: Every search method the reader accepts, in a URL or a preference.
READER_MODES: Final = (AUTO_MODE, *SEARCH_MODES)
#: Where an article's images may come from: the box's copies and Wikimedia for the rest (`on`),
#: the box's copies only (`local`), or nowhere (`off`) (docs/ROADMAP.md, "Phase 3: images").
IMAGE_CHOICES: Final = ("on", "local", "off")


@dataclass(frozen=True, slots=True)
class Prefs:
    """One browser's preferences; the defaults are what a new browser gets."""

    theme: str = "auto"
    text_size: str = "normal"
    #: The method of a search whose URL names none; `auto` lets the reader choose.
    mode: str = AUTO_MODE
    #: Results on a search page.
    results: int = 20
    #: One of `IMAGE_CHOICES`.
    images: str = "on"


def prefs_from_form(fields: Mapping[str, str]) -> Prefs:
    """Preferences from named values, each replaced by its default unless it is a known one.

    Args:
        fields: Field name to value, as a form or the cookie carries them; others are ignored.
    """
    default = Prefs()
    theme = fields.get("theme", "")
    text_size = fields.get("text_size", "")
    mode = fields.get("mode", "")
    images = fields.get("images", "")
    results = {str(count): count for count in RESULT_COUNTS}
    return Prefs(
        theme=theme if theme in THEMES else default.theme,
        text_size=text_size if text_size in TEXT_SIZES else default.text_size,
        mode=mode if mode in READER_MODES else default.mode,
        results=results.get(fields.get("results", ""), default.results),
        images=images if images in IMAGE_CHOICES else default.images,
    )


def read_prefs(cookie_header: str) -> Prefs:
    """The preferences a request's `Cookie` header carries.

    Args:
        cookie_header: The raw header, empty when there is none.

    Returns:
        What `wm_prefs` says, with defaults for whatever it does not say properly.
    """
    value = cookie_parser(cookie_header).get(PREFS_COOKIE, "")
    if len(value) > _MAX_VALUE_CHARS:
        return Prefs()
    try:
        fields = parse_qs(unquote(value), max_num_fields=_MAX_FIELDS)
    except ValueError:
        # Too many fields: not a cookie this service wrote.
        return Prefs()
    return prefs_from_form({name: values[0] for name, values in fields.items()})


def encode(prefs: Prefs) -> str:
    """The cookie value: url-encoded pairs, percent-encoded again.

    The second pass leaves no `=` or `&`, which the standard library would otherwise wrap the
    value in quotes for.
    """
    return quote(urlencode(asdict(prefs)), safe="")


def set_prefs_cookie(response: Response, request: Request, prefs: Prefs) -> None:
    """Have the browser keep `prefs`.

    Args:
        response: The response that carries the `Set-Cookie` header.
        request: The request answered; its scheme decides `Secure`.
        prefs: What to keep.
    """
    response.set_cookie(
        PREFS_COOKIE,
        encode(prefs),
        max_age=_MAX_AGE,
        path="/reader",
        # Plain HTTP on a LAN is the normal deployment (`reader.auth`), and a browser would drop
        # a `Secure` cookie sent over it.
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="lax",
    )
