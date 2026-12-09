"""What a passage is indexed under: the section separator and `compose_indexed_text`.

`sanitize` builds each chunk's section path with `SECTION_SEPARATOR`, and `passages` (and
`Chunk.indexed_text`) call `compose_indexed_text` to make the string that `index` encodes for the
keyword vector and `embed` sends to the embedding server (`embed.TEXT_FORM`), one string per
passage.

Non-obvious constraints:

* **Frozen with the rest of `text/`.** The string composed here is what every stored keyword
  vector was encoded from, and the embedding run used the same form (docs/DECISIONS.md D7), so
  changing it needs a keyword re-index and a re-embed. A changed form must also come with a new
  `embed.TEXT_FORM`: without one, a resumed or repaired run would mix two kinds of vector in one
  collection unnoticed (see `embed.passage_embedding_text`). Changing the separator changes the
  section paths the chunker emits, which needs `CHUNKER_VERSION` bumped by hand and a rebuild
  (docs/DESIGN.md section 12.7).
* **The title is part of the string.** A passage deep in a long article (under "## Development")
  is still reachable by the article's title; see `compose_indexed_text`.
"""

from __future__ import annotations

__all__ = ["SECTION_SEPARATOR", "compose_indexed_text"]

#: Joins the headings of a section path. A guillemet rather than a slash or a colon because
#: a heading is free text and routinely contains both ("Results: 2019/20", "AC/DC
#: discography"), and a client can split a payload's `section` on this to recover the levels.
SECTION_SEPARATOR = " › "  # noqa: RUF001 - U+203A, deliberately not ">"


def compose_indexed_text(text: str, heading: str = "", title: str = "") -> str:
    """The one definition of what a chunk is indexed under.

    Both vectors (dense embedding and sparse encoding) are built from this string, so a
    query's keyword terms meet the same text the stored vector was made from. A passage reading
    "It first flew in 1952" is near-useless alone and findable under "Development" in the article
    "Avro Vulcan".

    Args:
        text: The plain chunk text.
        heading: The section heading the chunk sits under, if any.
        title: The article title, as context. Put in front of every chunk so a passage deep in
            an article is still reachable by the article's title. Dropped when it equals the
            heading, where repeating it would only double that chunk's weight on those words.

    Returns:
        ``title``, ``heading`` and ``text`` joined by blank lines, empty parts skipped.
    """
    title = title.strip()
    heading = heading.strip()
    if title.casefold() == heading.casefold():
        title = ""
    return "\n\n".join(part for part in (title, heading, text.strip()) if part)
