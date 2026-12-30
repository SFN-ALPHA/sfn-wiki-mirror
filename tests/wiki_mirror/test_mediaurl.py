"""Qualifies the image address grammar: what is accepted, what is refused, and the round trips."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import unquote

import pytest
from selectolax.lexbor import LexborHTMLParser

from wiki_mirror.mediaurl import (
    MEDIA_PREFIX,
    STANDARD_WIDTHS,
    MediaRef,
    cache_key,
    content_type,
    from_local,
    from_source,
    local_url,
    upstream_url,
)

THUMB = "//upload.wikimedia.org/wikipedia/commons/thumb/0/0c/Name.svg/40px-Name.svg.png"
ORIGINAL = "//upload.wikimedia.org/wikipedia/en/a/ab/Name.jpg"


def _original(name: str) -> str:
    return f"//upload.wikimedia.org/wikipedia/commons/0/0c/{name}"


@pytest.mark.unit
@pytest.mark.parametrize(
    "src",
    [
        THUMB,
        "https:" + THUMB,
        "http:" + THUMB,
        THUMB.replace("upload.wikimedia.org", "Upload.WikiMedia.ORG"),
        THUMB.replace("upload.", "thumb."),
        ORIGINAL,
    ],
)
def test_from_source_wikimedia_image_url_returns_a_ref(src: str) -> None:
    assert from_source(src) is not None


@pytest.mark.unit
def test_from_source_thumbnail_url_splits_into_host_project_and_decoded_path() -> None:
    ref = from_source(
        "//thumb.wikimedia.org/wikipedia/commons/thumb/0/0c/A%28b%29.svg/40px-A%28b%29.svg.png"
    )
    assert ref == MediaRef("thumb", "commons", "thumb/0/0c/A(b).svg/40px-A(b).svg.png")


@pytest.mark.unit
@pytest.mark.parametrize(
    "src",
    [
        "",
        "data:image/png;base64,AAAA",
        "javascript:alert(1)",
        "/wikipedia/commons/a/ab/Name.jpg",
        "upload.wikimedia.org/wikipedia/commons/a/ab/Name.jpg",
        "ftp://upload.wikimedia.org/wikipedia/commons/a/ab/Name.jpg",
        " https:" + ORIGINAL,
        "//evil.example/wikipedia/commons/a/ab/Name.jpg",
        "//upload.wikimedia.org.evil.example/wikipedia/commons/a/ab/Name.jpg",
        "//upload.wikimedia.org./wikipedia/commons/a/ab/Name.jpg",
        "//upload.wikimedia.org:443/wikipedia/commons/a/ab/Name.jpg",
        "//user@upload.wikimedia.org/wikipedia/commons/a/ab/Name.jpg",
        "//evil.example@upload.wikimedia.org/wikipedia/commons/a/ab/Name.jpg",
        "//upload.wiki\N{KELVIN SIGN}edia.org/wikipedia/commons/a/ab/Name.jpg",
        "//wikimedia.org/api/rest_v1/media/math/render/svg/abc",
        "//maps.wikimedia.org/img/osm-intl,1,2,3,100x100.png",
        "//upload.wikimedia.org/wikipedia/de/a/ab/Name.jpg",
        "//upload.wikimedia.org/wikipedia/Commons/a/ab/Name.jpg",
        ORIGINAL + "#x",
        ORIGINAL + "?x=1#y",
        ORIGINAL + "#y?x=1",
        "?x=1",
    ],
)
def test_from_source_other_scheme_host_project_or_fragment_returns_none(src: str) -> None:
    assert from_source(src) is None


_TRACKING = "?utm_source=en.wikipedia.org&utm_campaign=parser&utm_content=thumbnail"


@pytest.mark.unit
@pytest.mark.parametrize("query", [_TRACKING, "?", "?a=1?b=2", "?x=/../%2F%FF", "?width=9999px"])
@pytest.mark.parametrize("src", [THUMB, ORIGINAL])
def test_from_source_query_is_dropped_and_never_written(src: str, query: str) -> None:
    ref = from_source(src + query)
    assert ref == from_source(src)
    assert ref is not None
    assert "?" not in local_url(ref) + upstream_url(ref)


@pytest.mark.unit
def test_from_source_encoded_question_mark_stays_in_the_name_and_a_raw_one_starts_a_query() -> None:
    ref = from_source(_original("What%3F.jpg") + _TRACKING)
    assert ref is not None
    assert ref.path == "0/0c/What?.jpg"
    assert upstream_url(ref).endswith("/0/0c/What%3F.jpg")


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "Name.jpg",
        "a/Name.jpg",
        "a/ba/Name.jpg",
        "A/AB/Name.jpg",
        "g/gg/Name.jpg",
        "a/ab/Name.jpg/more",
        "a/ab/",
        "archive/a/ab/Name.jpg",
        "transcoded/a/ab/Name.ogg/Name.ogg.mp3",
        "temp/a/ab/Name.jpg",
        "thumb/a/ab/Name.jpg",
        "thumb/a/ab/Name.jpg/Name.jpg",
        "thumb/a/ab/Name.jpg/px-Name.jpg",
        "thumb/a/ab/Name.jpg/123456px-Name.jpg",
        "thumb/a/ab/Name.jpg/250px-",
        "thumb/a/ab/Name.jpg/\N{ARABIC-INDIC DIGIT TWO}px-Name.jpg",
        "a/ab/.",
        "a/ab/..",
        "a/ab/%2E%2E",
        "a/ab/a%2Fb.jpg",
        "thumb/a/ab/..%2F..%2Fx/250px-y.jpg",
        "a/ab/a%5Cb.jpg",
        "a/ab/a%23b.jpg",
        "a/ab/a%00b.jpg",
        "a/ab/a%0Ab.jpg",
        "a/ab/a%7Fb.jpg",
        "a/ab/a%E2%80%A8b.jpg",
        "a/ab/a%E2%80%A9b.jpg",
        "a/ab/a%FFb.jpg",
        "a/ab/a\ud800b.jpg",
        "a/ab/a%252Fb.jpg",
        "a/ab/" + "n" * 241,
    ],
)
def test_from_source_path_outside_the_two_shapes_returns_none(path: str) -> None:
    assert from_source("//upload.wikimedia.org/wikipedia/commons/" + path) is None


@pytest.mark.unit
def test_from_source_name_of_240_characters_is_accepted() -> None:
    assert from_source(_original("n" * 240)) is not None


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "250px-X.jpg",
        "page1-250px-X.pdf.jpg",
        "lossy-page1-250px-X.tif.jpg",
        "langfr-250px-X.svg.png",
        "langzh-hans-250px-X.svg.png",
    ],
)
def test_from_source_prefixed_thumbnail_names_are_accepted(name: str) -> None:
    ref = from_source(f"//upload.wikimedia.org/wikipedia/commons/thumb/0/0c/X/{name}")
    assert ref is not None
    assert ref.path.endswith("/" + name)


@pytest.mark.unit
@pytest.mark.parametrize("prefix", ["langzh-hans-", "lossy-page1-", "page1-"])
def test_from_source_prefixed_thumbnail_snapping_rewrites_only_the_width(prefix: str) -> None:
    base = "//upload.wikimedia.org/wikipedia/commons/thumb/0/0c/X/"
    ref = from_source(f"{base}{prefix}220px-220px-X.svg.png")
    assert ref is not None
    assert ref.path == f"thumb/0/0c/X/{prefix}250px-220px-X.svg.png"


@pytest.mark.unit
@pytest.mark.parametrize(
    "path", ["0/0c/What%3F.jpg", "thumb/0/0c/What%3F.jpg/250px-What%3F.jpg"]
)
def test_from_source_question_mark_in_a_name_round_trips_as_percent_3f(path: str) -> None:
    ref = from_source("//upload.wikimedia.org/wikipedia/commons/" + path)
    assert ref is not None
    assert "?" in ref.path
    tail = local_url(ref)[len(MEDIA_PREFIX) :]
    assert tail == "upload/commons/" + path
    assert from_local(tail) == ref
    assert from_local(unquote(tail)) == ref
    assert upstream_url(ref) == "https://upload.wikimedia.org/wikipedia/commons/" + path


@pytest.mark.unit
@pytest.mark.parametrize(
    ("asked", "served"),
    [
        (0, 20),
        (21, 40),
        (220, 250),
        (251, 330),
        (440, 500),
        (3840, 3840),
        (4000, 3840),
        (99999, 3840),
    ],
)
def test_from_source_non_standard_width_moves_to_a_standard_one(asked: int, served: int) -> None:
    base = "//upload.wikimedia.org/wikipedia/commons/thumb/0/0c/X.tif/lossy-page1-"
    ref = from_source(f"{base}{asked}px-X.tif.jpg")
    assert ref is not None
    assert ref.path == f"thumb/0/0c/X.tif/lossy-page1-{served}px-X.tif.jpg"


@pytest.mark.unit
def test_from_source_original_named_like_a_thumbnail_is_left_alone() -> None:
    ref = from_source(_original("220px-Example.jpg"))
    assert ref is not None
    assert ref.path == "0/0c/220px-Example.jpg"


@pytest.mark.unit
def test_from_source_width_that_grows_a_name_past_the_limit_returns_none() -> None:
    name = "5px-" + "n" * 236
    assert from_source(f"//upload.wikimedia.org/wikipedia/commons/thumb/0/0c/X/{name}") is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "Plain.jpg",
        "With%20space.jpg",
        "%22quoted%22%20%3Ctag%3E.png",
        "100%25.jpg",
        "%C3%A9t%C3%A9%2C%20%26%20co%27s.jpg",
        "a%3Ab%40c.gif",
    ],
)
def test_from_local_accepts_both_the_encoded_and_the_decoded_local_url(name: str) -> None:
    ref = from_source(_original(name))
    assert ref is not None
    tail = local_url(ref)[len(MEDIA_PREFIX) :]
    assert from_local(tail) == ref
    assert from_local(unquote(tail)) == ref


@pytest.mark.unit
def test_local_url_and_upstream_url_encode_every_delimiter_and_quote() -> None:
    ref = from_source(_original("%22a%22%20%3Cb%3E%27c%27%2C%26%25%20%C3%A9.png"))
    assert ref is not None
    encoded = "0/0c/%22a%22%20%3Cb%3E%27c%27%2C%26%25%20%C3%A9.png"
    assert local_url(ref) == "/reader/media/upload/commons/" + encoded
    assert upstream_url(ref) == "https://upload.wikimedia.org/wikipedia/commons/" + encoded


@pytest.mark.unit
@pytest.mark.parametrize(
    "rest",
    [
        "",
        "upload",
        "upload/commons",
        "maps/commons/a/ab/Name.jpg",
        "upload/de/a/ab/Name.jpg",
        "upload/commons/../en/a/ab/Name.jpg",
        "upload/commons/a/ab/%2E%2E",
        "upload/commons/a/ab/a%2Fb.jpg",
        "upload/commons/a/ab/Name.jpg#x",
        "upload/commons/a/ab/a%FF.jpg",
        "/upload/commons/a/ab/Name.jpg",
        "upload/commons/thumb/a/ab/Name.jpg/220px-Name.jpg",
        "upload/commons/thumb/a/ab/Name.jpg/0250px-Name.jpg",
    ],
)
def test_from_local_bad_host_project_shape_or_width_returns_none(rest: str) -> None:
    assert from_local(rest) is None


_DECEMBER_FILE = Path(__file__).resolve().parents[1] / "fixtures" / "wme" / "records_2026_12.ndjson"


@pytest.mark.unit
def test_from_source_every_image_address_of_the_december_records_is_accepted() -> None:
    addresses = []
    for line in _DECEMBER_FILE.read_text(encoding="utf-8").splitlines():
        for image in LexborHTMLParser(json.loads(line)["article_body"]["html"]).css("img"):
            candidates = (image.attributes.get("srcset") or "").split(", ")
            addresses += [image.attributes["src"] or ""]
            addresses += [candidate.split()[0] for candidate in candidates if candidate]
    ours = [a for a in addresses if a.startswith(("//thumb.", "//upload."))]
    assert any("?utm_" in address for address in ours)
    assert any(address.startswith("//thumb.wikimedia.org/") for address in ours)
    assert any(address.startswith("//upload.wikimedia.org/wikipedia/en/") for address in ours)
    for address in ours:
        ref = from_source(address)
        assert ref is not None, address
        assert ref == from_source(address.partition("?")[0])
        assert "utm_" not in local_url(ref) + upstream_url(ref)


@pytest.mark.unit
def test_standard_widths_are_the_ones_wikimedia_serves() -> None:
    assert STANDARD_WIDTHS == (20, 40, 60, 120, 250, 330, 500, 960, 1280, 1920, 3840)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("a.jpg", "image/jpeg"),
        ("a.JPEG", "image/jpeg"),
        ("a.Png", "image/png"),
        ("a.gif", "image/gif"),
        ("a.webp", "image/webp"),
        ("a.svg", None),
        ("a.tif", None),
        ("a.html", None),
        ("png", None),
    ],
)
def test_content_type_goes_by_the_last_extension(name: str, kind: str | None) -> None:
    assert content_type(MediaRef("upload", "commons", f"a.png/{name}")) == kind


@pytest.mark.unit
def test_cache_key_is_the_sha256_of_host_project_and_path() -> None:
    ref = MediaRef("upload", "commons", "0/0c/\N{LATIN SMALL LETTER E WITH ACUTE}.jpg")
    wanted = "upload/commons/0/0c/\N{LATIN SMALL LETTER E WITH ACUTE}.jpg".encode()
    assert cache_key(ref) == hashlib.sha256(wanted).hexdigest()
