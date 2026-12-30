"""Qualifies `reader.prefs`: the preferences cookie written and read back.

Failure paths named: no cookie, another service's cookies, an unknown value, a missing field,
garbage, too many fields and an oversized value, each of which gives defaults and never raises.
"""

from __future__ import annotations

import re
from itertools import product

import pytest

from wiki_mirror.reader.prefs import (
    IMAGE_CHOICES,
    READER_MODES,
    RESULT_COUNTS,
    TEXT_SIZES,
    THEMES,
    Prefs,
    encode,
    prefs_from_form,
    read_prefs,
)

pytestmark = pytest.mark.unit

_DARK = Prefs(theme="dark", text_size="large", mode="hybrid", results=10)


@pytest.mark.parametrize("header", ["", "wm_reader=abc"])
def test_read_prefs_without_the_cookie_gives_the_defaults(header: str) -> None:
    assert read_prefs(header) == Prefs("auto", "normal", "auto", 20)


def test_read_prefs_every_valid_value_round_trips() -> None:
    for values in product(THEMES, TEXT_SIZES, READER_MODES, RESULT_COUNTS, IMAGE_CHOICES):
        prefs = Prefs(*values)
        assert read_prefs(f"wm_prefs={encode(prefs)}") == prefs


def test_prefs_images_are_on_for_a_new_browser() -> None:
    assert Prefs().images == "on"


@pytest.mark.parametrize("value", ["", "ON", "none", "remote"])
def test_prefs_from_form_unknown_images_value_is_on(value: str) -> None:
    assert prefs_from_form({"images": value}).images == "on"


@pytest.mark.parametrize("mode", ["auto", "lexical", "semantic", "hybrid"])
def test_prefs_from_form_known_mode_is_kept(mode: str) -> None:
    assert prefs_from_form({"mode": mode}).mode == mode


def test_prefs_from_form_unknown_mode_is_automatic() -> None:
    assert prefs_from_form({"mode": "psychic"}).mode == "auto"


def test_encode_value_needs_no_cookie_quoting() -> None:
    assert re.fullmatch(r"[A-Za-z0-9_.~%-]+", encode(_DARK))


def test_read_prefs_cookie_among_others_is_found() -> None:
    assert read_prefs(f"a=1; wm_prefs={encode(_DARK)}; wm_reader=key") == _DARK


@pytest.mark.parametrize(
    ("name", "value"),
    [("theme", "pink"), ("text_size", "huge"), ("mode", "psychic"), ("results", "500")],
)
def test_prefs_from_form_unknown_value_takes_that_fields_default(name: str, value: str) -> None:
    fields = {"theme": "dark", "text_size": "large", "mode": "hybrid", "results": "10"}
    prefs = prefs_from_form({**fields, name: value})
    assert getattr(prefs, name) == getattr(Prefs(), name)
    assert sum(getattr(prefs, n) != getattr(Prefs(), n) for n in fields) == 3


def test_read_prefs_missing_fields_take_their_defaults() -> None:
    assert read_prefs("wm_prefs=theme%3Ddark") == Prefs(theme="dark")


@pytest.mark.parametrize(
    "header",
    [
        "wm_prefs=",
        "wm_prefs",
        "wm_prefs=%%%%",
        'wm_prefs="',
        "wm_prefs=%ff%fe%00",
        "=;;;=",
        "wm_prefs=theme%3D" + "%26".join(["a%3D1"] * 12),
        "wm_prefs=theme%3Ddark%26" + "%26".join(["x%3D1"] * 10),
    ],
    ids=["empty", "no_equals", "percents", "quote", "bytes", "separators", "junk", "many"],
)
def test_read_prefs_garbage_gives_the_defaults(header: str) -> None:
    assert read_prefs(header) == Prefs()


def test_read_prefs_oversized_value_is_ignored() -> None:
    assert read_prefs("wm_prefs=theme%3Ddark%26x%3D" + "y" * 1000) == Prefs()


def test_prefs_from_form_unknown_fields_are_ignored() -> None:
    assert prefs_from_form({"theme": "light", "admin": "1"}) == Prefs(theme="light")
