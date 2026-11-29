"""Qualifies the catch-up's per-page reconcile: which points to keep, move, embed and delete.

`catchup.reconcile` is pure, so these tests need no Qdrant and no embedder. A page is built with
`make_article` as markdown sections (each one chunk, so a section inserted in the middle renumbers
every chunk after it, as it does on the real corpus), and the points a full run would hold for it
are described by `_Collection`, a model of one page's slice of the collection in which a "vector"
is the text it was embedded from. Applying a `PageOps` to that model, wholly or part way, and then
comparing it with what a full run over the new article writes (`_Collection.full_run`) is the
oracle: it shows a wrong vector on a point, which no assertion on the operations alone would.

Failure paths named here: a removed page, a page that shrank, ids that are not contiguous, a point
of unknown text (a foreign `text_hash`, or no old article to name it), a source overwritten by an
earlier part-applied run, a page that was reverted after the target moved on, and a reconcile
repeated after every possible partial application.

See docs/DESIGN.md section 12.6.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import pytest

from tests.fixtures.wiki_mirror_fakes import make_article
from wiki_mirror import embed
from wiki_mirror.catchup import HeldPoint, PageOps, reconcile
from wiki_mirror.embed import embeddable_passages, passage_embedding_text, semantic_payload
from wiki_mirror.records import Article, passage_point_id
from wiki_mirror.text.sanitize import Chunk

pytestmark = pytest.mark.unit

_PAGE = 7
_FILLER = "The committee reviewed the proposal and recorded its findings in the minutes. "


def _para(topic: str) -> str:
    """A passage-sized paragraph of its own, so every section's text is distinct."""
    return f"{topic} is covered here at some length. {_FILLER}"


#: Five sections, so five chunks (0 to 4): each is well under the chunk size and over the minimum.
_SECTIONS = {
    "": _para("The lead"),
    "History": _para("History"),
    "Geography": _para("Geography"),
    "Economy": _para("Economy"),
    "Culture": _para("Culture"),
}


def _page(sections: dict[str, str] | None = None, **kw: Any) -> Article:
    """The test page: title `Atlantis`, revision 71, the five sections unless others are given."""
    fields: dict[str, Any] = {"revision_id": 71}
    fields.update(kw)
    title = fields.pop("title", "Atlantis")
    return make_article(_PAGE, title, dict(sections or _SECTIONS), **fields)


def _with(sections: dict[str, str], *, after: str, heading: str, body: str) -> dict[str, str]:
    """The sections with one more inserted after `after`."""
    out: dict[str, str] = {}
    for name, text in sections.items():
        out[name] = text
        if name == after:
            out[heading] = body
    return out


def _id(chunk: int) -> int:
    """The point id of the page's passage `chunk`."""
    return passage_point_id(_PAGE, chunk)


@dataclass
class _Point:
    """One point: its payload and a stand-in for its vector, the text it was embedded from."""

    payload: dict[str, Any]
    vector: str


class _Collection:
    """The points a collection holds for one page, with the writes a catch-up makes to them."""

    def __init__(self, points: dict[int, _Point]) -> None:
        """Hold the points by id."""
        self.points = points

    @classmethod
    def full_run(cls, article: Article, *, legacy: bool = False) -> _Collection:
        """What a full run over `article` writes; `legacy` leaves out `embed_hash`, as before it."""
        points: dict[int, _Point] = {}
        for chunk, text in embeddable_passages(article)[0]:
            payload = semantic_payload(article, chunk)
            if legacy:
                del payload["embed_hash"]
            points[passage_point_id(article.page_id, chunk.index)] = _Point(payload, text)
        return cls(points)

    def held(self) -> list[HeldPoint]:
        """The points as a payload-only scroll returns them, in descending id order."""
        return [
            HeldPoint(
                point_id=point_id,
                chunk=point.payload["chunk"],
                text_hash=point.payload["text_hash"],
                embed_hash=point.payload.get("embed_hash"),
                revision_id=point.payload["revision_id"],
                section=point.payload["section"],
                disambiguation=point.payload["disambiguation"],
            )
            for point_id, point in sorted(self.points.items(), reverse=True)
        ]

    def apply(self, ops: PageOps, *, upserts: int | None = None) -> None:
        """Apply the operations as the engine does: upserts, then payload updates, then deletes.

        Every move's vector is read before the first write, as the engine reads a window's move
        sources. `upserts` stops after that many upserts (in ascending destination order), as a
        crash would, and then neither the payload updates nor the deletes happen.
        """
        vectors = {point_id: point.vector for point_id, point in self.points.items()}
        writes = sorted(
            [(dst, vectors[src], payload) for src, dst, payload in ops.moves]
            + [(dst, text, payload) for dst, text, payload in ops.embeds],
            key=lambda write: write[0],
        )
        for destination, vector, payload in writes[:upserts]:
            self.points[destination] = _Point(dict(payload), vector)
        if upserts is not None:
            return
        for point_id, payload in ops.keep_updates:
            self.points[point_id].payload.update(payload)
        for point_id in ops.deletes:
            del self.points[point_id]


def _chunk(article: Article, index: int) -> Chunk:
    """The article's passage number `index`."""
    return next(chunk for chunk, _ in embeddable_passages(article)[0] if chunk.index == index)


# -- the page keeps its text ---------------------------------------------------------------------


def test_reconcile_unchanged_text_keeps_every_point_and_updates_payload() -> None:
    old = _page()
    target = _page(revision_id=72)
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    assert [point_id for point_id, _ in ops.keep_updates] == [_id(n) for n in range(5)]
    assert (ops.moves, ops.embeds, ops.deletes, ops.delta) == ((), (), (), 0)
    for number, (_, payload) in enumerate(ops.keep_updates):
        assert payload["revision_id"] == 72
        assert payload["embed_hash"] == embed.embed_hash(target, _chunk(target, number))
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_disambiguation_only_updates_payload_without_vectors() -> None:
    old = _page()
    target = _page(is_disambiguation=True)
    held = _Collection.full_run(old)
    ops = reconcile(_PAGE, target, old, held.held())
    assert [point_id for point_id, _ in ops.keep_updates] == [_id(n) for n in range(5)]
    assert all(payload["disambiguation"] is True for _, payload in ops.keep_updates)
    assert (ops.moves, ops.embeds, ops.deletes, ops.delta) == ((), (), (), 0)
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_already_applied_page_yields_no_ops() -> None:
    target = _page(revision_id=72)
    held = _Collection.full_run(target)
    ops = reconcile(_PAGE, target, _page(), held.held())
    assert ops == PageOps((), (), (), (), 0)


def test_reconcile_a_page_applied_by_an_earlier_run_yields_no_ops_when_reconciled_again() -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True)
    held.apply(reconcile(_PAGE, target, old, held.held()))
    assert reconcile(_PAGE, target, old, held.held()) == PageOps((), (), (), (), 1)


# -- the page's text changes ---------------------------------------------------------------------


def test_reconcile_inserted_section_moves_shifted_chunks() -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    # History, Geography, Economy and Culture each move up one chunk number, whole.
    assert [(src, dst) for src, dst, _ in ops.moves] == [
        (_id(1), _id(2)),
        (_id(2), _id(3)),
        (_id(3), _id(4)),
        (_id(4), _id(5)),
    ]
    # The new section is the only text sent to the embedding server.
    assert [(dst, text) for dst, text, _ in ops.embeds] == [
        (_id(1), passage_embedding_text(target, _chunk(target, 1)))
    ]
    assert [point_id for point_id, _ in ops.keep_updates] == [_id(0)]
    assert (ops.deletes, ops.delta) == ((), 1)
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_edited_chunk_is_embedded_and_neighbours_kept() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")})
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    assert [dst for dst, _, _ in ops.embeds] == [_id(2)]
    assert [point_id for point_id, _ in ops.keep_updates] == [_id(0), _id(1), _id(3), _id(4)]
    assert (ops.moves, ops.deletes, ops.delta) == ((), (), 0)
    # The kept points carry the page's new text hash, which is the only thing that changed.
    assert {payload["text_hash"] for _, payload in ops.keep_updates} == {target.text_hash}
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_rename_embeds_every_passage() -> None:
    old = _page()
    target = _page(title="Poseidonis")
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    assert [dst for dst, _, _ in ops.embeds] == [_id(n) for n in range(5)]
    assert all("Poseidonis" in text for _, text, _ in ops.embeds)
    assert (ops.keep_updates, ops.moves, ops.deletes, ops.delta) == ((), (), (), 0)
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_added_page_embeds_all() -> None:
    target = _page()
    ops = reconcile(_PAGE, target, None, [])
    assert [dst for dst, _, _ in ops.embeds] == [_id(n) for n in range(5)]
    assert [text for _, text, _ in ops.embeds] == [
        text for _, text in embeddable_passages(target)[0]
    ]
    assert (ops.keep_updates, ops.moves, ops.deletes, ops.delta) == ((), (), (), 5)
    held = _Collection({})
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_removed_page_deletes_every_held_point() -> None:
    old = _page()
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, None, old, held.held())
    assert ops == PageOps((), (), (), tuple(_id(n) for n in range(5)), -5)
    held.apply(ops)
    assert held.points == {}


def test_reconcile_shrunk_page_deletes_held_minus_new_ids() -> None:
    old = _page()
    target = _page({name: text for name, text in _SECTIONS.items() if name != "Culture"})
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    assert ops.deletes == (_id(4),)
    assert [point_id for point_id, _ in ops.keep_updates] == [_id(n) for n in range(4)]
    assert (ops.moves, ops.embeds, ops.delta) == ((), (), -1)
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_noncontiguous_ids_are_not_deleted_wrongly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A passage with no text at all (here: no title, no heading, no body) gets no point, so the
    # page's ids are 0, 2, 3 and a count of three passages would wrongly spare 3 and delete 2.
    real = embed.indexable_chunks

    def with_a_hole(article: Article) -> tuple[list[Chunk], int]:
        chunks, dropped = real(article)
        shifted = [replace(chunk, index=chunk.index + 1) for chunk in chunks[1:]]
        return [chunks[0], Chunk(index=1, text=""), *shifted], dropped

    monkeypatch.setattr(embed, "indexable_chunks", with_a_hole)
    sections = {"": _para("The lead"), "History": _para("History"), "Culture": _para("Culture")}
    target = _page(sections, title="")
    held = _Collection.full_run(target, legacy=True)
    assert sorted(held.points) == [_id(0), _id(2), _id(3)]
    stray = replace(held.held()[0], point_id=_id(4), chunk=4)
    ops = reconcile(_PAGE, target, target, [*held.held(), stray])
    assert ops.deletes == (_id(4),)
    assert [point_id for point_id, _ in ops.keep_updates] == [_id(0), _id(2), _id(3)]
    assert (ops.moves, ops.embeds, ops.delta) == ((), (), 0)


# -- what a held point's vector is known to be made from ----------------------------------------


def test_reconcile_point_without_embed_hash_and_foreign_text_hash_is_not_a_source() -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True)
    # The point at chunk 1 claims another version of the text, and carries no embed hash, so
    # nothing says what its vector is. History must not be copied from it.
    held.points[_id(1)].payload["text_hash"] = old.text_hash ^ 1
    ops = reconcile(_PAGE, target, old, held.held())
    assert _id(1) not in {src for src, _, _ in ops.moves}
    history = passage_embedding_text(target, _chunk(target, 2))
    assert history in {text for _, text, _ in ops.embeds}
    assert [(src, dst) for src, dst, _ in ops.moves] == [
        (_id(2), _id(3)),
        (_id(3), _id(4)),
        (_id(4), _id(5)),
    ]


def test_reconcile_point_without_embed_hash_and_no_old_article_is_not_a_source() -> None:
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(_page(), legacy=True)
    ops = reconcile(_PAGE, target, None, held.held())
    assert ops.moves == ()
    assert [dst for dst, _, _ in ops.embeds] == [_id(n) for n in range(6)]
    assert ops.delta == 6
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


def test_reconcile_point_without_embed_hash_outside_the_old_cut_is_deleted_not_a_source() -> None:
    old = _page()
    target = _page()
    held = _Collection.full_run(old, legacy=True)
    # A point numbered past the old article's last passage cannot be one of its passages, so
    # nothing says what its vector is; it is not in the target either.
    stray = replace(held.held()[0], point_id=_id(9), chunk=9)
    ops = reconcile(_PAGE, target, old, [*held.held(), stray])
    assert ops.deletes == (_id(9),)
    assert ops.moves == ()


def test_reconcile_points_made_from_one_text_give_the_lowest_id_as_source_in_any_order() -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True).held()
    # A second point made from History's text, at a higher id than the real one (chunk 1).
    twin = HeldPoint(
        point_id=_id(8),
        chunk=8,
        text_hash=target.text_hash,
        embed_hash=embed.embed_hash(old, _chunk(old, 1)),
        revision_id=72,
        section="History",
        disambiguation=False,
    )
    forward = reconcile(_PAGE, target, old, [*held, twin])
    backward = reconcile(_PAGE, target, old, [twin, *reversed(held)])
    assert forward == backward
    assert (_id(1), _id(2)) in {(src, dst) for src, dst, _ in forward.moves}
    assert forward.deletes == (_id(8),)


# -- a page that was applied part way, or reverted ----------------------------------------------


@pytest.mark.parametrize("upserts", range(6))
def test_reconcile_partially_applied_page_is_idempotent(upserts: int) -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True)
    first = reconcile(_PAGE, target, old, held.held())
    assert len(first.moves) + len(first.embeds) == 5
    # The run died after `upserts` upserts: some destinations are overwritten, no payload
    # update or delete has happened.
    held.apply(first, upserts=upserts)
    again = reconcile(_PAGE, target, old, held.held())
    held.apply(again)
    # Every point has the right payload and a vector made from the right text: no wrong source.
    assert held.points == _Collection.full_run(target).points
    assert again.delta == first.delta == 1
    assert reconcile(_PAGE, target, old, held.held()) == PageOps((), (), (), (), 1)


def test_reconcile_overwritten_source_is_reembedded_not_copied() -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True)
    held.apply(reconcile(_PAGE, target, old, held.held()), upserts=2)
    # Chunks 1 and 2 now hold Etymology and History, so the vector Geography had at chunk 2 is
    # gone. Geography (now chunk 3) must be embedded again, and not copied from chunk 2.
    ops = reconcile(_PAGE, target, old, held.held())
    geography = passage_embedding_text(target, _chunk(target, 3))
    assert [(dst, text) for dst, text, _ in ops.embeds] == [(_id(3), geography)]
    assert _id(2) not in {src for src, _, _ in ops.moves}
    assert [(src, dst) for src, dst, _ in ops.moves] == [(_id(3), _id(4)), (_id(4), _id(5))]


def test_reconcile_reverted_page_is_repaired_from_what_the_collection_holds() -> None:
    original = _page()
    changed = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    # An earlier target applied `changed`; the next target is the original text again, which is
    # also the old article, so a diff of the stores sees no change but the collection holds one.
    held = _Collection.full_run(original, legacy=True)
    held.apply(reconcile(_PAGE, changed, original, held.held()))
    ops = reconcile(_PAGE, original, original, held.held())
    assert ops.embeds == ()
    assert ops.deletes == (_id(5),)
    assert [(src, dst) for src, dst, _ in ops.moves] == [
        (_id(2), _id(1)),
        (_id(3), _id(2)),
        (_id(4), _id(3)),
        (_id(5), _id(4)),
    ]
    assert ops.delta == 0
    held.apply(ops)
    assert held.points == _Collection.full_run(original).points


# -- the point count ----------------------------------------------------------------------------


def test_reconcile_delta_is_computed_from_text_not_held_points() -> None:
    old = _page()
    grown = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    fresh = _Collection.full_run(old, legacy=True)
    applied = _Collection.full_run(old, legacy=True)
    applied.apply(reconcile(_PAGE, grown, old, applied.held()))
    stray = replace(fresh.held()[0], point_id=_id(8), chunk=8)
    for held in ([], fresh.held(), applied.held(), [*fresh.held(), stray]):
        assert reconcile(_PAGE, grown, old, held).delta == 1
        assert reconcile(_PAGE, None, old, held).delta == -5
        assert reconcile(_PAGE, grown, None, held).delta == 6
        assert reconcile(_PAGE, None, None, held).delta == 0


def test_reconcile_page_that_is_not_the_one_asked_for_raises() -> None:
    with pytest.raises(ValueError, match="page 7 given for page 8"):
        reconcile(8, _page(), None, [])
