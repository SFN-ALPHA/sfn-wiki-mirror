"""Wikipedia's article HTML, rebuilt from an allow-list so a signed-in browser can be sent it.

`clean_page` takes the Parsoid document an Enterprise record carries and returns a fragment, the
headings in it and a count of its images. It is run once per article at build time, and what it
returns is stored and later sent as markup by the web reader. It reads the tree with lexbor (as
`parse` does) and takes image addresses from `mediaurl`.

See docs/ROADMAP.md "Phase 2: real pages".

Non-obvious constraints:

* **This is a security control.** The input is untrusted: anyone can edit Wikipedia. The reader's
  `Content-Security-Policy` is a second line of defence; this module must be safe without it.
* **Rebuild, never filter.** Every byte of output is written here. Element and attribute names are
  literals from the tables below, never the parsed name. Input reaches the output only as an escaped
  text node, an escaped attribute value, or a value rebuilt from validated parts (a URL, an integer,
  an allow-listed token). Nothing is serialised by lexbor. Keep it so: it is what makes the
  cleaner auditable.
* **The walk is iterative** and elements nested deeper than `_MAX_DEPTH` are not written, only their
  text, so a pathological document cannot exhaust the stack. The DOM is never mutated.
* **The output must not close the elements it is placed in.** A browser closes an open `li`, `dd` or
  `dt` when it meets the next one, even through elements that are not written here, and also when
  it meets an `rt` or `rp`; the end tags left over would then end the reader's own `div`. So such a
  repeat is not written, and `rt` and `rp` are written only directly inside a `ruby`.
* **A browser must read back exactly the elements written**, no more and no fewer. An element it
  closes early leaves the formatting elements around it to be re-created in every later block, and
  58 KB of source then becomes a million elements. So the input is parsed in standards mode, no
  link is written inside a link, `<details>` goes only around block containers, `marquee` is
  dropped, and at most `_MAX_FORMATTING` formatting elements are open at once (the parser repeats
  unclosed ones by itself). The tests count both sides.
* **A formula's MathML is inside a `display:none` wrapper** on Wikipedia (the visible part is an
  image), so that one wrapper is exempt from the hidden-content rule.
* **Ids survive in three places:** on headings; on a `span` (`{{anchor}}` targets and Parsoid's
  `mw:FallbackId` anchors, which other articles link to), even an empty one; and on any HTML
  element when they start `cite_note-` or `cite_ref-`. None is Parsoid's own (`mw...`) or the
  reader's, and none is written twice.
* **Cleaning is not idempotent.** The output's addresses (`/reader/...`) and `wm-` classes are not
  accepted as input; clean Wikipedia's HTML, never a cleaned page.
* **Any change to the output for the same input bumps `CLEANER_VERSION`.**
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from html import escape
from typing import Final
from urllib.parse import quote, unquote, urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from wiki_mirror.mediaurl import from_source, local_url

__all__ = [
    "ALLOWED_CLASSES",
    "CLEANER_VERSION",
    "MIN_SERVED_CLEANER_VERSION",
    "RESERVED_CLASSES",
    "CleanPage",
    "Section",
    "article_path",
    "clean_page",
]

#: Bump on ANY change to the output for the same input.
CLEANER_VERSION: Final = 1

#: Bump only when older output must no longer be served (a security fix).
MIN_SERVED_CLEANER_VERSION: Final = 1


def _words(listing: str) -> frozenset[str]:
    """The names in a whitespace-separated listing; long allow-lists are easier to audit so."""
    return frozenset(listing.split())


#: Class names kept from the input: what a stylesheet needs to lay a Wikipedia page out, from a
#: probe of 18,159 articles of the December 2026 snapshot. Microformat names that nobody styles
#: (`fn`, `adr`, `geo`, `dtstart`, `uid`, ...) are left out. Wikipedia hides some of these with a
#: stylesheet the mirror does not carry (`cs1-maint`, `cs1-hidden-error`, `sr-only`, `visualhide`):
#: the reader's stylesheet has to.
ALLOWED_CLASSES: Final = _words(
    """
    external extiw new text autonumber free plainlinks mw-redirect mw-selflink
    mw-selflink-fragment selflink mw-disambig

    nowrap nowraplinks wrap nobold noitalic smallcaps center hlist inline plainlist noprint
    metadata vcard texhtml sfrac tion num den sr-only visualhide legend-color IPA IPA-label
    IPA-label-small tooltip-dotted rt-commentedText

    reference references mw-ref mw-reflink-text mw-linkback-text cite-bracket reference-text
    mw-reference-text mw-cite-backlink mw-references mw-references-wrap mw-references-columns
    reflist reflist-columns reflist-columns-2 reflist-columns-3 reflist-lower-alpha
    reflist-lower-roman reflist-upper-alpha refbegin refbegin-columns refbegin-hanging-indents
    references-small citation citation-comment cs1 cs2 cs1-code cs1-format cs1-kern-left
    cs1-kern-right cs1-maint cs1-hidden-error cs1-visible-error cs1-prop-foreign-lang-source
    cs1-prop-script reference-accessdate id-lock-free id-lock-registration id-lock-limited
    id-lock-subscription Inline-Template Template-Fact

    wikitable sortable unsortable sortbottom sorttop plainrowheaders mw-datatable table-yes
    table-yes2 table-no table-no2 table-na table-partial table-unknown table-pending expand-child
    mw-collapsible mw-collapsed mw-collapsible-content mw-collapsible-toggle autocollapse
    collapsible collapsed uncollapsed hide-when-compact

    hatnote navigation-not-searchable stub asbox asbox-body ambox ambox-content ambox-delete
    ambox-notice ambox-move ambox-protection ambox-speedy ambox-style ambox-Refimprove ombox
    tmbox fmbox cmbox imbox dmbox dmbox-body mbox-image mbox-image-div mbox-text mbox-text-span
    mbox-small mbox-small-left mbox-empty-cell side-box side-box-right side-box-left
    side-box-flex side-box-image side-box-text side-box-abovebelow sistersitebox

    sidebar sidebar-above sidebar-below sidebar-title sidebar-title-with-pretitle
    sidebar-pretitle sidebar-subheader sidebar-top-caption sidebar-top-image sidebar-image
    sidebar-caption sidebar-heading sidebar-content sidebar-list sidebar-list-title
    sidebar-list-content sidebar-navbar sidebar-collapse

    infobox infobox-above infobox-below infobox-caption infobox-data infobox-full-data
    infobox-header infobox-image infobox-label infobox-subheader infobox-title
    infobox-hiddenrow infobox-subbox infobox-signature mergedrow mergedtoprow biography
    ib-settlement ib-settlement-fn ib-settlement-native ib-settlement-caption
    ib-settlement-caption-link ib-settlement-cols ib-settlement-cols-row
    ib-settlement-cols-cell taxonrow tracklist tracklist-length module-episode-list-row

    navbox navbox-inner navbox-title navbox-group navbox-list navbox-list-with-group navbox-odd
    navbox-even navbox-subgroup navbox-abovebelow navbox-image navbox-columns-table portalbox
    portalbox-entry portalbox-image portalbox-link portalright portalleft portalborder
    portal-bar portal-bar-content

    div-col columns col-begin col-break multicol succession-box clade clade-label clade-leaf
    clade-slabel clade-bar routemap RMbox RMsi RMl RMr RMl1 RMr1 RMir RM_

    quotebox quotebox-title quotebox-quote templatequote templatequotecite poem
    mw-poem-indented

    mw-file-element mw-file-description mw-default-size mw-file-upright mw-image-border
    mw-halign-left mw-halign-right mw-halign-center mw-halign-none mw-valign-baseline
    mw-valign-sub mw-valign-super mw-valign-top mw-valign-text-top mw-valign-middle
    mw-valign-bottom mw-valign-text-bottom gallery gallerybox gallerytext gallerycaption thumb
    tright tleft tnone tmulti trow tsingle theader thumbinner thumbcaption thumbimage
    multiimageinner floatright floatleft floatnone flagicon locmap skin-invert
    skin-invert-image notheme mw-invert mw-no-invert skin-nightmode-reset-color

    geo-inline geo-default geo-dms geo-dec

    mwe-math-element mwe-math-element-inline mwe-math-element-block mwe-math-mathml-a11y
    mwe-math-mathml-inline mwe-math-mathml-display
    """
)

#: The reader's own page furniture: article content must not be able to imitate it, so none of
#: these may ever be in `ALLOWED_CLASSES`.
RESERVED_CLASSES: Final = _words(
    """
    skip-link site-header wordmark wordmark-name wordmark-note search-form header-search
    visually-hidden site-nav page home home-title home-tagline home-search muted search-page alert
    search-method notice results result result-title tag result-section result-snippet
    result-score settings-page settings-form status signin signin-error signin-form lab-page
    lab-form lab-columns lab-column lab-results error-page figure-caption table-scroll table-note
    toc toc-side toc-inline toc-title article article-header tagline redirected note
    article-footer categories article-layout has-toc
    """
)

#: The ids of the reader's own page furniture.
_RESERVED_IDS: Final = frozenset({"header-q", "reader-content", "home-q", "lab-q", "key"})

#: The HTML elements written, as input tag to output name.
_HTML: Final[Mapping[str, str]] = {
    name: name
    for name in _words(
        """
        p br hr div span section h2 h3 h4 h5 h6 ul ol li dl dt dd table caption thead tbody
        tfoot tr th td colgroup col a b i em strong small big sub sup u s del ins mark cite q
        blockquote pre code kbd samp var abbr dfn time bdi bdo wbr ruby rt rp figure figcaption
        img center
        """
    )
} | {"h1": "h2"}

#: The MathML elements written, only under a `math` element. Any other element there goes with
#: its content: an HTML element inside MathML is how namespace-confusion attacks start.
_MATHML: Final[Mapping[str, str]] = {
    name: name
    for name in _words(
        """
        math semantics mrow mi mo mn ms mtext mspace msup msub msubsup mfrac msqrt mroot mstyle
        munder mover munderover mtable mtr mtd mpadded mphantom menclose mmultiscripts
        mprescripts none merror
        """
    )
}

#: What a MathML value may be. Nothing here can size or move anything far: a negative
#: `scriptlevel` scaled blank text until a link's hit box covered the reader's header, and a
#: `linethickness` of 9999px made the page 10,000 px tall (both seen in a browser).
_MATH_KEYWORDS: Final = re.compile(r"[A-Za-z -]{1,40}")
_MATH_SCRIPTLEVEL: Final = re.compile(r"[0-3]")
#: A number below 10, `.2` included (TeX writes `.2em`), with an optional unit.
_SHORT_LENGTH: Final = (
    r"(?:thin|medium|thick|(?:[0-9](?:\.[0-9]{1,3})?|\.[0-9]{1,3})(?:em|ex|px|pt|%)?)"
)
_MATH_LENGTH: Final = re.compile(_SHORT_LENGTH)
_MATH_LENGTHS: Final = re.compile(rf"{_SHORT_LENGTH}(?: +{_SHORT_LENGTH}){{0,31}}")

#: MathML presentation attributes kept, in the order written, each with what its value must match.
_MATH_PRESENTATION: Final[Mapping[str, re.Pattern[str]]] = {
    "mathvariant": _MATH_KEYWORDS,
    "displaystyle": _MATH_KEYWORDS,
    "scriptlevel": _MATH_SCRIPTLEVEL,
    "stretchy": _MATH_KEYWORDS,
    "fence": _MATH_KEYWORDS,
    "separator": _MATH_KEYWORDS,
    "lspace": _MATH_LENGTH,
    "rspace": _MATH_LENGTH,
    "columnalign": _MATH_KEYWORDS,
    "rowspacing": _MATH_LENGTHS,
    "columnspacing": _MATH_LENGTHS,
    "accent": _MATH_KEYWORDS,
    "accentunder": _MATH_KEYWORDS,
    "linethickness": _MATH_LENGTH,
}

#: Elements dropped with everything inside them. `marquee` also walls off an open `<p>`, which
#: would let a block be written inside it.
_DROPPED_TAGS: Final = _words(
    """
    head script style link meta base title template noscript iframe frame frameset object embed
    applet marquee svg canvas audio video source track picture map area form input button select
    option optgroup textarea datalist output fieldset legend dialog plaintext xmp listing
    noembed noframes
    """
)

#: Classes whose elements Wikipedia hides with a stylesheet the mirror does not carry, or that
#: are page furniture; dropped with everything inside.
_DROPPED_CLASSES: Final = _words(
    """
    mw-empty-elt shortdescription navbar Z3988 geo-nondefault geo-multi-punct geo-inline-hidden
    mwe-math-fallback-image-inline mwe-math-fallback-image-display mw-editsection sortkey
    navbox-styles mw-kartographer-map
    """
)

_VOID: Final = frozenset({"br", "hr", "img", "wbr", "col"})
_HEADINGS: Final = frozenset({"h2", "h3", "h4", "h5", "h6"})

#: Written elements at which a browser stops looking for an open `li`, `dd` or `dt` to close: the
#: HTML standard's "special" category, less `div` and `p`, which it looks through.
_SCOPES: Final = _HEADINGS | _words(
    """
    blockquote caption center colgroup dd details dl dt figcaption figure li ol pre section
    summary table tbody td tfoot th thead tr ul
    """
)

#: The only elements a navigation box is wrapped in `<details>` around: block containers, which
#: are never inside an open `<p>`. `<details>` around anything inline would close the `<p>`.
_WRAPPABLE: Final = frozenset({"div", "table", "section"})

#: The written elements a browser re-creates in later blocks when something closes them early.
#: (`a` is one too; a link is never written inside a link.)
_FORMATTING: Final = frozenset({"b", "big", "code", "em", "i", "s", "small", "strong", "u"})

#: How many of them may be open at once. A source that leaves 290 unclosed before 2,000 blocks
#: has the parser repeat all 290 in each (582,000 elements from 28 KB); the ten fixture records
#: nest 2 at most. It also bounds how large nested `big` can make a link.
_MAX_FORMATTING: Final = 8

#: Namespaces whose pages the mirror does not hold, case-folded; links to them go to Wikipedia.
#: A title that merely contains a colon ("UTC+3:00", "Star Trek: Voyager") is an article.
_NAMESPACES: Final = frozenset(
    {
        "talk", "user", "user talk", "wikipedia", "wikipedia talk", "wp", "project", "file",
        "file talk", "image", "media", "mediawiki", "mediawiki talk", "template",
        "template talk", "help", "help talk", "category", "category talk", "portal",
        "portal talk", "draft", "draft talk", "timedtext", "timedtext talk", "module",
        "module talk", "special",
    }
)  # fmt: skip

#: Beyond this nesting no element is written, only text (as `parse._MAX_DEPTH`; real pages stay
#: under about 60 levels, and browsers flatten their own tree at 512).
_MAX_DEPTH: Final = 300

#: Longest kept values, in characters.
_MAX_URL: Final = 2000
_MAX_ID: Final = 200
#: What is kept of an id before a `_2` suffix; leaves room for any number a page can reach.
_MAX_STEM: Final = _MAX_ID - 12
_MAX_HEADING: Final = 300
_MAX_NAVBOX_TITLE: Final = 200
_MAX_ALT: Final = 500
_MAX_TITLE: Final = 500
_MAX_ALTTEXT: Final = 2000

#: The same safe set as `reader.pages.article_url`; not imported, as that pulls FastAPI into the
#: build process.
_PATH_SAFE: Final = "/:@!$&'()*+,;=-._~"

#: NUL and the C0 controls, except tab, newline and carriage return.
_CONTROLS: Final = dict.fromkeys(i for i in range(0x20) if chr(i) not in "\t\n\r")

_EXTERNAL: Final = re.compile(r"((?i:https?))://(.+)", re.ASCII)
#: An apostrophe is not here: real URLs hold them, and `escape` writes one as `&#x27;`.
_URL_FORBIDDEN: Final = re.compile(r"[\s\x00-\x1f\x7f-\x9f\"<>\\]")
_SRCSET_SPLIT: Final = re.compile(r",\s+")
_DENSITY: Final = re.compile(r"[0-9](\.[0-9])?x")
_INTEGER: Final = re.compile(r"-?[0-9]{1,9}")
_LANG: Final = re.compile(r"[A-Za-z0-9-]{1,35}")
_DATETIME: Final = re.compile(r"[0-9A-Za-z:.+-]{1,40}")
_TEXT_ALIGN: Final = re.compile(r"(?:^|;)text-align:(left|center|right)(?=!important|;|$)")
_ALIGN_CLASSES: Final[Mapping[str, str]] = {
    "left": "wm-ta-left",
    "center": "wm-ta-center",
    "right": "wm-ta-right",
}

#: One element as written: its name and its attributes, values not yet escaped.
type _Element = tuple[str, list[tuple[str, str]]]


@dataclass(frozen=True, slots=True)
class Section:
    """One heading of a cleaned page, for its table of contents.

    Attributes:
        level: 2 to 6.
        text: The heading's plain text (not escaped), whitespace collapsed, at most 300 characters.
        anchor: The id the emitted heading carries (not escaped).
    """

    level: int
    text: str
    anchor: str


@dataclass(frozen=True, slots=True)
class CleanPage:
    """A cleaned article.

    Attributes:
        html: The article body as a fragment, safe to send as markup.
        contents: The headings in document order.
        images: How many `<img>` elements were written.
    """

    html: str
    contents: tuple[Section, ...]
    images: int


def clean_page(html: str) -> CleanPage:
    """Rebuild an article's HTML from the allow-list.

    Total: any string is accepted, and nothing is raised for what it holds.

    Args:
        html: The full Parsoid document from `article_body.html` (a fragment also works).

    Returns:
        The cleaned page; empty for a document with no body.
    """
    # A lone surrogate (JSON can carry one) is not UTF-8 and would fail the first quote or write.
    document = html.encode("utf-8", "replace").decode("utf-8")
    # Always standards mode, as the reader's page is. In quirks mode lexbor leaves a `<table>`
    # inside an open `<p>`; a browser reading that back would close the `<p>` and re-create every
    # open formatting element in each following block. Parsoid's own doctype is then ignored.
    body = LexborHTMLParser("<!DOCTYPE html>" + document).body
    if body is None:  # a frameset document has none
        return CleanPage("", (), 0)
    cleaner = _Cleaner()
    cleaner.run(body)
    return CleanPage("".join(cleaner.out), tuple(cleaner.sections), cleaner.images)


def article_path(title: str, fragment: str = "") -> str:
    """The reader's address for an article, as `reader.pages.article_url` builds it.

    Args:
        title: The article's title, spaces or underscores.
        fragment: An element id to jump to, not percent-encoded; empty for the top of the page.

    Returns:
        A path under `/reader/wiki/`, percent-encoded.
    """
    path = "/reader/wiki/" + quote(title.replace(" ", "_"), safe=_PATH_SAFE)
    return f"{path}#{quote(fragment, safe=_PATH_SAFE)}" if fragment else path


@dataclass(slots=True)
class _Heading:
    """A heading being written; its start tag waits for its text, which makes its id."""

    name: str
    #: The id claimed from the input's; None when the text has to make one.
    anchor: str | None
    #: The attributes other than `id`.
    attributes: list[tuple[str, str]]
    #: Where in the output the start tag goes.
    slot: int
    #: Whether it is listed in the contents (not inside a navigation box).
    listed: bool
    text: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Frame:
    """One input element being walked: where the walk is, and what its children inherit."""

    #: The next child to read.
    child: LexborNode | None
    depth: int = 0
    math: bool = False
    navbox: bool = False
    #: A browser would close an open `li` (`dd`/`dt`) if another were written here.
    item_open: bool = False
    term_open: bool = False
    #: The innermost element written around the children; empty at the top.
    inside: str = ""
    #: Whether a link is open, and how many `_FORMATTING` elements are.
    link_open: bool = False
    formatting: int = 0
    #: Only `math` children are read: this is a formula's hidden wrapper. Not inherited.
    formula_only: bool = False
    #: The end tags to write when the children are done.
    end: str = ""
    #: Set on the frame of the heading element only.
    heading: _Heading | None = None


class _Cleaner:
    """Writes one document's cleaned fragment into `out`; used once."""

    def __init__(self) -> None:
        self.out: list[str] = []
        self.sections: list[Section] = []
        self.images = 0
        #: The heading being written, if any. Headings are never written inside one another.
        self._heading: _Heading | None = None
        self._ids: set[str] = set()
        self._suffixes: dict[str, int] = {}

    def run(self, body: LexborNode) -> None:
        """Walk the body's descendants in document order, with an explicit stack."""
        stack = [_Frame(body.child)]
        while stack:
            frame = stack[-1]
            node = frame.child
            if node is None:
                stack.pop()
                self._close(frame)
                continue
            frame.child = node.next
            tag = node.tag
            if frame.formula_only and tag != "math":
                continue
            if tag == "-text":
                self._text(node.text_content or "")
            elif tag is not None and tag[0] != "-":  # comments and doctypes are not written
                opened = self._open(node, tag, frame)
                if opened is not None:
                    stack.append(opened)

    def _text(self, text: str) -> None:
        """Write a text node, and remember it if it is part of a heading."""
        text = text.translate(_CONTROLS)
        self.out.append(escape(text, quote=False))
        if self._heading is not None:
            self._heading.text.append(text)

    def _open(self, node: LexborNode, tag: str, parent: _Frame) -> _Frame | None:
        """Start one element.

        Returns:
            The frame for its children, whether or not the element itself was written; None when
            it is dropped with everything inside.
        """
        attributes = node.attributes
        classes = _classes(attributes)
        if _is_dropped(node, attributes, classes):
            return None
        frame = _Frame(
            node.child,
            parent.depth + 1,
            math=parent.math,
            navbox=parent.navbox,
            item_open=parent.item_open,
            term_open=parent.term_open,
            inside=parent.inside,
            link_open=parent.link_open,
            formatting=parent.formatting,
            # A hidden element that was not dropped is a formula's wrapper.
            formula_only=_is_hidden_by_style(attributes),
        )
        if frame.math:
            if tag not in _MATHML:
                return None
        elif tag in _DROPPED_TAGS:
            return None
        frame.math = frame.math or tag == "math"
        if frame.depth > _MAX_DEPTH:
            return frame
        if frame.math:
            self.out.append(_start_tag(_MATHML[tag], _math_attributes(tag, attributes)))
            frame.end = f"</{_MATHML[tag]}>"
            return frame
        if "navbox" in classes and not frame.navbox:
            self._wrap_navbox(node, tag, frame)
        name = _HTML.get(tag)
        if name is None:  # unknown: only its children are written
            return frame
        if (
            (name == "li" and frame.item_open)
            or (name in ("dd", "dt") and frame.term_open)
            or (name in ("rt", "rp") and frame.inside != "ruby")
            or (name == "a" and frame.link_open)
            or (name in _FORMATTING and frame.formatting >= _MAX_FORMATTING)
        ):
            return frame
        if name in _HEADINGS:
            self._open_heading(name, attributes, classes, frame)
            return frame
        element = self._element(name, attributes, classes)
        if element is None:
            return frame
        name, written = element
        self.out.append(_start_tag(name, written))
        if name == "br" and self._heading is not None:
            self._heading.text.append(" ")
        if name == "pre":
            # A browser always eats one newline here, so writing one is neutral whatever follows.
            self.out.append("\n")
        if name not in _VOID:
            frame.end = f"</{name}>{frame.end}"
            frame.inside = name
        if name == "a":
            frame.link_open = True
        elif name in _FORMATTING:
            frame.formatting += 1
        if name == "li":
            frame.item_open, frame.term_open = True, False
        elif name in ("dd", "dt"):
            frame.item_open, frame.term_open = False, True
        elif name in _SCOPES:
            frame.item_open = frame.term_open = False
        return frame

    def _open_heading(
        self, name: str, attributes: Mapping[str, str | None], classes: list[str], frame: _Frame
    ) -> None:
        """Reserve the start tag of a heading; `_close` writes it once the text is known."""
        if self._heading is not None:  # a heading inside a heading: keep the text only
            return
        wanted = attributes.get("id") or ""
        self._heading = frame.heading = _Heading(
            name,
            # Claimed now, so that a `span` inside the heading cannot take the heading's own id.
            self._claim(wanted) if _is_usable_id(wanted) else None,
            _common_attributes(attributes, classes),
            len(self.out),
            not frame.navbox,
        )
        self.out.append("")
        frame.end = f"</{name}>{frame.end}"
        frame.inside = name
        frame.item_open = frame.term_open = False

    def _close(self, frame: _Frame) -> None:
        """Finish an element: fill in a heading's start tag, then write the end tags."""
        heading = frame.heading
        if heading is not None:
            text = " ".join("".join(heading.text).split())[:_MAX_HEADING]
            anchor = heading.anchor or self._claim(_anchor_from(text))
            self.out[heading.slot] = _start_tag(
                heading.name, [("id", anchor), *heading.attributes]
            )
            if text and heading.listed:
                self.sections.append(Section(int(heading.name[1]), text, anchor))
            self._heading = None
        self.out.append(frame.end)

    def _claim(self, wanted: str) -> str:
        """`wanted`, or else its stem with `_2`, `_3`, ...: neither used nor reserved.

        The count is kept per stem, which is cut short enough that any suffix fits: long ids
        that differ only near their end share one count instead of each searching from 2.
        """
        candidate = wanted
        if candidate in self._ids or candidate in _RESERVED_IDS:
            stem = wanted[:_MAX_STEM]
            number = self._suffixes.get(stem, 1)
            while candidate in self._ids or candidate in _RESERVED_IDS:
                number += 1
                candidate = f"{stem}_{number}"
            self._suffixes[stem] = number
        self._ids.add(candidate)
        return candidate

    def _wrap_navbox(self, node: LexborNode, tag: str, frame: _Frame) -> None:
        """Fold an outermost navigation box into `<details>`, if it is a block container.

        Without script this is what keeps a page with ten of them readable.
        """
        frame.navbox = True
        if tag not in _WRAPPABLE:
            return
        title = escape(_navbox_title(node), quote=False)
        self.out.append(f'<details class="wm-navbox"><summary>{title}</summary>')
        frame.end = "</details>"
        frame.inside = "details"
        frame.item_open = frame.term_open = False

    def _element(
        self, name: str, attributes: Mapping[str, str | None], classes: list[str]
    ) -> _Element | None:
        """What to write for an allowed element other than a heading.

        Returns:
            The element (a link may become a `strong` or a `span`), or None to write only its
            children.
        """
        if name == "a":
            element = _link_element(attributes, classes)
        elif name == "img":
            element = _image_element(attributes, classes)
            if element is not None:
                self.images += 1
        else:
            element = (
                name,
                _common_attributes(attributes, classes) + _own_attributes(name, attributes),
            )
        if element is None:
            return None
        identity = attributes.get("id") or ""
        if (
            (name == "span" or identity.startswith(("cite_note-", "cite_ref-")))
            and _is_usable_id(identity)
            and identity not in _RESERVED_IDS
            and identity not in self._ids
        ):
            self._ids.add(identity)
            element[1].append(("id", identity))
        if element[0] == "span" and not element[1]:
            return None
        return element


def _classes(attributes: Mapping[str, str | None]) -> list[str]:
    """The element's class tokens, as the input has them."""
    return (attributes.get("class") or "").split()


def _is_dropped(
    node: LexborNode, attributes: Mapping[str, str | None], classes: list[str]
) -> bool:
    """Whether the element is hidden on Wikipedia or is page furniture, with all it holds."""
    if not _DROPPED_CLASSES.isdisjoint(classes):
        return True
    if "hidden" in attributes or "mw:Extension/indicator" in (attributes.get("typeof") or ""):
        return True
    return _is_hidden_by_style(attributes) and not _is_math_wrapper(node, classes)


def _is_hidden_by_style(attributes: Mapping[str, str | None]) -> bool:
    """Whether the element's `style` attribute hides it."""
    style = "".join((attributes.get("style") or "").split()).lower()
    return "display:none" in style or "visibility:hidden" in style


def _is_math_wrapper(node: LexborNode, classes: list[str]) -> bool:
    """Whether this is the hidden wrapper of a formula's MathML (module docstring)."""
    if "mwe-math-mathml-a11y" not in classes:
        return False
    child = node.child
    while child is not None:
        if child.tag == "math":
            return True
        child = child.next
    return False


def _visible(node: LexborNode) -> Iterator[LexborNode]:
    """The text nodes and elements under `node` in document order, dropped subtrees left out."""
    # Each entry is a node and whether only `math` is read among it and its later siblings.
    stack = [(node.child, False)]
    while stack:
        current, formula_only = stack.pop()
        if current is None:
            continue
        stack.append((current.next, formula_only))
        tag = current.tag
        if formula_only and tag != "math":
            continue
        if tag == "-text":
            yield current
        elif tag is not None and tag[0] != "-":
            if tag in _DROPPED_TAGS or tag in ("annotation", "annotation-xml"):
                continue
            attributes = current.attributes
            if not _is_dropped(current, attributes, _classes(attributes)):
                yield current
                stack.append((current.child, _is_hidden_by_style(attributes)))


def _navbox_title(box: LexborNode) -> str:
    """The text of a navigation box's first `navbox-title`, or "Navigation"."""
    for found in _visible(box):
        if found.tag != "-text" and "navbox-title" in _classes(found.attributes):
            text = "".join(n.text_content or "" for n in _visible(found) if n.tag == "-text")
            return " ".join(text.translate(_CONTROLS).split())[:_MAX_NAVBOX_TITLE] or "Navigation"
    return "Navigation"


def _start_tag(name: str, attributes: list[tuple[str, str]]) -> str:
    """A start tag; `name` and the attribute names must be literals, values are escaped here."""
    return f"<{name}" + "".join(f' {key}="{escape(value)}"' for key, value in attributes) + ">"


def _common_attributes(
    attributes: Mapping[str, str | None], classes: list[str]
) -> list[tuple[str, str]]:
    """`class`, `lang` and `dir`, which any HTML element may carry."""
    written: list[tuple[str, str]] = []
    tokens = dict.fromkeys(token for token in classes if token in ALLOWED_CLASSES)
    align = _alignment(attributes)
    if align is not None:
        tokens[align] = None
    if tokens:
        written.append(("class", " ".join(tokens)))
    lang = attributes.get("lang") or ""
    if _LANG.fullmatch(lang):
        written.append(("lang", lang))
    direction = (attributes.get("dir") or "").lower()
    if direction in ("ltr", "rtl", "auto"):
        written.append(("dir", direction))
    return written


def _alignment(attributes: Mapping[str, str | None]) -> str | None:
    """The `wm-ta-` class for a text alignment; the only thing read from `style`."""
    style = "".join((attributes.get("style") or "").split()).lower()
    declared = _TEXT_ALIGN.findall(style)
    value = declared[-1] if declared else (attributes.get("align") or "").strip().lower()
    return _ALIGN_CLASSES.get(value)


def _own_attributes(name: str, attributes: Mapping[str, str | None]) -> list[tuple[str, str]]:
    """The attributes particular elements may carry, each validated."""
    found: list[tuple[str, str | None]] = []
    if name in ("abbr", "dfn", "span", "td", "th"):
        title = attributes.get("title")
        found.append(("title", title.translate(_CONTROLS)[:_MAX_TITLE] if title else None))
    if name in ("td", "th"):
        found.append(("colspan", _integer(attributes.get("colspan"), 1, 1000)))
        found.append(("rowspan", _integer(attributes.get("rowspan"), 1, 1000)))
    if name == "th":
        scope = (attributes.get("scope") or "").lower()
        found.append(("scope", scope if scope in ("row", "col", "rowgroup", "colgroup") else None))
    elif name in ("col", "colgroup"):
        found.append(("span", _integer(attributes.get("span"), 1, 1000)))
    elif name == "ol":
        kind = attributes.get("type")
        found.append(("start", _integer(attributes.get("start"), -999_999_999, 999_999_999)))
        found.append(("reversed", "" if "reversed" in attributes else None))
        found.append(("type", kind if kind in ("1", "a", "A", "i", "I") else None))
    elif name == "li":
        found.append(("value", _integer(attributes.get("value"), -999_999_999, 999_999_999)))
    elif name == "time":
        moment = attributes.get("datetime") or ""
        found.append(("datetime", moment if _DATETIME.fullmatch(moment) else None))
    return [(key, value) for key, value in found if value is not None]


def _math_attributes(tag: str, attributes: Mapping[str, str | None]) -> list[tuple[str, str]]:
    """The attributes of a MathML element: presentation only, and `math`'s own two."""
    written: list[tuple[str, str]] = []
    if tag == "math":
        display = attributes.get("display")
        if display in ("block", "inline"):
            written.append(("display", display))
        alttext = attributes.get("alttext")
        if alttext is not None:
            written.append(("alttext", alttext.translate(_CONTROLS)[:_MAX_ALTTEXT]))
    for key, allowed in _MATH_PRESENTATION.items():
        value = attributes.get(key)
        if value is not None and allowed.fullmatch(value):
            written.append((key, value))
    return written


def _integer(value: str | None, low: int, high: int) -> str | None:
    """`value` rewritten as an integer in `low..high`, or None."""
    if value is None or _INTEGER.fullmatch(value.strip()) is None:
        return None
    # Stripped here too: `int` refuses U+001C..U+001F, which `strip` calls whitespace.
    number = int(value.strip())
    return str(number) if low <= number <= high else None


def _link_element(attributes: Mapping[str, str | None], classes: list[str]) -> _Element | None:
    """What an `a` is written as; None when it leads nowhere the reader may send someone."""
    href = attributes.get("href") or ""
    if "mw-selflink" in classes and "#" not in href:
        return "strong", _common_attributes(attributes, ["mw-selflink"])
    if href.startswith(("./", "/wiki/")):
        query = href.partition("#")[0].partition("?")[2]
        if "new" in classes or "redlink=1" in query.split("&"):
            return "span", _common_attributes(attributes, ["new"])
    target = _link_target(href)
    if target is None:
        return None
    url, external = target
    written = [("href", url)]
    if external:
        written.append(("rel", "nofollow noreferrer noopener"))
        classes = [*classes, "external"]
    return "a", written + _common_attributes(attributes, classes)


def _link_target(href: str) -> tuple[str, bool] | None:
    """The address a link is written with, and whether it leaves the reader; None for none."""
    if href.startswith("#"):
        return "#" + quote(unquote(href[1:]), safe=_PATH_SAFE), False
    for prefix in ("./", "/wiki/"):
        if href.startswith(prefix):
            return _title_target(href[len(prefix) :])
    return _external_target(href)


def _title_target(rest: str) -> tuple[str, bool] | None:
    """The target of a link to a wiki page: the reader's article, or Wikipedia for the rest.

    Args:
        rest: The href after `./` or `/wiki/`: an encoded title, maybe a query and a fragment.
    """
    rest, _, fragment = rest.partition("#")
    title = unquote(rest.partition("?")[0]).replace("_", " ")
    fragment = unquote(fragment)
    # No title holds a dot segment, and a browser would resolve one to another of our paths.
    if any(part in (".", "..") for part in title.split("/")):
        return None
    if not title:
        return ("#" + quote(fragment, safe=_PATH_SAFE), False) if fragment else None
    prefix, colon, _ = title.partition(":")
    if not colon or " ".join(prefix.split()).casefold() not in _NAMESPACES:
        return article_path(title, fragment), False
    url = "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_"), safe=_PATH_SAFE)
    if fragment:
        url += "#" + quote(fragment, safe=_PATH_SAFE)
    return url, True


def _external_target(href: str) -> tuple[str, bool] | None:
    """An http(s) or protocol-relative URL, if it is one that may be written."""
    match = _EXTERNAL.fullmatch(f"https:{href}" if href.startswith("//") else href)
    if match is None:
        return None
    url = f"{match[1].lower()}://{match[2]}"
    if len(url) > _MAX_URL or _URL_FORBIDDEN.search(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:  # a malformed bracketed host, or one that NFKC would change
        return None
    # Userinfo serves to dress one host up as another: `https://en.wikipedia.org@evil.example/`.
    if "@" in parts.netloc or not parts.hostname:
        return None
    return url, True


def _image_element(attributes: Mapping[str, str | None], classes: list[str]) -> _Element | None:
    """What an `img` is written as; None unless it is a Wikimedia image the mirror can name."""
    ref = from_source(attributes.get("src") or "")
    if ref is None:
        return None
    written = [("src", local_url(ref))]
    srcset = _srcset(attributes.get("srcset") or "")
    if srcset:
        written.append(("srcset", srcset))
    for key in ("width", "height"):
        size = _integer(attributes.get(key), 1, 10_000)
        if size is not None:
            written.append((key, size))
    written.append(("alt", (attributes.get("alt") or "").translate(_CONTROLS)[:_MAX_ALT]))
    written += _common_attributes(attributes, classes)
    written += [("loading", "lazy"), ("decoding", "async")]
    return "img", written


def _srcset(value: str) -> str:
    """The candidates that are Wikimedia images with a density descriptor, at local addresses."""
    kept = []
    for candidate in _SRCSET_SPLIT.split(value.strip().rstrip(",")):
        parts = candidate.split()
        if len(parts) == 2 and _DENSITY.fullmatch(parts[1]):
            ref = from_source(parts[0])
            if ref is not None:
                kept.append(f"{local_url(ref)} {parts[1]}")
    return ", ".join(kept)


def _is_usable_id(value: str) -> bool:
    """Whether an id from the input may be written; `mw` starts Parsoid's own."""
    return (
        0 < len(value) <= _MAX_ID
        and not value.startswith("mw")
        and not any(c.isspace() or unicodedata.category(c) == "Cc" for c in value)
    )


def _anchor_from(text: str) -> str:
    """A heading's id made from its text, before any `_2` suffix."""
    anchor = "".join(c for c in "_".join(text.split()) if unicodedata.category(c) != "Cc")
    if anchor.startswith("mw"):
        anchor = f"_{anchor}"
    return anchor[:_MAX_ID] or "section"
