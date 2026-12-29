"""Turns one article's stored plain text back into typed blocks and a table of contents.

How it fits: `reader.pages` calls `parse_article` on `Article.text` and hands the result to
`templates/article.html`, which does the escaping; `anchor_for` also builds the fragment of a
search result's link. The format read here is the one `wiki_mirror.parse` writes (its module
docstring and `_Walker.finish`), after `text.sanitize`.

Design pointer: docs/ROADMAP.md "The reader".

Non-obvious constraints:

* **Pure and total.** The text is untrusted and the format is a convention, not a guarantee:
  anything that matches no rule is a paragraph, and no string may make this raise.
* **Heading lines are found line by line**, as the chunker finds them, whether or not a blank
  line follows, so a search result's section names a heading the page has.
* **The infobox is lifted out only when its heading precedes every other heading**, which is
  where the parser puts it; a later section that happens to be called "Infobox" stays a section.
* **A one-row table with no caption is indistinguishable from prose containing a `|`**, and is
  shown as a paragraph.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import ClassVar, Final

#: A section heading line. The parser writes levels 2 to 6; level 1 is the article's title and
#: never appears in the text, so a single `#` is prose.
_HEADING: Final = re.compile(r"(#{2,6})\s+(\S.*)")

#: The pipe between two table cells: space (or line end) on both sides, so `$|x|$` stays whole.
#: An empty cell leaves a pipe at the start or end of the line (`sanitize` trims and collapses
#: the spaces around it), which this still finds.
_CELL_BREAK: Final = re.compile(r"(?<![^ ])\|(?![^ ])")

#: The last line of a data table the parser cut at its row limit (`parse._Walker._table_lines`).
_TRUNCATION: Final = re.compile(r"\((table truncated: \d+ more rows)\)")

#: Line prefixes the parser writes.
_CAPTION_PREFIX: Final = "Table: "
_FIGURE_PREFIX: Final = "Figure: "
_ITEM_PREFIX: Final = "- "

#: The heading the parser files the lead's infobox under (`parse._Walker._release_infobox`). It
#: is also the id the template gives the infobox, so a search result in it has somewhere to land.
_INFOBOX: Final = "Infobox"


@dataclass(frozen=True, slots=True)
class Heading:
    """A section heading."""

    kind: ClassVar[str] = "heading"
    #: 2 to 6, the HTML heading level.
    level: int
    text: str
    #: The element id, unique within the article.
    anchor: str


@dataclass(frozen=True, slots=True)
class Paragraph:
    """A run of prose."""

    kind: ClassVar[str] = "paragraph"
    text: str


@dataclass(frozen=True, slots=True)
class ListBlock:
    """Consecutive list items; the parser has already flattened any nesting."""

    kind: ClassVar[str] = "list"
    items: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Figure:
    """The caption of a figure whose image the mirror does not keep."""

    kind: ClassVar[str] = "figure"
    caption: str


@dataclass(frozen=True, slots=True)
class Table:
    """A data table."""

    kind: ClassVar[str] = "table"
    caption: str | None
    #: The first row, which the parser writes header first; empty when the table has no rows.
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    #: The cells in the widest row, so a one-cell row can span the table.
    columns: int
    #: "table truncated: N more rows", or None when the whole table is here.
    truncation: str | None


@dataclass(frozen=True, slots=True)
class InfoboxRow:
    """One line of an infobox."""

    #: None for a title or header row, which has only a value.
    label: str | None
    value: str


@dataclass(frozen=True, slots=True)
class Infobox:
    """The lead's infobox, placed beside the lead rather than in the flow."""

    rows: tuple[InfoboxRow, ...]


Block = Heading | Paragraph | ListBlock | Figure | Table


@dataclass(frozen=True, slots=True)
class TocEntry:
    """One line of the table of contents, with the headings nested under it."""

    text: str
    anchor: str
    level: int
    children: tuple[TocEntry, ...]


@dataclass(frozen=True, slots=True)
class ArticleBody:
    """An article's text, ready for the page."""

    #: The blocks before the first section heading.
    lead: tuple[Block, ...]
    infobox: Infobox | None
    #: Everything from the first section heading on.
    sections: tuple[Block, ...]
    contents: tuple[TocEntry, ...]


def anchor_for(heading: str) -> str:
    """The element id of a heading, as Wikipedia makes it: spaces become underscores.

    Args:
        heading: The heading's text.

    Returns:
        The anchor before any `_2` suffix a repeated heading gets.
    """
    return "_".join(heading.split())


def parse_article(text: str) -> ArticleBody:
    """Read an article's stored text into blocks.

    Args:
        text: `Article.text`; any string is accepted.

    Returns:
        The lead, the infobox lifted out of it, the rest, and the table of contents.
    """
    lead: list[Block] = []
    sections: list[Block] = []
    headings: list[Heading] = []
    rows: list[InfoboxRow] = []
    taken: set[str] = set()
    in_infobox = False
    for chunk in _chunks(text):
        if isinstance(chunk, list):
            if in_infobox:
                rows.extend(_infobox_row(line) for line in chunk)
            else:
                (sections if headings else lead).extend(_blocks(chunk))
            continue
        level, title = chunk
        in_infobox = not headings and level == 2 and title == _INFOBOX
        if in_infobox:
            taken.add(_INFOBOX)
            continue
        heading = Heading(level, title, _unique(anchor_for(title), taken))
        headings.append(heading)
        sections.append(heading)
    return ArticleBody(
        lead=tuple(lead),
        infobox=Infobox(tuple(rows)) if rows else None,
        sections=tuple(sections),
        contents=_contents(headings),
    )


def _chunks(text: str) -> Iterator[tuple[int, str] | list[str]]:
    """Cut the text into headings, as `(level, title)`, and blocks, as lists of lines."""
    pending: list[str] = []
    # The added empty line ends the last block.
    for raw in [*text.split("\n"), ""]:
        line = raw.rstrip()
        heading = _HEADING.fullmatch(line)
        if line and heading is None:
            pending.append(line)
            continue
        if pending:
            yield pending
            pending = []
        if heading is not None:
            yield len(heading[1]), heading[2]


def _blocks(lines: list[str]) -> list[Block]:
    """Decide what one block of lines is.

    Only tables, lists and infoboxes span lines in the parser's output, so a block that is none of
    them is shown as one paragraph per line.
    """
    several = len(lines) > 1
    if several and (lines[0].startswith(_CAPTION_PREFIX) or _TRUNCATION.fullmatch(lines[-1])):
        return [_table(lines)]
    if all(line.startswith(_ITEM_PREFIX) for line in lines):
        return [ListBlock(tuple(line.removeprefix(_ITEM_PREFIX).strip() for line in lines))]
    # Any row may lack a pipe (a cell spanning the table), so one with a pipe is enough.
    if several and any(_CELL_BREAK.search(line) for line in lines):
        return [_table(lines)]
    return [_paragraph(line.strip()) for line in lines]


def _paragraph(line: str) -> Paragraph | Figure:
    """A single line of prose, or a figure's caption."""
    if line.startswith(_FIGURE_PREFIX):
        return Figure(line.removeprefix(_FIGURE_PREFIX))
    return Paragraph(line)


def _table(lines: list[str]) -> Table:
    """Read a table block: an optional caption, the rows, an optional truncation note."""
    caption = None
    if lines[0].startswith(_CAPTION_PREFIX):
        caption = lines[0].removeprefix(_CAPTION_PREFIX)
        lines = lines[1:]
    truncation = None
    if lines and (note := _TRUNCATION.fullmatch(lines[-1])):
        truncation = note[1]
        lines = lines[:-1]
    rows = [tuple(cell.strip() for cell in _CELL_BREAK.split(line)) for line in lines]
    return Table(
        caption=caption,
        header=rows[0] if rows else (),
        rows=tuple(rows[1:]),
        columns=max((len(row) for row in rows), default=0),
        truncation=truncation,
    )


def _infobox_row(line: str) -> InfoboxRow:
    """A `label: value` line, or a bare title or header row."""
    label, separator, value = line.strip().partition(": ")
    if separator:
        return InfoboxRow(label, value)
    return InfoboxRow(None, label)


def _unique(anchor: str, taken: set[str]) -> str:
    """`anchor`, or with `_2`, `_3`, ... when it is already in `taken`; records the answer."""
    candidate, number = anchor, 1
    while candidate in taken:
        number += 1
        candidate = f"{anchor}_{number}"
    taken.add(candidate)
    return candidate


def _contents(headings: Sequence[Heading]) -> tuple[TocEntry, ...]:
    """Nest headings by level: each takes the deeper ones that follow it.

    The recursion goes one heading level down each time, so it is at most five deep.
    """
    entries: list[TocEntry] = []
    start = 0
    while start < len(headings):
        head = headings[start]
        end = start + 1
        while end < len(headings) and headings[end].level > head.level:
            end += 1
        children = _contents(headings[start + 1 : end])
        entries.append(TocEntry(head.text, head.anchor, head.level, children))
        start = end
    return tuple(entries)
