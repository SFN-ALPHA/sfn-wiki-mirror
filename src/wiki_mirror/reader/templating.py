"""The reader's one way to make a page: an autoescaped template plus the security headers.

How it fits: every reader route (`reader.auth`, `reader.pages`) answers through `render`, so no
route builds HTML by hand and no page can leave without its headers. Templates live in
`reader/templates/`, the stylesheet and other fixed files in `reader/static/`.

Design pointer: docs/ROADMAP.md "The reader" (untrusted text) and "Phase 2: real pages".

Non-obvious constraints:

* **Autoescaping is on for every template, whatever its file name.** Wikipedia text is untrusted
  and reaches every page. One value is given to a template as markup: an article's stored page,
  which `pagehtml` rebuilt from an allow-list and `reader.pages` wraps in `Markup` at one place,
  for `page.html`. No template switches escaping off (no `safe` filter, no `autoescape` block).
* **The policy is chosen from `Policy`, never passed in.** Only the page view of an article may
  load images from Wikimedia, and only while the browser's images preference asks for it.
* **An undefined variable is an error** (`StrictUndefined`), so a renamed context key fails a test
  instead of rendering an empty string.
* **The Content-Security-Policy forbids scripts, inline styles and `style` attributes.** A
  template styles through classes in the stylesheet; a `style="..."` attribute is silently
  ignored by the browser.
* **Pages are never cached** (`no-store`): they sit behind a sign-in, and the back button after a
  sign-out must not show them.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Final

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse

#: Where the page templates are.
TEMPLATE_DIR: Final = Path(__file__).parent / "templates"

#: Where the stylesheet and other fixed files are, served under `/reader/static/`.
STATIC_DIR: Final = Path(__file__).parent / "static"

#: Sent with every reader page. The policy starts from nothing and allows only what the pages
#: use: the reader's own stylesheet, its own images, and forms that post back to itself. No
#: script source is allowed at all, so text from Wikipedia cannot run even if an escaping bug let
#: markup through.
SECURITY_HEADERS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
    }
)

#: `SECURITY_HEADERS` with Wikimedia's two media hosts admitted as image sources, and nothing else
#: changed. A browser applies `img-src` to the target of a redirect too, so without the two hosts
#: an image the box has no copy of could not be shown.
_WIKIMEDIA_IMAGE_HEADERS: Final[Mapping[str, str]] = MappingProxyType(
    {
        **SECURITY_HEADERS,
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'self'; "
            "img-src 'self' https://upload.wikimedia.org https://thumb.wikimedia.org; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
    }
)


class Policy(Enum):
    """Which headers a page is sent with.

    A route picks one of these cases. It cannot pass a header or a policy string, so nothing in a
    request can shape the headers.
    """

    #: Every page but the one below.
    STRICT = "strict"
    #: The page view of an article while the browser's images preference is `on`.
    WIKIMEDIA_IMAGES = "wikimedia-images"


#: The headers of each case.
_HEADERS: Final[Mapping[Policy, Mapping[str, str]]] = MappingProxyType(
    {Policy.STRICT: SECURITY_HEADERS, Policy.WIKIMEDIA_IMAGES: _WIKIMEDIA_IMAGE_HEADERS}
)


@cache
def environment(directory: Path = TEMPLATE_DIR) -> Environment:
    """The template environment for `directory`, built once per directory.

    Args:
        directory: Where the templates are; tests pass their own.

    Returns:
        An environment with autoescaping on for every template and undefined variables as errors.
    """
    return Environment(
        loader=FileSystemLoader(directory),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def page(html: str, *, status: int = 200, policy: Policy = Policy.STRICT) -> HTMLResponse:
    """Wrap finished HTML in a response that carries a page's security headers.

    Args:
        html: The whole document, already escaped by a template.
        status: The HTTP status; an error page keeps the status the API would give.
        policy: Which headers; `SECURITY_HEADERS` unless said otherwise.
    """
    return HTMLResponse(html, status_code=status, headers=dict(_HEADERS[policy]))


def render(
    name: str,
    context: Mapping[str, object],
    *,
    status: int = 200,
    policy: Policy = Policy.STRICT,
) -> HTMLResponse:
    """Render the template `name` from `TEMPLATE_DIR` into a page.

    Args:
        name: The template's file name, for instance `article.html`.
        context: The values the template uses. Strings are escaped on output; pass data, never
            HTML (the one exception is named in the module docstring).
        status: The HTTP status of the page.
        policy: Which headers the page is sent with.

    Raises:
        jinja2.TemplateNotFound: No such template.
        jinja2.UndefinedError: The template uses a name `context` does not hold.
    """
    return page(environment().get_template(name).render(context), status=status, policy=policy)
