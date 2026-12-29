"""Qualifies `reader.article`: the stored plain text read back into typed blocks and contents.

Covers the lead, infobox and section split, lists, tables, figure captions, anchors and the
nested contents, over hand-written text in the parser's format and over the eight real
Enterprise records. Failure paths named: empty text, text with no headings, and input that only
looks like the format (a lone `#`, a `|` in prose, a `- ` line inside a paragraph, a caption with
no rows), none of which may raise.
"""

from __future__ import annotations

import pytest

from wiki_mirror.parse import parse_record
from wiki_mirror.reader.article import (
    ArticleBody,
    Figure,
    Heading,
    Infobox,
    InfoboxRow,
    ListBlock,
    Paragraph,
    Table,
    anchor_for,
    parse_article,
)

pytestmark = pytest.mark.unit

_TEXT = """A zeppelin is a rigid airship.

It was named after a count.

## Infobox

Zeppelin
Type: Rigid airship
Role: Transport: passengers

## History

The first one flew over a lake.

### Early flights

- One
- Two

## Design

Figure: A hull being built"""


def test_parse_article_lead_infobox_and_sections_are_split() -> None:
    body = parse_article(_TEXT)
    assert body.lead == (
        Paragraph("A zeppelin is a rigid airship."),
        Paragraph("It was named after a count."),
    )
    assert body.sections[0] == Heading(2, "History", "History")


def test_parse_article_infobox_is_lifted_and_absent_from_the_contents() -> None:
    body = parse_article(_TEXT)
    assert body.infobox == Infobox(
        (
            InfoboxRow(None, "Zeppelin"),
            InfoboxRow("Type", "Rigid airship"),
            InfoboxRow("Role", "Transport: passengers"),
        )
    )
    assert [entry.text for entry in body.contents] == ["History", "Design"]
    assert not any(isinstance(b, Heading) and b.text == "Infobox" for b in body.sections)


def test_parse_article_infobox_section_after_a_heading_stays_a_section() -> None:
    body = parse_article("Lead.\n\n## Templates\n\nText.\n\n## Infobox\n\nAbout the box.")
    assert body.infobox is None
    assert [entry.text for entry in body.contents] == ["Templates", "Infobox"]


def test_parse_article_adjacent_items_are_one_list() -> None:
    body = parse_article("- One\n- Two\n- Three\n\n- Four")
    assert body.lead == (ListBlock(("One", "Two", "Three")), ListBlock(("Four",)))


def test_parse_article_table_with_caption_header_and_truncation_note() -> None:
    body = parse_article(
        "Table: Flights\nYear | Ship\n1900 | LZ 1\n1906 | LZ 2\n(table truncated: 3 more rows)"
    )
    assert body.lead == (
        Table(
            caption="Flights",
            header=("Year", "Ship"),
            rows=(("1900", "LZ 1"), ("1906", "LZ 2")),
            columns=2,
            truncation="table truncated: 3 more rows",
        ),
    )


def test_parse_article_table_empty_cells_keep_their_columns() -> None:
    (table,) = parse_article("| B | C\n1 | | 3\nA spanning row\n4 | 5 |").lead
    assert isinstance(table, Table)
    assert table.header == ("", "B", "C")
    assert table.rows == (("1", "", "3"), ("A spanning row",), ("4", "5", ""))
    assert table.columns == 3


def test_parse_article_caption_and_truncation_only_is_a_table_without_rows() -> None:
    (table,) = parse_article("Table: Empty\n(table truncated: 1 more rows)").lead
    assert isinstance(table, Table)
    assert (table.header, table.rows, table.columns) == ((), (), 0)


def test_parse_article_figure_line_is_a_caption() -> None:
    assert parse_article(_TEXT).sections[-1] == Figure("A hull being built")


def test_parse_article_repeated_headings_get_unique_anchors() -> None:
    body = parse_article("## Early life\n\na\n\n## Early life\n\nb\n\n## Early life\n\nc")
    assert [entry.anchor for entry in body.contents] == [
        "Early_life",
        "Early_life_2",
        "Early_life_3",
    ]


def test_parse_article_contents_nest_by_heading_level() -> None:
    body = parse_article("## A\n## B\n### B1\n#### B1a\n### B2\n## C\n#### C deep")
    shape = [(e.text, [(c.text, [g.text for g in c.children]) for c in e.children]) for e in
             body.contents]  # fmt: skip
    assert shape == [("A", []), ("B", [("B1", ["B1a"]), ("B2", [])]), ("C", [("C deep", [])])]


def test_parse_article_heading_without_a_blank_line_is_still_a_heading() -> None:
    body = parse_article("Lead.\n## History\nText.")
    assert body.lead == (Paragraph("Lead."),)
    assert body.sections == (Heading(2, "History", "History"), Paragraph("Text."))


@pytest.mark.parametrize("text", ["", "\n\n\n", "   "])
def test_parse_article_empty_text_has_no_blocks(text: str) -> None:
    assert parse_article(text) == ArticleBody((), None, (), ())


def test_parse_article_text_without_headings_is_all_lead() -> None:
    body = parse_article("One.\n\nTwo.")
    assert (len(body.lead), body.sections, body.contents) == (2, (), ())


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("#", (Paragraph("#"),)),
        ("##", (Paragraph("##"),)),
        ("# Not a section", (Paragraph("# Not a section"),)),
        ("The odds P(A | B) are low.", (Paragraph("The odds P(A | B) are low."),)),
        ("Norm $|x|$\nand $|y|$", (Paragraph("Norm $|x|$"), Paragraph("and $|y|$"))),
        ("Prose first\n- then a dash", (Paragraph("Prose first"), Paragraph("- then a dash"))),
        ("Table: no rows at all", (Paragraph("Table: no rows at all"),)),
    ],
)
def test_parse_article_odd_input_is_shown_as_prose(
    text: str, expected: tuple[Paragraph, ...]
) -> None:
    assert parse_article(text).lead == expected


def test_anchor_for_spaces_become_underscores() -> None:
    assert anchor_for("Life and  work") == "Life_and_work"


def test_parse_article_every_real_record_converts(
    wme_records: dict[str, dict[str, object]],
) -> None:
    articles = [parse_record(record) for record in wme_records.values()]
    parsed = [parse_article(article.text) for article in articles if article is not None]
    assert len(parsed) == len(wme_records) == 8
    assert all(body.lead or body.sections or body.infobox for body in parsed)
