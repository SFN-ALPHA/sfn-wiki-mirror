"""The reader's one way to make a page: an autoescaped template plus the security headers.

How it fits: every reader route (`reader.auth`, `reader.pages`) answers through `render`, so no
route builds HTML by hand and no page can leave without its headers. Templates live in
`reader/templates/`, the stylesheet and other fixed files in `reader/static/`.

Design pointer: docs/ROADMAP.md "The reader" (untrusted text).

Non-obvious constraints:

* **Autoescaping is on for every template, whatever its file name.** Wikipedia text is untrusted
  and reaches every page; a template that needs raw HTML must not exist in Phase 1.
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


def page(html: str, *, status: int = 200) -> HTMLResponse:
    """Wrap finished HTML in a response that carries `SECURITY_HEADERS`.

    Args:
        html: The whole document, already escaped by a template.
        status: The HTTP status; an error page keeps the status the API would give.
    """
    return HTMLResponse(html, status_code=status, headers=dict(SECURITY_HEADERS))


def render(name: str, context: Mapping[str, object], *, status: int = 200) -> HTMLResponse:
    """Render the template `name` from `TEMPLATE_DIR` into a page.

    Args:
        name: The template's file name, for instance `article.html`.
        context: The values the template uses. Strings are escaped on output; pass data, never
            HTML.
        status: The HTTP status of the page.

    Raises:
        jinja2.TemplateNotFound: No such template.
        jinja2.UndefinedError: The template uses a name `context` does not hold.
    """
    return page(environment().get_template(name).render(context), status=status)
