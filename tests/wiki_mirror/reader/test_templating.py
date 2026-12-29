"""Qualifies the reader's page maker: autoescaping, strict variables and the security headers.

Failure paths named here: markup in a value is escaped (in an `.html` template and in one with
any other name), an undefined variable raises instead of rendering empty, and a missing template
raises. See docs/ROADMAP.md "The reader".
"""

from __future__ import annotations

from pathlib import Path

import pytest
from jinja2 import TemplateNotFound, UndefinedError

from wiki_mirror.reader import templating

pytestmark = pytest.mark.unit


def _templates(tmp_path: Path, **files: str) -> Path:
    """Write template files into a fresh directory and return it."""
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("name", ["page.html", "page.txt"])
def test_environment_markup_in_a_value_is_escaped_whatever_the_file_name(
    tmp_path: Path, name: str
) -> None:
    env = templating.environment(_templates(tmp_path, **{name: "<p>{{ text }}</p>"}))
    html = env.get_template(name).render({"text": "<script>alert(1)</script>"})
    assert html == "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>"


def test_environment_undefined_variable_raises(tmp_path: Path) -> None:
    env = templating.environment(_templates(tmp_path, **{"page.html": "{{ missing }}"}))
    with pytest.raises(UndefinedError):
        env.get_template("page.html").render({})


def test_environment_is_built_once_per_directory(tmp_path: Path) -> None:
    assert templating.environment(tmp_path) is templating.environment(tmp_path)


def test_page_carries_every_security_header_and_its_status() -> None:
    response = templating.page("<p>gone</p>", status=404)
    assert response.status_code == 404
    assert response.media_type == "text/html"
    for header, value in templating.SECURITY_HEADERS.items():
        assert response.headers[header] == value


def test_security_headers_allow_no_script_and_no_inline_style() -> None:
    policy = templating.SECURITY_HEADERS["Content-Security-Policy"]
    assert policy.startswith("default-src 'none'")
    assert "script-src" not in policy
    assert "unsafe-inline" not in policy
    assert "style-src 'self'" in policy
    assert templating.SECURITY_HEADERS["Cache-Control"] == "no-store"


def test_render_missing_template_raises() -> None:
    with pytest.raises(TemplateNotFound):
        templating.render("no-such-template.html", {})
