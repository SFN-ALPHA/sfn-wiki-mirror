"""The semantic catch-up: bring the semantic collection to a newer month in place, reusing vectors.

For now this module holds only the pure core, `reconcile`: given one page's article in the new
store, the same page in the store the vectors reflect, and the points the collection holds for the
page, it says which points to keep, move, embed and delete. It does no I/O: no Qdrant, no store, no
embedding server. The engine that plans a catch-up over the two stores, applies it window by
window, verifies it and finishes it lands in this module next, on top of `reconcile` and the
contract changes in `embed` (`embed_hash`, `semantic_payload`, `embeddable_passages`, the
`catchup_*` state fields, `EmbedRefused`).

Non-obvious constraints:

* **Reuse is keyed on the exact embedded text, not on chunk numbers.** A vector is a function of
  `embed.passage_embedding_text` (title, heading and passage). A heading-aware cut renumbers every
  later chunk when one chunk is inserted, and inside a long section an edit shifts the overlapping
  spans after it, so the chunk number says little about the vector. A new passage therefore takes
  the vector of any point of its page that was embedded from the same text, under any point id.
  A rename changes the title in every passage, so nothing matches and every passage is embedded; a
  disambiguation-only change leaves every text alone, so only payloads change.
* **The invariant that makes a held point's text known.** A point whose payload has no
  `embed_hash` was written by the full run (before the field existed) or by a completed catch-up,
  and holds chunk `chunk` of the text named by its `text_hash`, under the title of the store of
  the collection's `applied_snapshot` (the `old` article here). That stays true while a catch-up is
  pending, even across a change of target, because the catch-up only ever writes points that carry
  `embed_hash`. A point that carries it names its own text, whatever its `text_hash` says. A point
  that fits neither (a foreign `text_hash` with no `embed_hash`) is not a source: nothing about
  its vector is known, so it is never copied.
* **What Qdrant holds decides every write.** `reconcile` works from the points really held, not
  from a diff of the stores, so it is correct for a page in any intermediate state: untouched,
  partly applied, fully applied, or reverted to the old text after the target moved on.
* **A page that was partly applied is safe to reconcile again.** A point already overwritten
  carries `embed_hash`, so it is either already right (no operation) or a valid source under its
  true text. A point whose old content was lost to an overwrite stops being a source, and whatever
  needed it is embedded again: that costs a few embeddings and never puts a wrong vector on a
  point. Every operation is idempotent for the same reason: the destination is a point id, the
  content is a function of the text, and a repeat writes the same bytes.
* **`delta` comes from text, never from what is held.** It is the same on every call for the same
  `(target, old)`, however far the page was applied before, so the engine's running point-count
  total survives a crash and a resume. Point ids are not contiguous (a passage with no text is
  skipped, and chunks past `records.PASSAGE_STRIDE` are dropped), so deletes are the held ids
  that are not new ids, never a count.

See docs/DESIGN.md section 12.6 and docs/ROADMAP.md, "The semantic catch-up".
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from wiki_mirror.embed import embed_hash, embeddable_passages, semantic_payload
from wiki_mirror.records import Article, passage_point_id
from wiki_mirror.text.sanitize import Chunk

__all__ = [
    "HeldPoint",
    "PageOps",
    "reconcile",
]


@dataclass(frozen=True, slots=True)
class HeldPoint:
    """One point the semantic collection holds for a page, as a payload-only scroll returns it.

    No vector is read to reconcile: what a point's vector was made from is named by its payload
    (`embed_hash`, or the invariant in the module docstring), so a point is described by its id and
    its payload fields alone.
    """

    #: The Qdrant point id, `records.passage_point_id(page_id, chunk)`.
    point_id: int
    #: The payload's `chunk`: the passage number the point was written for.
    chunk: int
    #: The payload's `text_hash`: the article text version the passage was cut from.
    text_hash: int
    #: The payload's `embed_hash` (`embed.embed_hash`), or None for a point written before the
    #: field existed, whose embedded text is then inferred (module docstring).
    embed_hash: int | None
    revision_id: int
    #: The payload's `section` (the heading path).
    section: str
    disambiguation: bool


@dataclass(frozen=True, slots=True)
class PageOps:
    """What one page needs written to bring the collection to the target, and no more.

    Every tuple is in ascending destination point id order, so a page's operations are the same
    on every call and a window's batches are reproducible. Nothing here holds a vector: moves name
    the source point whose vector is to be read, and embeds name the text to be sent for one.
    """

    #: `(point id, full new payload)`: the point's vector is right, its payload is not. No vector
    #: is read or written.
    keep_updates: tuple[tuple[int, dict[str, Any]], ...]
    #: `(source point id, destination point id, payload)`: upsert the destination with the vector
    #: of the source point (a vector made from the same text), and the new payload.
    moves: tuple[tuple[int, int, dict[str, Any]], ...]
    #: `(destination point id, text to embed, payload)`: no held point was made from this text.
    embeds: tuple[tuple[int, str, dict[str, Any]], ...]
    #: Held point ids that are no longer a passage of the page. Applied after the moves have read
    #: their sources, because a source may be among them.
    deletes: tuple[int, ...]
    #: `|passages(target)| - |passages(old)|`, from the two articles' text alone: how much the
    #: collection's point count changes for this page once the page is fully applied.
    delta: int


def reconcile(
    page_id: int,
    target: Article | None,
    old: Article | None,
    held: Sequence[HeldPoint],
) -> PageOps:
    """The operations that make the points held for one page equal to the page in the target store.

    Pure and deterministic. A page's passages are `embed.embeddable_passages`, the very cut the
    full run embeds, and a passage's point id is `records.passage_point_id(page_id, chunk.index)`.
    For each new passage `n` with destination id `d` and embedded-text hash `e(n)`
    (`embed.embed_hash`):

    * `d` is held and was made from the text `e(n)`: no operation if the held payload already
      equals the new one in every field (what makes a resume cheap and idempotent), else a keep
      update.
    * else some held point (the source) was made from the text `e(n)`: a move, the destination
      taking the source's vector. Two held points made from one text are equally good sources; the
      lowest id is taken so the result does not depend on the order of `held`.
    * else an embed.

    Held ids that are not new ids are deleted. A removed page (`target` None) deletes every held
    point and does nothing else.

    The text a held point was made from is its `embed_hash` when it has one; otherwise, when
    `old` exists, the point carries `old`'s `text_hash` and `chunk` is one of `old`'s passages, it
    is `embed.embed_hash(old, that chunk)` (the invariant in the module docstring); otherwise it is
    unknown, and the point is neither kept nor used as a source. A point of unknown text sitting
    on a new id is simply overwritten.

    Why running this again after a partly applied page is safe: see the module docstring. In
    short, an overwritten point names its new text through `embed_hash`, and a point whose old
    content was overwritten is no longer a source, so a vector is never copied from a point that
    no longer holds the text it is believed to.

    Args:
        page_id: The page. Every held point is for this page (a scroll filtered on `page_id`).
        target: The page in the store the collection is being brought to; None if it was removed.
        old: The page in the store of the collection's `applied_snapshot`; None if it did not exist
            there (added since).
        held: The points the collection holds for the page now, in any order, from a payload-only
            scroll. Not modified.

    Returns:
        The page's operations, and `PageOps.delta`, computed from `target` and `old` only.

    Raises:
        ValueError: `target` or `old` is not the page `page_id`; writing under the wrong page's
            ids would put wrong vectors on another page's points, so it is refused outright.
    """
    for article in (target, old):
        if article is not None and article.page_id != page_id:
            msg = f"an article of page {article.page_id} given for page {page_id}"
            raise ValueError(msg)

    new_passages = embeddable_passages(target)[0] if target is not None else []
    old_passages = embeddable_passages(old)[0] if old is not None else []
    delta = len(new_passages) - len(old_passages)

    held_by_id = {point.point_id: point for point in held}
    if target is None:
        return PageOps((), (), (), tuple(sorted(held_by_id)), delta)

    old_chunks = {chunk.index: chunk for chunk, _ in old_passages}
    # The text each held point was made from, where it is known.
    made_from: dict[int, int] = {}
    # Embedded-text hash -> the lowest id of a held point made from it.
    sources: dict[int, int] = {}
    for point_id in sorted(held_by_id):
        known = _made_from(held_by_id[point_id], old, old_chunks)
        if known is not None:
            made_from[point_id] = known
            sources.setdefault(known, point_id)

    keep_updates: list[tuple[int, dict[str, Any]]] = []
    moves: list[tuple[int, int, dict[str, Any]]] = []
    embeds: list[tuple[int, str, dict[str, Any]]] = []
    new_ids: set[int] = set()
    # Chunk numbers ascend in document order, so destination ids do too.
    for chunk, text in new_passages:
        destination = passage_point_id(page_id, chunk.index)
        payload = semantic_payload(target, chunk)
        wanted = payload["embed_hash"]
        new_ids.add(destination)
        if made_from.get(destination) == wanted:
            if _stored_payload(page_id, held_by_id[destination]) != payload:
                keep_updates.append((destination, payload))
        elif wanted in sources:
            moves.append((sources[wanted], destination, payload))
        else:
            embeds.append((destination, text, payload))

    deletes = tuple(sorted(point_id for point_id in held_by_id if point_id not in new_ids))
    return PageOps(tuple(keep_updates), tuple(moves), tuple(embeds), deletes, delta)


def _made_from(point: HeldPoint, old: Article | None, old_chunks: dict[int, Chunk]) -> int | None:
    """The `embed_hash` of the text a held point's vector was made from, or None if unknown.

    Args:
        point: The held point.
        old: The page in the store of the collection's `applied_snapshot`, or None.
        old_chunks: The chunks of `old`'s passages (`embed.embeddable_passages`) by chunk number.

    Returns:
        The point's own `embed_hash` when it has one. Otherwise, by the invariant in the module
        docstring, the hash of chunk `point.chunk` of `old` when the point was cut from `old`'s
        text. None for anything else: such a point's vector is never trusted.
    """
    if point.embed_hash is not None:
        return point.embed_hash
    if old is None or point.text_hash != old.text_hash:
        return None
    chunk = old_chunks.get(point.chunk)
    return None if chunk is None else embed_hash(old, chunk)


def _stored_payload(page_id: int, point: HeldPoint) -> dict[str, Any]:
    """The payload a held point has, rebuilt from its fields, to compare with a new payload.

    Same keys as `embed.semantic_payload`. A point with no `embed_hash` has no such key, so it
    never equals a new payload and is rewritten: the way a legacy point gains its hash.

    Args:
        page_id: The page every held point belongs to (the scroll's filter, so not in `HeldPoint`).
        point: The held point.
    """
    payload: dict[str, Any] = {
        "page_id": page_id,
        "revision_id": point.revision_id,
        "chunk": point.chunk,
        "section": point.section,
        "disambiguation": point.disambiguation,
        "text_hash": point.text_hash,
    }
    if point.embed_hash is not None:
        payload["embed_hash"] = point.embed_hash
    return payload
