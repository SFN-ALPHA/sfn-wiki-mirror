"""The one grammar for the address of a Wikimedia image the mirror will serve.

Shared by the article cleaner (`pagehtml`, at build time), the reader's image route (in the API
process) and the image fetcher (its own process), so all three agree on what an address may be.
Pure functions over the standard library; nothing here does I/O.

See docs/ROADMAP.md "Phase 2: real pages".

Non-obvious constraints:

* **Validation is on the percent-decoded path**, decoded exactly once, so `%2F` or `%2E%2E` can
  never smuggle a segment past the shape.
* **A query on a source URL is dropped**, never refused and never kept: Wikipedia's HTML carries
  tracking tags there, and no address written here has a query.
* **A decoded name holding a percent-escape (`%XX`) is refused.** MediaWiki allows no such file
  name, and accepting one would make `from_local` ambiguous: a web framework hands it the path
  already decoded, and decoding that again would name a different file.
* **Every URL is built from validated parts** and quoted with one safe set, so the result holds no
  quote, angle bracket, space or comma and can go into an attribute, a `srcset` included, as it is.
* **An SVG original is never served** (`content_type` is None): it is a document format that can
  hold script.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final
from urllib.parse import quote, unquote

__all__ = [
    "MEDIA_PREFIX",
    "STANDARD_WIDTHS",
    "MediaRef",
    "cache_key",
    "content_type",
    "from_local",
    "from_source",
    "local_url",
    "upstream_url",
]

#: Where the reader serves images from.
MEDIA_PREFIX: Final = "/reader/media/"

#: The only thumbnail widths Wikimedia serves; any other (`220px-`) answers 400.
STANDARD_WIDTHS: Final = (20, 40, 60, 120, 250, 330, 500, 960, 1280, 1920, 3840)

_HOSTS: Final = frozenset({"upload", "thumb"})
_PROJECTS: Final = frozenset({"commons", "en"})

#: An image address as Wikipedia's HTML writes it. Only the host is case-insensitive, and only
#: over ASCII (Unicode case folding would let a Kelvin sign spell the `k`). The host is followed
#: at once by the path, so a port or userinfo cannot match. A raw `?` can only begin a query (in
#: a file name it arrives as `%3F`); the query is matched and not captured. No `#` anywhere.
#: December 2026's HTML tags every image address with `?utm_source=...`; Wikimedia serves the same
#: bytes without it.
_SOURCE: Final = re.compile(
    r"(?:https?:)?//(?i:(upload|thumb)\.wikimedia\.org)/wikipedia/(commons|en)/([^?#]+)"
    r"(?:\?[^#]*)?",
    re.ASCII,
)

#: MediaWiki's two hashed directories: `H/HH`, the second starting with the first.
_HASHED: Final = re.compile(r"([0-9a-f])/\1[0-9a-f]")

#: A thumbnail's file name as (prefix, width, rest): `250px-X.jpg`, `lossy-page1-250px-X.tif.jpg`,
#: and a language variant of a drawing, `langzh-hans-250px-X.svg.png`.
_THUMB_NAME: Final = re.compile(r"((?:[a-z][a-z-]*-)?(?:page[0-9]+-)?)([0-9]{1,5})(px-.+)")

#: What no decoded path segment may hold: separators, `#`, controls, line separators, and lone
#: surrogates (which are not UTF-8). `?` is not here: MediaWiki allows it in a file name, and
#: `_encode` writes it as `%3F`.
_FORBIDDEN: Final = re.compile(r"[/\\#\x00-\x1f\x7f\u2028\u2029\ud800-\udfff]")

_PERCENT_ESCAPE: Final = re.compile(r"%[0-9A-Fa-f]{2}")

#: Longest file name, in characters (MediaWiki caps titles at 240 bytes).
_MAX_NAME: Final = 240

#: Types a browser only ever draws; SVG is left out on purpose (module docstring).
_CONTENT_TYPES: Final[Mapping[str, str]] = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}


@dataclass(frozen=True, slots=True)
class MediaRef:
    """One validated image address; make one with `from_source` or `from_local` only.

    Attributes:
        host: "upload" or "thumb" (`upload.wikimedia.org`, `thumb.wikimedia.org`).
        project: "commons" or "en".
        path: The DECODED path after `/wikipedia/<project>/`.
    """

    host: str
    project: str
    path: str


def from_source(src: str) -> MediaRef | None:
    """Read an `<img src>` or `srcset` URL from Wikipedia's HTML.

    Accepts `//host/...`, `https://host/...` and `http://host/...` for the two Wikimedia image
    hosts, and a path `/wikipedia/<commons|en>/...` of an original (`H/HH/Name`) or a thumbnail
    (`thumb/H/HH/Name/ThumbName`). A query is dropped, so a tracking tag is never passed on; a
    fragment is refused.

    Args:
        src: The URL as written; percent-encoding of the path is decoded once.

    Returns:
        The address, without any query, a non-standard thumbnail width moved up to the next
        standard one (above the largest, down to it); None for anything else.
    """
    match = _SOURCE.fullmatch(src)
    if match is None:
        return None
    host, project, encoded = match.groups()
    path = _decode(encoded)
    ref = None if path is None else _ref(host.lower(), project, path)
    if ref is None:
        return None
    standard = _standard(ref)
    # Validated again: a wider number can push a name past the length limit.
    return ref if standard == ref else _ref(ref.host, ref.project, standard.path)


def from_local(rest: str) -> MediaRef | None:
    """Read what follows `MEDIA_PREFIX` in a request path, decoded or percent-encoded.

    Args:
        rest: `<host>/<project>/<path>`, as `local_url` writes it or as a framework decodes it.
            The path alone, without the request's query string: a `?` here is part of a name.

    Returns:
        The address; None when it is not one `from_source` could have produced. A non-standard
        thumbnail width is refused, not corrected: the cleaner never writes one.
    """
    decoded = _decode(rest)
    if decoded is None:
        return None
    host, _, tail = decoded.partition("/")
    project, _, path = tail.partition("/")
    ref = _ref(host, project, path)
    if ref is None or _standard(ref) != ref:
        return None
    return ref


def local_url(ref: MediaRef) -> str:
    """The reader's address for an image: `/reader/media/<host>/<project>/<encoded path>`."""
    return f"{MEDIA_PREFIX}{ref.host}/{ref.project}/{_encode(ref.path)}"


def upstream_url(ref: MediaRef) -> str:
    """Where Wikimedia serves the image, over https."""
    return f"https://{ref.host}.wikimedia.org/wikipedia/{ref.project}/{_encode(ref.path)}"


def content_type(ref: MediaRef) -> str | None:
    """The type to serve the image as, by the last segment's extension, in any case.

    Returns:
        The media type, or None when the image is not servable from the box (SVG originals and
        everything that is not JPEG, PNG, GIF or WebP).
    """
    _, dot, extension = ref.path.rpartition("/")[2].rpartition(".")
    return _CONTENT_TYPES.get(extension.lower()) if dot else None


def cache_key(ref: MediaRef) -> str:
    """The name the image is cached under: the SHA-256 hex of `<host>/<project>/<path>`."""
    return hashlib.sha256(f"{ref.host}/{ref.project}/{ref.path}".encode()).hexdigest()


def _encode(path: str) -> str:
    """Percent-encode a decoded path, keeping only `/` and the unreserved characters."""
    return quote(path, safe="/")


def _decode(encoded: str) -> str | None:
    """Percent-decode once; None when the bytes are not UTF-8."""
    try:
        return unquote(encoded, errors="strict")
    except UnicodeDecodeError:
        return None


def _ref(host: str, project: str, path: str) -> MediaRef | None:
    """A ref for a decoded path of one of the two shapes; None otherwise. Widths are not checked."""
    if host not in _HOSTS or project not in _PROJECTS:
        return None
    segments = path.split("/")
    if len(segments) == 3:
        first, second, *names = segments
    elif len(segments) == 5 and segments[0] == "thumb":
        _, first, second, *names = segments
    else:
        return None
    if _HASHED.fullmatch(f"{first}/{second}") is None or not all(map(_is_name, names)):
        return None
    if len(names) == 2 and _THUMB_NAME.fullmatch(names[1]) is None:
        return None
    return MediaRef(host, project, path)


def _is_name(name: str) -> bool:
    """Whether a decoded segment may be a file name (module docstring)."""
    return (
        0 < len(name) <= _MAX_NAME
        and name not in (".", "..")
        and _FORBIDDEN.search(name) is None
        and _PERCENT_ESCAPE.search(name) is None
    )


def _standard(ref: MediaRef) -> MediaRef:
    """The same address at a standard width; an original is returned unchanged."""
    if not ref.path.startswith("thumb/"):
        return ref
    folder, _, name = ref.path.rpartition("/")
    match = _THUMB_NAME.fullmatch(name)
    if match is None:  # not reachable for a ref `_ref` made
        return ref
    prefix, digits, rest = match.groups()
    width = next((w for w in STANDARD_WIDTHS if w >= int(digits)), STANDARD_WIDTHS[-1])
    return replace(ref, path=f"{folder}/{prefix}{width}{rest}")
