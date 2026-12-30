"""Qualifies the article cleaner: each allow-list rule, its refusals, and an independent audit.

The cleaner is a security control, so its output is judged by `audit`, which re-parses it with
lexbor against allow-lists written out again here and shares no code with the module under test.
It runs over the eight real records, over hand-written attacks and over seeded mutations of the
records. See docs/ROADMAP.md "Phase 2: real pages".
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from pathlib import Path

import pytest
from selectolax.lexbor import LexborHTMLParser, LexborNode

from wiki_mirror.pagehtml import (
    ALLOWED_CLASSES,
    CLEANER_VERSION,
    MIN_SERVED_CLEANER_VERSION,
    RESERVED_CLASSES,
    CleanPage,
    Section,
    article_path,
    clean_page,
)

Records = dict[str, dict[str, object]]

ORIGINAL_SRC = "//upload.wikimedia.org/wikipedia/commons/a/ab/X.jpg"

TITLES = (
    "Acoustic Sessions",
    "Acontista cayennensis",
    "Adaptive beamformer",
    "1963 NHRA Winternationals",
    "2018\N{EN DASH}19 England Korfball League",
    "2018 in Lithuania",
    "1947\N{EN DASH}48 Klass B season",
    "1765 in Great Britain",
)

SPARSE = "Sparse matrix"
UNION = "Electrical, Electronic, Telecommunications and Plumbing Union"
DECEMBER = (SPARSE, UNION)
ALL_TITLES = TITLES + DECEMBER

_DECEMBER_FILE = Path(__file__).resolve().parents[1] / "fixtures" / "wme" / "records_2026_12.ndjson"


@pytest.fixture(scope="module")
def records(wme_records: Records) -> Records:
    """The October records and the two December ones, keyed by title."""
    lines = _DECEMBER_FILE.read_text(encoding="utf-8").splitlines()
    return wme_records | {record["name"]: record for record in map(json.loads, lines)}


# ---------------------------------------------------------------------------
# The audit: its own allow-lists, on purpose.
# ---------------------------------------------------------------------------



def _words(listing: str) -> frozenset[str]:
    return frozenset(listing.split())


_HTML_ELEMENTS = _words(
    "p br hr div span section h2 h3 h4 h5 h6 ul ol li dl dt dd table caption thead tbody tfoot "
    "tr th td colgroup col a b i em strong small big sub sup u s del ins mark cite q blockquote "
    "pre code kbd samp var abbr dfn time bdi bdo wbr ruby rt rp figure figcaption img center "
    "details summary math"
)
_MATH_ELEMENTS = _words(
    "math semantics mrow mi mo mn ms mtext mspace msup msub msubsup mfrac msqrt mroot mstyle "
    "munder mover munderover mtable mtr mtd mpadded mphantom menclose mmultiscripts mprescripts "
    "none merror"
)
_COMMON = frozenset({"class", "id", "lang", "dir"})
_EXTRA = {
    "a": {"href", "rel"},
    "img": {"src", "srcset", "width", "height", "alt", "loading", "decoding"},
    "abbr": {"title"},
    "dfn": {"title"},
    "span": {"title"},
    "td": {"title", "colspan", "rowspan"},
    "th": {"title", "colspan", "rowspan", "scope"},
    "col": {"span"},
    "colgroup": {"span"},
    "ol": {"start", "reversed", "type"},
    "li": {"value"},
    "time": {"datetime"},
}
_MATH_ATTRIBUTES = _words(
    "display alttext mathvariant displaystyle scriptlevel stretchy fence separator lspace rspace "
    "columnalign rowspacing columnspacing accent accentunder linethickness"
)
_RESERVED = _words(
    "skip-link site-header wordmark wordmark-name wordmark-note search-form header-search "
    "visually-hidden site-nav page home home-title home-tagline home-search muted search-page "
    "alert search-method notice results result result-title tag result-section result-snippet "
    "result-score settings-page settings-form status signin signin-error signin-form lab-page "
    "lab-form lab-columns lab-column lab-results error-page figure-caption table-scroll "
    "table-note toc toc-side toc-inline toc-title article article-header tagline redirected note "
    "article-footer categories article-layout has-toc"
)
_OWN_CLASSES = frozenset({"wm-navbox", "wm-ta-left", "wm-ta-center", "wm-ta-right"})
_RESERVED_IDS = frozenset({"header-q", "reader-content", "home-q", "lab-q", "key"})
_HREF = re.compile(r"/reader/wiki/.*|#.*|https?://.+")


def _walk(root: LexborNode) -> list[tuple[LexborNode, bool]]:
    """Every node below `root` with whether it is inside a `math` element, in document order."""
    found: list[tuple[LexborNode, bool]] = []
    stack = [(root.child, False)]
    while stack:
        node, in_math = stack.pop()
        if node is None:
            continue
        stack.append((node.next, in_math))
        found.append((node, in_math))
        stack.append((node.child, in_math or node.tag == "math"))
    return found


def _document(html: str) -> LexborHTMLParser:
    """`html` inside a box with a marker after it, as a page would hold it."""
    return LexborHTMLParser(
        '<!DOCTYPE html><html><head></head><body><div id="audit-box">'
        f'{html}<span id="audit-end"></span></div></body></html>'
    )


def _elements(html: str) -> list[LexborNode]:
    """The elements of a cleaned fragment, the audit's box and marker left out."""
    box = _document(html).body.child  # type: ignore[union-attr]
    return [
        node
        for node, _ in _walk(box)  # type: ignore[arg-type]
        if node.tag[0] != "-" and node.attributes.get("id") != "audit-end"
    ]


def _tally(html: str) -> tuple[int, int]:
    """The start tags a fragment writes, and the elements a browser finds when it reads it.

    Text and attribute values are escaped, so every `<` before a letter is a start tag. A browser
    that closes an element early re-creates the formatting around what follows (more elements),
    and one that ignores a start tag finds fewer.
    """
    return len(re.findall(r"<[A-Za-z]", html)), len(_elements(html))


def audit(html: str) -> list[str]:
    """Everything in a cleaned fragment that should not be there; empty when it is safe."""
    problems: list[str] = []
    tree = _document(html)
    body, head, root = tree.body, tree.head, tree.root
    assert body is not None
    assert head is not None
    assert root is not None
    box = body.child
    assert box is not None
    if body.attributes or root.attributes or head.child is not None:
        problems.append("reached the document's head, body or root")
    if box.next is not None:
        problems.append("broke out of its container")
    last = box.last_child
    if last is None or last.attributes.get("id") != "audit-end":
        problems.append("left an element open over what follows")
    ids: Counter[str] = Counter()
    for node, in_math in _walk(box):
        tag = node.tag
        if tag == "-text" or node.attributes.get("id") == "audit-end":
            continue
        allowed_tags = _MATH_ELEMENTS if in_math else _HTML_ELEMENTS
        if tag not in allowed_tags:
            problems.append(f"element {tag} (math={in_math})")
            continue
        math = in_math or tag == "math"
        allowed = _MATH_ATTRIBUTES if math else _COMMON | _EXTRA.get(tag, set())
        for name, value in node.attributes.items():
            text = value or ""
            if name not in allowed or name.startswith("on") or name == "style":
                problems.append(f"attribute {name} on {tag}")
            if "javascript:" in "".join(text.split()).lower():
                problems.append(f"javascript: in {name}")
            if name == "href" and not _HREF.fullmatch(text):
                problems.append(f"href {text!r}")
            if name == "src" and not text.startswith("/reader/media/"):
                problems.append(f"src {text!r}")
            if name == "srcset":
                for candidate in text.split(", "):
                    if not candidate.startswith("/reader/media/"):
                        problems.append(f"srcset {candidate!r}")
            if name == "class":
                for token in text.split():
                    if token in _RESERVED or (
                        token.startswith("wm-") and token not in _OWN_CLASSES
                    ):
                        problems.append(f"class {token}")
            if name == "id":
                ids[text] += 1
                if text.startswith("mw") or text in _RESERVED_IDS:
                    problems.append(f"id {text!r}")
    problems.extend(f"id {name!r} used {count} times" for name, count in ids.items() if count > 1)
    written, found = _tally(html)
    if written != found:
        problems.append(f"wrote {written} elements, a browser finds {found}")
    return problems


def _clean(html: str) -> str:
    return clean_page(html).html


def _body(record: dict[str, object]) -> str:
    return record["article_body"]["html"]  # type: ignore[index, no-any-return]


# ---------------------------------------------------------------------------
# Attacks. Each must clean to something the audit passes.
# ---------------------------------------------------------------------------

ADVERSARIAL = (
    "<script>alert(1)</script>",
    "<p>a<script src=//evil.example/x.js></script>b</p>",
    "<table><script>alert(1)</script><tr><td>x</td></tr></table>",
    "<head><script>alert(1)</script></head><body><p>x</p></body><script>alert(2)</script>",
    "<style>@import url(//evil.example/x.css);</style><p style='background:url(x)'>y</p>",
    "<p onclick=alert(1) onmouseover='alert(2)' ONLOAD=alert(3)>x</p>",
    "<div onfocus=alert(1) tabindex=0 autofocus contenteditable>x</div>",
    "<a href='javascript:alert(1)'>a</a>",
    "<a href='JaVaScRiPt:alert(1)'>a</a>",
    "<a href='   javascript:alert(1)'>a</a>",
    "<a href='java\tscr\nipt:alert(1)'>a</a>",
    "<a href='java\x00script:alert(1)'>a</a>",
    "<a href='&#106;avascript&colon;alert(1)'>a</a>",
    "<a href='&#x6A;ava&Tab;script:alert(1)'>a</a>",
    "<a href='data:text/html,<script>alert(1)</script>'>a</a>",
    "<a href='vbscript:msgbox(1)'>a</a>",
    "<a href='mailto:a@example.org'>a</a>",
    "<a href=''>a</a>",
    "<a href='//'>a</a>",
    "<a href='https://[evil'>a</a>",
    "<a href='https://exa\N{FULLWIDTH SOLIDUS}mple.org/'>a</a>",
    '<a href=\'https://example.org/"><script>alert(1)</script>\'>a</a>',
    "<a href='./../settings'>a</a>",
    "<a href='./%2E%2E/settings'>a</a>",
    "<a href='./\"><script>alert(1)</script>'>a</a>",
    "<img src=x onerror=alert(1)>",
    "<img src='data:image/svg+xml,<svg onload=alert(1)>'>",
    "<img src='//upload.wikimedia.org/wikipedia/commons/a/ab/X.png' onerror=alert(1) "
    "srcset='javascript:alert(1) 2x, x 1x' alt='\"><script>alert(1)</script>'>",
    "<image src=x onerror=alert(1)>",
    "<svg><script>alert(1)</script></svg>",
    "<svg><a xlink:href='javascript:alert(1)'><text>x</text></a></svg>",
    "<svg><p><style><img src=x onerror=alert(1)></style></p></svg>",
    "<math><mtext><table><mglyph><style><!--</style>"
    '<img title="--&gt;&lt;img src=1 onerror=alert(1)&gt;">',
    "<math><annotation-xml encoding='text/html'><script>alert(1)</script></annotation-xml></math>",
    "<math><mi><a href='javascript:alert(1)'>x</a></mi></math>",
    "<math href='javascript:alert(1)'><mrow xlink:href='javascript:alert(1)'>x</mrow></math>",
    "<math><mi></p><img src=x onerror=alert(1)></mi></math>",
    "<noscript><p title='</noscript><img src=x onerror=alert(1)>'>x</p></noscript>",
    "<template><img src=x onerror=alert(1)></template>",
    "<base href='//evil.example/'><meta http-equiv=refresh content='0;url=javascript:alert(1)'>",
    "<iframe srcdoc='<script>alert(1)</script>'></iframe>",
    "<form action='//evil.example/'><input name=key><button formaction=javascript:alert(1)>",
    "<object data='javascript:alert(1)'><p>x</p></object><embed src='javascript:alert(1)'>",
    "<plaintext><script>alert(1)</script>",
    "<xmp><script>alert(1)</script></xmp>",
    "<textarea></textarea><textarea><img src=x onerror=alert(1)></textarea>",
    "<p>x<title><img src=x onerror=alert(1)></title></p>",
    "<!-- --> <img src=x onerror=alert(1)> <!-- -->",
    "<!--><script>alert(1)</script>--><!-- a --!><script>alert(2)</script>",
    '<span title=\'"><script>alert(1)</script>\' lang=\'"><script>\'>x</span>',
    "<div class='wm-navbox wm-evil site-header signin-form toc'>x</div>",
    "<h2 id='reader-content'>A</h2><h2 id='key'>B</h2><h2 id='key'>C</h2>"
    "<span id='cite_note-1'>x</span><span id='cite_note-1'>y</span>",
    "<ul><li>a<details><li>b</li></details></li></ul>",
    "<ul><li><div><aside><li>b</li></aside></div></li></ul>",
    "<dl><dd><div><nav><dt>b</dt></nav></div></dd></dl>",
    "<h2>a<span><h3>b</h3></span></h2>",
    "</div></div></p></li></table><div>x",
    "<div class=navbox><div class=navbox-title></summary><script>alert(1)</script></div></div>",
    "<p><a href='./X'><div><a href='./Y'>y</a></div></a></p>",
    "<b><p>x</b>y</p><i><table><i>z",
    "<body onload=alert(1)><html onclick=alert(1)><p>x</p>",
    "<frameset onload=alert(1)><frame src='javascript:alert(1)'>",
    "<p><a href='https://evil.example/'><math><mstyle scriptlevel=\"-14\">"
    "<mtext>&#8195;&#8195;</mtext></mstyle></math></a></p>",
    "<p><b lang=a><i lang=b><span class=navbox>x</span><marquee><div>y</div>",
    "<p><b lang=a><i lang=b><table><div>x</div><div>y</div>",
    "<a href='./X'><table><tbody><tr><td><a href='./Y'>y</a></td></tr></tbody></table></a>",
    "<table><tr><td colspan='&#28;5' rowspan='&#31;'>x</td></tr></table>",
    "<pre><span>\nx</span></pre>",
)


@pytest.mark.unit
@pytest.mark.parametrize("attack", ADVERSARIAL)
def test_clean_page_adversarial_input_passes_the_audit(attack: str) -> None:
    out = _clean(attack)
    assert audit(out) == []
    assert "<script" not in out.lower()
    assert "onerror" not in out.lower()


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad",
    [
        "<p onclick=x>a</p>",
        "<p style=x>a</p>",
        "<a href='javascript:x'>a</a>",
        "<img src='//evil.example/a.png'>",
        "<iframe></iframe>",
        "<p class=site-header>a</p>",
        "<p id=mwAB>a</p>",
        "<math><a href='#a'>a</a></math>",
        "</div><p>a</p>",
        "<p><a href='#a'>open",
        "<p><b><div>x</div></b></p>",
    ],
)
def test_audit_unsafe_fragment_is_reported(bad: str) -> None:
    assert audit(bad) != []


# ---------------------------------------------------------------------------
# Text, elements and depth.
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("source", ["", "<frameset></frameset>"])
def test_clean_page_empty_or_bodiless_document_returns_an_empty_page(source: str) -> None:
    assert clean_page(source) == CleanPage("", (), 0)


@pytest.mark.unit
def test_clean_page_string_with_no_body_tag_is_still_cleaned() -> None:
    assert _clean("plain words") == "plain words"


@pytest.mark.unit
def test_clean_page_text_is_escaped() -> None:
    assert _clean("<p>a &lt;b&gt; &amp; \"c\"</p>") == '<p>a &lt;b&gt; &amp; "c"</p>'


@pytest.mark.unit
def test_clean_page_control_characters_are_removed_from_text_and_values() -> None:
    assert _clean("<p title=x>a&#1;b\x0cc\td\x00</p><abbr title='e&#2;f'>g</abbr>") == (
        '<p>abc\td</p><abbr title="ef">g</abbr>'
    )


@pytest.mark.unit
def test_clean_page_lone_surrogate_does_not_raise() -> None:
    out = _clean("<p title='\udfff'>a\ud800b <a href='./\ud800'>c</a></p>")
    out.encode("utf-8")
    assert audit(out) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "tag",
    [
        "script", "style", "template", "noscript", "iframe", "object", "svg", "canvas", "audio",
        "video", "picture", "map", "form", "button", "select", "datalist", "output", "fieldset",
        "legend", "dialog", "xmp", "noembed", "noframes", "textarea", "title", "listing", "marquee",
    ],
)  # fmt: skip
def test_clean_page_dropped_element_goes_with_its_content(tag: str) -> None:
    assert _clean(f"<p>a</p><{tag}>secret</{tag}><p>b</p>") == "<p>a</p><p>b</p>"


@pytest.mark.unit
@pytest.mark.parametrize("tag", ["font", "nobr", "wiki-chart", "label", "main", "details"])
def test_clean_page_unknown_element_keeps_only_its_children(tag: str) -> None:
    assert _clean(f"<div><{tag} class=nowrap><i>x</i></{tag}></div>") == "<div><i>x</i></div>"


@pytest.mark.unit
def test_clean_page_comment_is_dropped() -> None:
    assert _clean("<p>a<!-- secret -->b</p>") == "<p>ab</p>"


@pytest.mark.unit
def test_clean_page_h1_is_written_as_h2() -> None:
    assert _clean("<h1>T</h1>") == '<h2 id="T">T</h2>'


@pytest.mark.unit
def test_clean_page_void_elements_have_no_end_tag() -> None:
    source = "<p>a<br>b<wbr>c</p><hr><table><colgroup><col></colgroup></table>"
    assert _clean(source) == source


def _text_of_pre(html: str) -> str:
    node = _document(html).css_first("pre")
    assert node is not None
    return node.text()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("source", "text"),
    [
        ("<pre>x</pre>", "x"),
        ("<pre>\nx</pre>", "x"),
        ("<pre>\n\nx</pre>", "\nx"),
        ("<pre><span>\nx</span></pre>", "\nx"),
        ("<pre><!-- c -->\nx</pre>", "\nx"),
    ],
)
def test_clean_page_pre_keeps_its_leading_newline(source: str, text: str) -> None:
    once = _clean(source)
    assert once == f"<pre>\n{text}</pre>"
    assert _text_of_pre(once) == text
    assert _clean(once) == once


@pytest.mark.unit
def test_clean_page_span_and_a_left_without_attributes_are_not_written() -> None:
    assert _clean("<p><span style='color:red'>a</span><a name=x>b</a></p>") == "<p>ab</p>"


@pytest.mark.unit
def test_clean_page_repeated_list_item_through_a_dropped_element_is_not_written() -> None:
    out = _clean("<ul><li>a<details><li>b</li></details></li></ul>")
    assert out == "<ul><li>ab</li></ul>"
    out = _clean("<dl><dd>a<nav><dt>b</dt></nav></dd></dl>")
    assert out == "<dl><dd>ab</dd></dl>"


@pytest.mark.unit
def test_clean_page_ruby_annotation_is_written_only_directly_inside_ruby() -> None:
    source = "<ruby>a<rp>(</rp><rt>b</rt><rp>)</rp></ruby>"
    assert _clean(source) == source
    out = _clean("<ul><li><ruby><ul><li><div><rt>c</rt></div></li></ul></ruby></li></ul>")
    assert out == "<ul><li><ruby><ul><li><div>c</div></li></ul></ruby></li></ul>"
    assert audit(out) == []


@pytest.mark.unit
def test_clean_page_list_item_in_a_table_cell_inside_a_list_item_is_written() -> None:
    source = "<ul><li><table><tbody><tr><td><li>x</li></td></tr></tbody></table></li></ul>"
    assert _clean(source) == source


@pytest.mark.unit
def test_clean_page_list_item_in_a_wrapped_navbox_inside_a_list_item_is_written() -> None:
    # The unwritten `nav` is why the parser keeps both items; the `<details>` is why a browser does.
    out = _clean("<ul><li><div class=navbox><nav><li>x</li></nav></div></li></ul>")
    assert out == (
        '<ul><li><details class="wm-navbox"><summary>Navigation</summary>'
        '<div class="navbox"><li>x</li></div></details></li></ul>'
    )
    assert audit(out) == []


@pytest.mark.unit
def test_clean_page_list_item_in_a_heading_inside_a_list_item_is_written() -> None:
    out = _clean("<ul><li><h2><li>x</li></h2></li></ul>")
    assert out == '<ul><li><h2 id="x"><li>x</li></h2></li></ul>'
    assert audit(out) == []


@pytest.mark.unit
def test_clean_page_nested_lists_keep_their_items() -> None:
    source = "<ul><li>a<ul><li>b</li></ul></li></ul><dl><dd><dl><dd>c</dd></dl></dd></dl>"
    assert _clean(source) == source


@pytest.mark.contract
@pytest.mark.parametrize(("tag", "written"), [("div", 300), ("b", 8)])
def test_clean_page_five_thousand_nested_elements_are_cut_off(tag: str, written: int) -> None:
    out = _clean(f"<{tag}>" * 5000 + "deep<script>secret</script>")
    assert out.count(f"<{tag}>") == written
    assert "deep" in out
    assert "secret" not in out
    assert audit(out) == []


@pytest.mark.unit
def test_clean_page_formatting_elements_are_written_eight_deep_at_most() -> None:
    out = _clean("<p>" + "<i><b><big>" * 4 + "x<span class=nowrap>y</span>")
    assert out == (
        "<p>" + "<i><b><big>" * 2 + '<i><b>x<span class="nowrap">y</span>'
        "</b></i>" + "</big></b></i>" * 2 + "</p>"
    )
    siblings = "<b>a</b>" * 20
    assert _clean(siblings) == siblings


# The reviewer's amplification inputs: many unclosed formatting elements, then many blocks.
_BOLD = "".join(f"<b lang=a{i}>" for i in range(290))


@pytest.mark.contract
@pytest.mark.parametrize(
    ("source", "most"),
    [
        ("<!DOCTYPE html><p>" + _BOLD + "<span class=navbox>x</span>" * 2000, 2_100),
        ("<!DOCTYPE html><p>" + _BOLD + "<marquee>" + "<div>x</div>" * 2000, 100),
        ("<p>" + _BOLD + "<table>" + "<div>x</div>" * 2000, 20_000),
        ("<!DOCTYPE html><p>" + _BOLD + "<div>x</div>" * 2000, 20_000),
    ],
    ids=["navbox-on-a-span", "marquee", "table-without-a-doctype", "plain-blocks"],
)
def test_clean_page_unclosed_formatting_does_not_multiply_elements(
    source: str, most: int
) -> None:
    out = _clean(source)
    written, found = _tally(out)
    assert written == found
    assert found <= most


@pytest.mark.unit
def test_clean_page_table_without_a_doctype_is_read_in_standards_mode() -> None:
    assert _clean("<p>a<table></table>") == "<p>a</p><table></table>"


@pytest.mark.unit
def test_clean_page_link_inside_a_link_keeps_only_its_text() -> None:
    out = _clean(
        "<a href='./X'><table><tbody><tr><td><a href='./Y'>y</a></td></tr></tbody></table></a>"
        "<a href='./Z'>z</a>"
    )
    assert out == (
        '<a href="/reader/wiki/X"><table><tbody><tr><td>y</td></tr></tbody></table></a>'
        '<a href="/reader/wiki/Z">z</a>'
    )
    assert audit(out) == []


@pytest.mark.contract
def test_clean_page_two_megabyte_document_is_cleaned_whole() -> None:
    row = (
        "<div class='navbox' data-mw='{}'><h2 id='A'>A</h2><p about='#mwt1' style='color:red'>"
        "some words <a href='./Title_here#Part'>and a link</a></p></div>"
    )
    count = 2_000_000 // len(row) + 1
    page = clean_page(row * count)
    assert page.html.count("<p>") == count
    assert f'id="A_{count}"' in page.html


# ---------------------------------------------------------------------------
# MathML, hidden content and navigation boxes.
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_clean_page_mathml_is_kept_with_its_presentation_attributes() -> None:
    source = (
        '<math display="block" alttext="E=mc^{2}"><semantics><mrow><mi mathvariant="normal">E'
        '</mi><mo stretchy="false">=</mo><msup><mi>c</mi><mn>2</mn></msup></mrow></semantics>'
        "</math>"
    )
    assert _clean(source) == source


@pytest.mark.unit
@pytest.mark.parametrize(
    "inner", ["<annotation encoding=tex>secret</annotation>", "<mglyph>secret</mglyph>",
              "<annotation-xml>secret</annotation-xml>", "<mfenced>secret</mfenced>"]
)  # fmt: skip
def test_clean_page_unlisted_element_inside_math_goes_with_its_content(inner: str) -> None:
    assert _clean(f"<math><mi>x</mi>{inner}</math>") == "<math><mi>x</mi></math>"


@pytest.mark.unit
def test_clean_page_html_element_inside_math_text_goes_with_its_content() -> None:
    assert _clean("<math><mtext><b>secret</b>ok</mtext></math>") == "<math><mtext>ok</mtext></math>"


@pytest.mark.unit
def test_clean_page_mathml_name_outside_math_is_unknown() -> None:
    assert _clean("<p><mi>x</mi><mrow>y</mrow></p>") == "<p>xy</p>"


@pytest.mark.unit
def test_clean_page_math_attributes_are_validated() -> None:
    source = (
        f"<math display=wide alttext='{'a' * 3000}' class=nowrap id=cite_note-1>"
        "<mi mathvariant='url(x)' lspace='1em' onclick=x>x</mi></math>"
    )
    assert _clean(source) == f'<math alttext="{"a" * 2000}"><mi lspace="1em">x</mi></math>'


@pytest.mark.unit
def test_clean_page_click_hijack_through_a_negative_scriptlevel_is_disarmed() -> None:
    out = _clean(
        "<p><a href='https://evil.example/'><math><mstyle scriptlevel=\"-14\">"
        "<mtext>&#8195;&#8195;</mtext></mstyle></math></a></p>"
    )
    assert "scriptlevel" not in out
    assert "<math><mstyle><mtext>\u2003\u2003</mtext></mstyle></math>" in out


@pytest.mark.unit
@pytest.mark.parametrize("level", ["0", "1", "2", "3"])
def test_clean_page_scriptlevel_of_zero_to_three_is_kept(level: str) -> None:
    source = f'<math><mstyle scriptlevel="{level}"></mstyle></math>'
    assert _clean(source) == source


@pytest.mark.unit
@pytest.mark.parametrize(
    "attribute",
    [
        "scriptlevel='-1'", "scriptlevel='+1'", "scriptlevel='4'", "scriptlevel='00'",
        "linethickness='9999px'", "linethickness='10'", "linethickness='1e9px'",
        "linethickness='1 1'", "lspace='10em'", "lspace='-9em'", "rspace='100%'",
        "rspace='9.0000em'", "rspace='9vw'", "rowspacing='1em 100em'",
        "columnspacing='calc(9em)'", "mathvariant='9999'", "stretchy='1e9'",
        "columnalign='left 99'",
    ],
)  # fmt: skip
def test_clean_page_math_value_that_could_size_something_far_is_dropped(attribute: str) -> None:
    assert _clean(f"<math><mstyle {attribute}></mstyle></math>") == "<math><mstyle></mstyle></math>"


@pytest.mark.unit
def test_clean_page_ordinary_formula_values_survive() -> None:
    # The fixtures hold no formula; these are the values MediaWiki's Math extension writes.
    source = (
        '<math display="block"><mstyle displaystyle="true" scriptlevel="0">'
        '<mtable columnalign="right left" rowspacing="3pt" columnspacing="0em 2em 0em">'
        "<mtr><mtd>"
        '<mfrac linethickness="0"><mi mathvariant="bold-italic">n</mi>'
        '<mi mathvariant="double-struck">k</mi></mfrac>'
        '<mo stretchy="false" fence="true" lspace="0em" rspace="0.167em">(</mo>'
        '<mo separator="true" lspace="thin" rspace="thick">,</mo>'
        '<mover accent="true"><mi>x</mi><mo>^</mo></mover>'
        '<munder accentunder="true"><mi>y</mi><mo>_</mo></munder>'
        '<mfrac linethickness="1.5px"><mn>1</mn><mn>2</mn></mfrac>'
        '</mtd></mtr></mtable><mtable rowspacing=".2em" columnspacing="0.333em"></mtable>'
        "</mstyle></math>"
    )
    assert _clean(source) == source


@pytest.mark.unit
def test_clean_page_formula_wrapper_shows_nothing_but_its_formula() -> None:
    source = (
        "<div class=navbox><div class='navbox-title'>"
        "<span class='mwe-math-mathml-a11y' style='display:none'>hidden words<b>and more</b>"
        "<math><mi>x</mi></math> afterwards</span></div></div>"
    )
    out = _clean(source)
    assert "hidden" not in out
    assert "more" not in out
    assert "afterwards" not in out
    assert "<summary>x</summary>" in out
    assert '<span class="mwe-math-mathml-a11y"><math><mi>x</mi></math></span>' in out


@pytest.mark.unit
def test_clean_page_hidden_math_wrapper_keeps_its_mathml_and_loses_the_image() -> None:
    source = (
        '<span class="mwe-math-element" typeof="mw:Extension/math">'
        '<span class="mwe-math-mathml-inline mwe-math-mathml-a11y" style="display: none;">'
        '<math xmlns="http://www.w3.org/1998/Math/MathML" alttext="E"><semantics><mi>E</mi>'
        '<annotation encoding="application/x-tex">E</annotation></semantics></math></span>'
        '<img src="https://wikimedia.org/api/rest_v1/media/math/render/svg/x"'
        ' class="mwe-math-fallback-image-inline"></span>'
    )
    assert _clean(source) == (
        '<span class="mwe-math-element">'
        '<span class="mwe-math-mathml-inline mwe-math-mathml-a11y">'
        '<math alttext="E"><semantics><mi>E</mi></semantics></math></span></span>'
    )


@pytest.mark.unit
def test_clean_page_wrapper_class_without_math_stays_hidden() -> None:
    assert _clean("<span class=mwe-math-mathml-a11y style='display:none'>secret</span>") == ""


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "mw-empty-elt", "shortdescription", "navbar", "Z3988", "geo-nondefault",
        "geo-multi-punct", "geo-inline-hidden", "mwe-math-fallback-image-inline",
        "mwe-math-fallback-image-display", "mw-editsection", "sortkey", "navbox-styles",
        "mw-kartographer-map",
    ],
)  # fmt: skip
def test_clean_page_dropped_class_goes_with_its_content(name: str) -> None:
    assert _clean(f"<div class='nowrap {name}'><p>secret</p></div>") == ""


@pytest.mark.unit
@pytest.mark.parametrize(
    "attribute",
    [
        "hidden",
        "typeof='mw:Extension/indicator'",
        "style='color:red; DISPLAY : None'",
        "style='visibility:\n hidden'",
    ],
)
def test_clean_page_hidden_element_goes_with_its_content(attribute: str) -> None:
    assert _clean(f"<div {attribute}><p>secret</p></div>") == ""


@pytest.mark.unit
def test_clean_page_outermost_navbox_is_folded_under_its_title() -> None:
    source = (
        "<div class=navbox><table><tr><th class=navbox-title><div class=navbar>v t e</div>"
        "<span>  Rivers &amp;\n lakes </span></th></tr><tr><td><div class=navbox>"
        "<div class=navbox-title>Inner</div></div></td></tr></table></div>"
    )
    out = _clean(source)
    assert out.startswith(
        '<details class="wm-navbox"><summary>Rivers &amp; lakes</summary><div class="navbox">'
    )
    assert out.endswith("</div></details>")
    assert out.count("<details") == 1


@pytest.mark.unit
def test_clean_page_navbox_without_a_title_is_called_navigation() -> None:
    assert _clean("<div class=navbox>x</div>") == (
        '<details class="wm-navbox"><summary>Navigation</summary>'
        '<div class="navbox">x</div></details>'
    )


@pytest.mark.unit
def test_clean_page_long_navbox_title_is_cut() -> None:
    out = _clean(f"<div class=navbox><div class=navbox-title>{'t' * 300}</div></div>")
    assert f"<summary>{'t' * 200}</summary>" in out


@pytest.mark.unit
def test_clean_page_navbox_class_on_a_table_row_is_not_wrapped() -> None:
    out = _clean("<table><tbody><tr class=navbox><td>x</td></tr></tbody></table>")
    assert "details" not in out


@pytest.mark.unit
@pytest.mark.parametrize("tag", ["span", "b", "ul", "center", "blockquote", "nav"])
def test_clean_page_navbox_class_off_a_block_container_is_not_wrapped(tag: str) -> None:
    page = clean_page(f"<div><{tag} class=navbox><h2>Box</h2></{tag}></div>")
    assert "details" not in page.html
    assert page.contents == ()


@pytest.mark.unit
@pytest.mark.parametrize("tag", ["div", "section", "table"])
def test_clean_page_navbox_class_on_a_block_container_is_wrapped(tag: str) -> None:
    assert _clean(f"<{tag} class=navbox></{tag}>").startswith('<details class="wm-navbox">')


@pytest.mark.unit
def test_clean_page_heading_inside_a_navbox_has_no_section() -> None:
    page = clean_page("<div class=navbox><h2>Box</h2></div><h2>Body</h2>")
    assert page.contents == (Section(2, "Body", "Body"),)
    assert '<h2 id="Box">Box</h2>' in page.html


# ---------------------------------------------------------------------------
# Attributes, classes and ids.
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_clean_page_unlisted_attributes_are_dropped() -> None:
    source = (
        "<div onclick=x style='color:red' data-mw='{}' about='#mwt1' typeof=mw:Transclusion "
        "rel=x target=_top role=button aria-label=y tabindex=1 name=z>t</div>"
    )
    assert _clean(source) == "<div>t</div>"


@pytest.mark.unit
def test_clean_page_classes_are_filtered_in_order_without_repeats() -> None:
    out = _clean("<div class='wikitable evil nowrap\twikitable wm-ta-left page fn'>x</div>")
    assert out == '<div class="wikitable nowrap">x</div>'


@pytest.mark.unit
def test_allowed_classes_reserved_and_own_names_are_disjoint() -> None:
    assert RESERVED_CLASSES == _RESERVED
    assert not ALLOWED_CLASSES & RESERVED_CLASSES
    assert not [name for name in ALLOWED_CLASSES if name.startswith("wm-")]


@pytest.mark.unit
def test_cleaner_versions_served_minimum_is_not_newer_than_the_cleaner() -> None:
    assert 1 <= MIN_SERVED_CLEANER_VERSION <= CLEANER_VERSION


@pytest.mark.unit
def test_clean_page_heading_keeps_its_id_and_is_listed() -> None:
    page = clean_page("<h3 id='Early_life'>  Early\n <i>life</i><br>and work </h3>")
    assert page.contents == (Section(3, "Early life and work", "Early_life"),)
    assert page.html.startswith('<h3 id="Early_life">')


@pytest.mark.unit
@pytest.mark.parametrize("identity", ["", "mwAB", "a b", "a&#1;b", "x" * 201])
def test_clean_page_heading_with_an_unusable_id_gets_one_from_its_text(identity: str) -> None:
    page = clean_page(f"<h2 id='{identity}'>Two  words</h2>")
    assert page.contents == (Section(2, "Two words", "Two_words"),)


@pytest.mark.unit
def test_clean_page_repeated_and_reserved_heading_ids_are_numbered() -> None:
    page = clean_page(
        "<h2>A</h2><h2 id='A'>A</h2><h2 id='A_3'>x</h2><h2>A</h2>"
        "<h2>key</h2><h2 id='lab-q'>y</h2>"
    )
    anchors = [section.anchor for section in page.contents]
    assert anchors == ["A", "A_2", "A_3", "A_4", "key_2", "lab-q_2"]


@pytest.mark.unit
def test_clean_page_heading_text_that_would_look_like_parsoids_id_is_prefixed() -> None:
    assert clean_page("<h2>mwanzo</h2>").contents[0].anchor == "_mwanzo"


@pytest.mark.unit
def test_clean_page_heading_without_text_has_an_id_and_no_section() -> None:
    page = clean_page("<h2></h2><h2> </h2>")
    assert page.contents == ()
    assert page.html == '<h2 id="section"></h2><h2 id="section_2"> </h2>'


@pytest.mark.unit
def test_clean_page_long_heading_text_and_id_are_cut() -> None:
    page = clean_page(f"<h2>{'t' * 400}</h2>" * 2)
    assert [len(section.text) for section in page.contents] == [300, 300]
    assert [section.anchor for section in page.contents] == ["t" * 200, "t" * 188 + "_2"]


@pytest.mark.contract
def test_clean_page_long_ids_sharing_a_prefix_are_numbered_without_a_search_each() -> None:
    # 4,000 pairs took about 2 s when every pair searched its suffixes from 2 again.
    prefix = "t" * 195
    source = "".join(f"<h2>{prefix}{i:05x}</h2>" * 2 for i in range(4000))
    anchors = [section.anchor for section in clean_page(source).contents]
    assert len(anchors) == 8000
    assert len(set(anchors)) == 8000
    assert max(map(len, anchors)) == 200


@pytest.mark.unit
def test_clean_page_heading_inside_a_heading_keeps_only_its_text() -> None:
    page = clean_page("<h2>a<span><h3>b</h3></span></h2>")
    assert page.html == '<h2 id="ab">ab</h2>'


@pytest.mark.unit
def test_clean_page_anchor_span_keeps_its_id_even_when_empty() -> None:
    source = (
        '<p><span class="anchor" id="Old_name"></span>a</p>'
        '<span id="Caf.C3.A9" typeof="mw:FallbackId"></span>'
    )
    assert _clean(source) == '<p><span id="Old_name"></span>a</p><span id="Caf.C3.A9"></span>'


@pytest.mark.unit
@pytest.mark.parametrize("identity", ["mwAQ", "a b", "", "x" * 201, "reader-content", "key"])
def test_clean_page_unusable_or_reserved_span_id_is_not_written(identity: str) -> None:
    assert _clean(f"<p><span id='{identity}'></span>a</p>") == "<p>a</p>"


@pytest.mark.unit
def test_clean_page_duplicate_span_id_is_written_once() -> None:
    out = _clean("<span id=a>x</span><span id=a>y</span><span id=a></span>")
    assert out == '<span id="a">x</span>y'
    assert audit(out) == []


@pytest.mark.unit
def test_clean_page_heading_after_an_anchor_span_with_its_id_is_numbered() -> None:
    page = clean_page("<p><span id=History></span></p><h2 id=History>History</h2><h2>History</h2>")
    assert [section.anchor for section in page.contents] == ["History_2", "History_3"]
    assert audit(page.html) == []


@pytest.mark.unit
def test_clean_page_anchor_span_inside_its_heading_does_not_take_the_heading_id() -> None:
    page = clean_page("<h2 id=History><span id=History></span><span id=Past></span>History</h2>")
    assert page.html == '<h2 id="History"><span id="Past"></span>History</h2>'
    assert page.contents == (Section(2, "History", "History"),)


@pytest.mark.unit
def test_clean_page_cite_ids_survive_on_any_element_and_only_once() -> None:
    out = _clean(
        "<p id=x>a</p><ol><li id=cite_note-1>b</li></ol><sup id=cite_ref-1>c</sup>"
        "<span id=cite_note-1>d</span><span id='cite_note 2'>e</span>"
    )
    assert out == (
        '<p>a</p><ol><li id="cite_note-1">b</li></ol><sup id="cite_ref-1">c</sup>de'
    )


@pytest.mark.unit
def test_clean_page_lang_and_dir_are_validated() -> None:
    out = _clean("<p lang=zh-Hant dir=RTL>a</p><p lang='a b' dir=up>b</p>")
    assert out == '<p lang="zh-Hant" dir="rtl">a</p><p>b</p>'


@pytest.mark.unit
def test_clean_page_title_is_kept_on_five_elements_and_cut() -> None:
    out = _clean(f"<abbr title='{'t' * 600}'>a</abbr><p title=x>b</p>")
    assert out == f'<abbr title="{"t" * 500}">a</abbr><p>b</p>'


@pytest.mark.unit
def test_clean_page_table_cell_attributes_are_validated() -> None:
    out = _clean(
        "<table><colgroup span=2><col span=0></colgroup><tbody><tr>"
        "<th colspan=2 rowspan=1000 scope=ROW>a</th><td colspan=1001 rowspan=x scope=row>b</td>"
        "</tr></tbody></table>"
    )
    assert out == (
        '<table><colgroup span="2"><col></colgroup><tbody><tr>'
        '<th colspan="2" rowspan="1000" scope="row">a</th><td>b</td></tr></tbody></table>'
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("template", "attribute"),
    [
        ("<table><tbody><tr><td {}>x</td></tr></tbody></table>", "colspan"),
        ("<table><tbody><tr><td {}>x</td></tr></tbody></table>", "rowspan"),
        ("<table><colgroup><col {}></colgroup></table>", "span"),
        ("<ol {}></ol>", "start"),
        ("<ol><li {}>x</li></ol>", "value"),
        (f"<img src='{ORIGINAL_SRC}' {{}}>", "width"),
        (f"<img src='{ORIGINAL_SRC}' {{}}>", "height"),
    ],
)
def test_clean_page_integer_padded_with_a_separator_control_does_not_raise(
    template: str, attribute: str
) -> None:
    for code in range(28, 32):
        out = _clean(template.format(f"{attribute}='&#{code};5&#{code};'"))
        assert f' {attribute}="5"' in out


@pytest.mark.unit
def test_clean_page_list_and_time_attributes_are_validated() -> None:
    out = _clean(
        "<ol start=' -3 ' reversed type=i><li value=7>a</li><li value=1e3>b</li></ol>"
        "<ol type=disc start=1.5>c</ol><time datetime='2026-12-29T10:00+01:00'>d</time>"
        "<time datetime='a b'>e</time>"
    )
    assert out == (
        '<ol start="-3" reversed="" type="i"><li value="7">a</li><li>b</li></ol><ol>c</ol>'
        '<time datetime="2026-12-29T10:00+01:00">d</time><time>e</time>'
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("attribute", "name"),
    [
        ("style='color:red; text-align : center'", "wm-ta-center"),
        ("style='text-align:left;text-align:right !important'", "wm-ta-right"),
        ("align=LEFT", "wm-ta-left"),
        ("align=left style='text-align:right'", "wm-ta-right"),
    ],
)
def test_clean_page_text_alignment_becomes_a_class(attribute: str, name: str) -> None:
    assert _clean(f"<div {attribute}>x</div>") == f'<div class="{name}">x</div>'


@pytest.mark.unit
@pytest.mark.parametrize("attribute", ["style='text-align:justify'", "align=middle"])
def test_clean_page_other_alignment_adds_nothing(attribute: str) -> None:
    assert _clean(f"<div {attribute}>x</div>") == "<div>x</div>"


# ---------------------------------------------------------------------------
# Links and images.
# ---------------------------------------------------------------------------

_EXTERNAL_REL = 'rel="nofollow noreferrer noopener"'


@pytest.mark.unit
@pytest.mark.parametrize(
    ("href", "written"),
    [
        ("./Plain_title", "/reader/wiki/Plain_title"),
        ("/wiki/Plain_title", "/reader/wiki/Plain_title"),
        ("./UTC+3:00", "/reader/wiki/UTC+3:00"),
        ("./Star_Trek:_Voyager#Cast_list", "/reader/wiki/Star_Trek:_Voyager#Cast_list"),
        ("./Caf%C3%A9?x=1#Caf%C3%A9", "/reader/wiki/Caf%C3%A9#Caf%C3%A9"),
        ("./What%3F_100%25", "/reader/wiki/What%3F_100%25"),
        ('./A_"b"', "/reader/wiki/A_%22b%22"),
        ("./#top", "#top"),
        ("#cite_note-3", "#cite_note-3"),
        ("#a b\"c", "#a%20b%22c"),
    ],
)
def test_clean_page_article_link_stays_in_the_reader(href: str, written: str) -> None:
    out = _clean(f"<a href='{href}' title=t rel=mw:WikiLink target=_top>x</a>")
    assert out == f'<a href="{written}">x</a>'


@pytest.mark.unit
@pytest.mark.parametrize(
    "namespace",
    [
        "Talk", "User", "User_talk", "Wikipedia", "Wikipedia_talk", "WP", "Project", "File",
        "file_TALK", "Image", "Media", "MediaWiki", "MediaWiki_talk", "Template",
        "Template_talk", "Help", "Help_talk", "Category", "Category_talk", "Portal",
        "Portal_talk", "Draft", "Draft_talk", "TimedText", "TimedText_talk", "Module",
        "Module_talk", "Special",
    ],
)  # fmt: skip
def test_clean_page_non_article_namespace_link_goes_to_wikipedia(namespace: str) -> None:
    out = _clean(f"<a href='./{namespace}:Some_page#s'>x</a>")
    url = f"https://en.wikipedia.org/wiki/{namespace}:Some_page#s"
    assert out == f'<a href="{url}" {_EXTERNAL_REL} class="external">x</a>'


@pytest.mark.unit
@pytest.mark.parametrize(
    "source",
    [
        "<a href='./Missing?action=edit&amp;redlink=1'>x</a>",
        "<a href='./Missing' class='new'>x</a>",
        "<a href='/wiki/File:Missing.png?redlink=1'>x</a>",
    ],
)
def test_clean_page_red_link_is_a_span(source: str) -> None:
    assert _clean(source) == '<span class="new">x</span>'


@pytest.mark.unit
@pytest.mark.parametrize(
    ("href", "written"),
    [
        ("https://example.org/a?b=1&amp;c=2#d", "https://example.org/a?b=1&amp;c=2#d"),
        ("HTTP://example.org/", "http://example.org/"),
        ("//example.org/x", "https://example.org/x"),
    ],
)
def test_clean_page_external_link_is_marked(href: str, written: str) -> None:
    out = _clean(f"<a href='{href}' class='external text evil'>x</a>")
    assert out == f'<a href="{written}" {_EXTERNAL_REL} class="external text">x</a>'


@pytest.mark.unit
@pytest.mark.parametrize(
    "href",
    [
        "",
        "https://",
        "https:///path",
        "https:example.org",
        "http://[bad",
        "https://example.org/a b",
        "https://example.org/a\tb",
        "https://example.org/a&#127;b",
        "https://example.org/&quot;",
        "https://example.org/&lt;",
        "https://example.org/&gt;",
        "https://example.org\\@evil.example/",
        "https://example.org/" + "a" * 2000,
        " https://example.org/",
        "ftp://example.org/",
        "mailto:a@example.org",
        "data:text/html,x",
        "JavaScript:alert(1)",
        "/w/index.php?title=X",
        "Relative",
        "./",
        "./..",
        "./a/../../b",
    ],
)
def test_clean_page_other_href_leaves_only_the_link_text(href: str) -> None:
    assert _clean(f'<a href="{href}">x</a>') == "x"


@pytest.mark.unit
def test_clean_page_external_link_with_an_apostrophe_is_kept_and_escaped() -> None:
    out = _clean("<a href=\"https://example.org/O'Brien?q='onmouseover='x\">a</a>")
    url = "https://example.org/O&#x27;Brien?q=&#x27;onmouseover=&#x27;x"
    assert out == f'<a href="{url}" {_EXTERNAL_REL} class="external">a</a>'
    assert audit(out) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "href",
    [
        "https://en.wikipedia.org@evil.example/login",
        "https://user:secret@example.org/",
        "https://@example.org/",
        "//en.wikipedia.org@evil.example/",
    ],
)
def test_clean_page_external_link_with_userinfo_is_not_written(href: str) -> None:
    assert _clean(f"<a href='{href}'>x</a>") == "x"


@pytest.mark.unit
def test_clean_page_external_link_with_an_at_sign_in_its_path_is_kept() -> None:
    assert 'href="https://example.org/@name?to=a@b"' in _clean(
        "<a href='https://example.org/@name?to=a@b'>x</a>"
    )


@pytest.mark.unit
def test_clean_page_selflink_without_a_fragment_is_strong() -> None:
    source = "<a href='./Here' class='mw-selflink selflink'>x</a>"
    assert _clean(source) == '<strong class="mw-selflink">x</strong>'
    assert _clean("<a href='./Here#s' class='mw-selflink'>x</a>") == (
        '<a href="/reader/wiki/Here#s" class="mw-selflink">x</a>'
    )


@pytest.mark.unit
def test_article_path_quotes_the_title_and_the_fragment() -> None:
    assert article_path("A b?#%") == "/reader/wiki/A_b%3F%23%25"
    assert article_path("AC/DC (x)", "Early years") == "/reader/wiki/AC/DC_(x)#Early%20years"


_UPSTREAM = "//upload.wikimedia.org/wikipedia/commons/thumb/a/ab/X.jpg"
_LOCAL = "/reader/media/upload/commons/thumb/a/ab/X.jpg"


@pytest.mark.unit
def test_clean_page_wikimedia_image_is_rewritten_to_the_box() -> None:
    page = clean_page(
        f"<img src='{_UPSTREAM}/220px-X.jpg' srcset='{_UPSTREAM}/330px-X.jpg 1.5x, "
        f"//evil.example/y.jpg 3x, {_UPSTREAM}/440px-X.jpg 2x, {_UPSTREAM}/500px-X.jpg 500w' "
        "width=220 height=147 alt='A \"b\"' class='mw-file-element evil' resource=./File:X.jpg "
        "data-file-width=4000 usemap=#m loading=eager>"
    )
    assert page.images == 1
    assert page.html == (
        f'<img src="{_LOCAL}/250px-X.jpg" '
        f'srcset="{_LOCAL}/330px-X.jpg 1.5x, {_LOCAL}/500px-X.jpg 2x" '
        'width="220" height="147" alt="A &quot;b&quot;" class="mw-file-element" '
        'loading="lazy" decoding="async">'
    )


@pytest.mark.unit
def test_clean_page_image_without_alt_or_sizes_gets_an_empty_alt_only() -> None:
    out = _clean(f"<img src='{_UPSTREAM}/250px-X.jpg' width=0 height=10001 srcset='x 2x'>")
    assert out == f'<img src="{_LOCAL}/250px-X.jpg" alt="" loading="lazy" decoding="async">'


@pytest.mark.unit
def test_clean_page_long_alt_is_cut() -> None:
    out = _clean(f"<img src='{_UPSTREAM}/250px-X.jpg' alt='{'a' * 600}'>")
    assert f'alt="{"a" * 500}"' in out


@pytest.mark.unit
@pytest.mark.parametrize(
    "src",
    [
        "",
        "data:image/png;base64,AAAA",
        "//maps.wikimedia.org/img/x.png",
        "https://wikimedia.org/api/rest_v1/media/math/render/svg/x",
        "/reader/media/upload/commons/a/ab/X.jpg",
        "//evil.example/x.png",
    ],
)
def test_clean_page_image_from_elsewhere_is_dropped(src: str) -> None:
    assert clean_page(f"<p><img src='{src}'></p>") == CleanPage("<p></p>", (), 0)


# ---------------------------------------------------------------------------
# The real records.
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("title", ALL_TITLES)
def test_clean_page_real_record_passes_the_audit_and_shrinks(records: Records, title: str) -> None:
    source = _body(records[title])
    page = clean_page(source)
    assert audit(page.html) == []
    assert len(page.html.encode()) < len(source.encode())
    assert page.images == sum(node.tag == "img" for node in _elements(page.html))


_HOSTS = ("//thumb.wikimedia.org/", "//upload.wikimedia.org/")


@pytest.mark.unit
@pytest.mark.parametrize(("title", "images"), [(SPARSE, 2), (UNION, 3)])
def test_clean_page_december_record_keeps_every_wikimedia_image(
    records: Records, title: str, images: int
) -> None:
    source = _body(records[title])
    found = LexborHTMLParser(source).css("img")
    ours = [n for n in found if any(host in (n.attributes["src"] or "") for host in _HOSTS)]
    assert len(ours) == images
    assert all("?utm_" in (n.attributes["src"] or "") for n in ours)
    page = clean_page(source)
    assert page.images == images
    # The only others are the formulae's fallback images.
    others = [n for n in found if n.mem_id not in {o.mem_id for o in ours}]
    assert all("mwe-math-fallback" in (n.attributes["class"] or "") for n in others)


@pytest.mark.unit
@pytest.mark.parametrize("title", DECEMBER)
def test_clean_page_december_record_carries_no_tracking_text(
    records: Records, title: str
) -> None:
    source = _body(records[title])
    assert "utm_" in source
    assert "utm_" not in _clean(source)


@pytest.mark.unit
@pytest.mark.parametrize(("title", "formulae"), [(SPARSE, 7), (UNION, 0)])
def test_clean_page_december_record_formulae_keep_mathml_and_lose_the_image(
    records: Records, title: str, formulae: int
) -> None:
    source = _body(records[title])
    assert len(LexborHTMLParser(source).css("math")) == formulae
    out = _clean(source)
    assert sum(node.tag == "math" for node in _elements(out)) == formulae
    assert "mwe-math-fallback" not in out
    assert "math/render" not in out


@pytest.mark.unit
@pytest.mark.parametrize("title", ALL_TITLES)
def test_clean_page_real_record_lists_its_headings(records: Records, title: str) -> None:
    source = _body(records[title])
    levels = [
        int(node.tag[1])
        for node, _ in _walk(LexborHTMLParser(source).body)  # type: ignore[arg-type]
        if node.tag in ("h2", "h3", "h4", "h5", "h6")
    ]
    page = clean_page(source)
    assert [section.level for section in page.contents] == levels
    for section in page.contents:
        assert section.text
        assert f'<h{section.level} id="{section.anchor}"' in page.html


@pytest.mark.unit
def test_clean_page_real_records_ask_standard_widths(wme_records: Records) -> None:
    sources = "".join(map(_body, wme_records.values()))
    out = "".join(_clean(_body(record)) for record in wme_records.values())
    shown = [node.attributes["src"] or "" for node in _elements(out) if node.tag == "img"]
    assert "/220px-" in sources
    assert any("/250px-" in src for src in shown)
    assert not any("/220px-" in src for src in shown)


@pytest.mark.unit
def test_clean_page_real_records_red_links_are_spans(wme_records: Records) -> None:
    sources = "".join(map(_body, wme_records.values()))
    out = "".join(_clean(_body(record)) for record in wme_records.values())
    assert "redlink=1" in sources
    assert "redlink" not in out
    assert '<span class="new">' in out


@pytest.mark.unit
def test_clean_page_real_records_file_links_go_to_wikipedia(wme_records: Records) -> None:
    out = "".join(_clean(_body(record)) for record in wme_records.values())
    files = [
        node.attributes["href"] or ""
        for node in _elements(out)
        if node.tag == "a" and "File:" in (node.attributes["href"] or "")
    ]
    assert files
    assert all(url.startswith("https://en.wikipedia.org/wiki/File:") for url in files)


def _census(html: str) -> tuple[Counter[str], set[str], set[str]]:
    """Element counts, class names and URLs of a cleaned fragment."""
    elements = _elements(html)
    tags = Counter(node.tag for node in elements)
    classes = {token for n in elements for token in (n.attributes.get("class") or "").split()}
    urls = {n.attributes[key] or "" for n in elements for key in ("href", "src")
            if key in n.attributes}  # fmt: skip
    return tags, classes, urls


@pytest.mark.unit
@pytest.mark.parametrize("title", ALL_TITLES)
def test_clean_page_cleaned_twice_adds_nothing(records: Records, title: str) -> None:
    # The second pass cannot keep everything: the reader's own addresses and `wm-` classes are
    # not accepted as input. What must hold: it adds no element, class or URL; it keeps every
    # element but `a`, `img` and `span`, every external and fragment URL, and the contents.
    first = clean_page(_body(records[title]))
    second = clean_page(first.html)
    assert audit(second.html) == []
    assert second.contents == first.contents
    tags_1, classes_1, urls_1 = _census(first.html)
    tags_2, classes_2, urls_2 = _census(second.html)
    assert not tags_2 - tags_1
    assert set(tags_1 - tags_2) <= {"a", "img", "span"}
    assert classes_2 <= classes_1
    assert urls_2 == {url for url in urls_1 if not url.startswith("/reader/")}


@pytest.mark.contract
@pytest.mark.parametrize("title", ALL_TITLES)
def test_clean_page_seeded_mutations_of_a_record_pass_the_audit(
    records: Records, title: str
) -> None:
    source = _body(records[title])
    boundaries = [match.start() for match in re.finditer("<", source)]
    chooser = random.Random(title)  # noqa: S311 - a reproducible choice, not a secret
    for variant in range(25):
        mutated = source
        cuts = chooser.sample(boundaries, 3)
        for cut in sorted(cuts, reverse=True):
            mutated = mutated[:cut] + chooser.choice(ADVERSARIAL) + mutated[cut:]
        out = _clean(mutated)
        assert audit(out) == [], f"variant {variant} at {cuts}"
        assert "<script" not in out.lower()
