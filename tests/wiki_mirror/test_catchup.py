"""Qualifies the semantic catch-up: the per-page reconcile (unit), then the engine (contract).

The tests of `catchup.reconcile` come first and are pure, so they need no Qdrant and no embedder.
A page is built with `make_article` as markdown sections (each one chunk, so a section inserted in
the middle renumbers every chunk after it, as it does on the real corpus), and the points a full
run would hold for it are described by `_Collection`, a model of one page's slice of the
collection in which a "vector" is the text it was embedded from. Applying a `PageOps` to that
model, wholly or part way, and then comparing it with what a full run over the new article writes
(`_Collection.full_run`) is the oracle: it shows a wrong vector on a point, which no assertion on
the operations alone would.

Failure paths named there: a removed page, a page that shrank, ids that are not contiguous, a
point of unknown text (a foreign `text_hash`, or no old article to name it), a source overwritten
by an earlier part-applied run, a page that was reverted after the target moved on, and a
reconcile repeated after every possible partial application.

The engine tests (`choose_mode`, `run_catch_up`) follow, from "the engine". They run against
Qdrant's in-memory local mode, two real article stores under a test `data_dir` and a fake embedder
whose vectors are a function of the text, and their oracle is a full run (`embed.run_embed`) over
the new store into a fresh collection: whatever the catch-up does, the collection it leaves must
have the same ids, payloads and vectors. Faults are injected through `_Chaos`, a client wrapper
that crashes after a chosen write, loses a write silently, or fails in transport; and through a
patched state writer for the crash just before (or just after) a checkpoint. The collection is
seeded both as a full run now writes it and as the live one is (no point has `embed_hash`), and
the tests that matter for resuming run on both. Failure paths named there: a crash after every
step of a window's commit, a failed commit with later windows already built, a write lost after
verify passed (a power cut) and the settling wait that guards it, a crash in the re-plan (before
and after its state is written), in the whole-list re-apply and in the finish, a lost upsert of an
existing point (found by verify) and of a brand-new one (found only by the count), residue that
survives its repair, a target that changes while the catch-up is pending, one that reverts a page
the old target touched, a damaged change list or one for another catch-up, a section removed from
the middle of a page, the safety valve, the embed trip (and its refusal on a rerun), a collection
whose count is not what its state says, a store of the applied snapshot that is gone, a transport
failure, and a log that must carry no title or text.

The last group (`wait_for_green`, unit) runs the wait that follows a catch-up over a fake Qdrant
and an injected clock and sleep that share one counter, so six hours pass in no time: it returns
at once on `green`, polls a yellow collection every minute, logs a progress line every ten
minutes, gives up at six hours with a warning naming the status, tolerates a transient Qdrant
error and treats one that never answers, or an alias that is not set, like a collection that
never turns green.

See docs/DESIGN.md section 12.6.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import os
import re
import stat
import threading
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException

from tests.fixtures.qdrant_fakes import SEMANTIC, FakeQdrant, semantic_info
from tests.fixtures.wiki_mirror_fakes import (
    FakeSource,
    make_article,
    make_config,
    make_snapshot,
    memory_client,
    write_store,
)
from wiki_mirror import catchup, embed
from wiki_mirror.build import BuildError
from wiki_mirror.catchup import (
    CatchUpReport,
    HeldPoint,
    PageOps,
    choose_mode,
    reconcile,
    run_catch_up,
    wait_for_green,
)
from wiki_mirror.config import MirrorConfig
from wiki_mirror.embed import (
    EmbedError,
    EmbedRefused,
    embed_hash,
    embeddable_passages,
    passage_embedding_text,
    run_embed,
    semantic_payload,
)
from wiki_mirror.records import PASSAGE_STRIDE, Article, passage_point_id
from wiki_mirror.serving import open_store_for_snapshot
from wiki_mirror.store import ArticleStore, store_path
from wiki_mirror.text.sanitize import Chunk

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


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
def test_reconcile_already_applied_page_yields_no_ops() -> None:
    target = _page(revision_id=72)
    held = _Collection.full_run(target)
    ops = reconcile(_PAGE, target, _page(), held.held())
    assert ops == PageOps((), (), (), (), 0)


@pytest.mark.unit
def test_reconcile_a_page_applied_by_an_earlier_run_yields_no_ops_when_reconciled_again() -> None:
    old = _page()
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(old, legacy=True)
    held.apply(reconcile(_PAGE, target, old, held.held()))
    assert reconcile(_PAGE, target, old, held.held()) == PageOps((), (), (), (), 1)


# -- the page's text changes ---------------------------------------------------------------------


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
def test_reconcile_removed_page_deletes_every_held_point() -> None:
    old = _page()
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, None, old, held.held())
    assert ops == PageOps((), (), (), tuple(_id(n) for n in range(5)), -5)
    held.apply(ops)
    assert held.points == {}


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
def test_reconcile_point_without_embed_hash_and_no_old_article_is_not_a_source() -> None:
    target = _page(_with(_SECTIONS, after="", heading="Etymology", body=_para("Etymology")))
    held = _Collection.full_run(_page(), legacy=True)
    ops = reconcile(_PAGE, target, None, held.held())
    assert ops.moves == ()
    assert [dst for dst, _, _ in ops.embeds] == [_id(n) for n in range(6)]
    assert ops.delta == 6
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


@pytest.mark.unit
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


@pytest.mark.unit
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
@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
def test_reconcile_page_that_is_not_the_one_asked_for_raises() -> None:
    with pytest.raises(ValueError, match="page 7 given for page 8"):
        reconcile(8, _page(), None, [])


# -- the change list ----------------------------------------------------------------------------


@pytest.mark.unit
def test_publish_list_fsyncs_the_file_before_the_rename_and_the_directory_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "catchup_20261001_20261001_20261201.list"
    scratch = path.with_name(path.name + ".tmp")
    body = path.with_name(path.name + ".body")
    body.write_text("2 changed 5 6 0\n3 removed - - -\n", encoding="utf-8")
    seen: list[tuple[bool, bool, bool]] = []
    real_fsync = os.fsync

    def spy(descriptor: int) -> None:
        # Real files, the real fsync: only what exists on disk at each call is recorded.
        is_directory = stat.S_ISDIR(os.fstat(descriptor).st_mode)
        seen.append((is_directory, path.exists(), scratch.exists()))
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", spy)
    header = catchup._ListHeader("20261001", "20261201", {"changed": 1, "removed": 1}, (7,))
    catchup._publish_list(path, header, body, scratch)
    # The file before the rename (the list does not exist yet, the scratch file does); the
    # directory after it, so the rename is on disk before a state names the list.
    assert seen == [(False, False, True), (True, True, False)]
    assert catchup._read_header(path, "20261001", "20261201") == header
    assert [(entry.page_id, entry.kind) for entry in catchup._iter_list(path)] == [
        (2, "changed"),
        (3, "removed"),
    ]


# -- the engine: a collection, two stores, a fake embedder ---------------------------------------

#: Vector length of the engine tests' fake model.
_DIMS = 4

_OLD_TAG = "20261001"
_NEW_TAG = "20261201"
_COLLECTION = f"wikipedia_semantic_{_OLD_TAG}"

#: Client methods that change a collection's settings or the aliases, or create or drop one.
#: The catch-up must never call them: the collection keeps its name, settings and alias.
_FORBIDDEN = frozenset(
    {
        "update_collection",
        "update_collection_aliases",
        "create_collection",
        "delete_collection",
        "recreate_collection",
        "create_payload_index",
        "delete_payload_index",
    }
)


def _vector_for(text: str) -> list[float]:
    """A vector derived from the text alone: small whole numbers, equal for equal texts."""
    digest = hashlib.sha256(text.encode()).digest()
    return [float(1 + digest[i] % 60) for i in range(_DIMS)]


class _Embedder:
    """A fake embedding server that records every request and answers `_vector_for` per text.

    Each request yields to the event loop a text-dependent number of times before answering, so
    replies arrive out of order without any real waiting.
    """

    def __init__(self) -> None:
        """Start with nothing asked."""
        #: Every request's texts, in the order the requests began.
        self.requests: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Answer one vector per text."""
        self.requests.append(list(texts))
        for _ in range(hashlib.sha256(texts[0].encode()).digest()[0] % 5):
            await asyncio.sleep(0)
        return [_vector_for(text) for text in texts]

    @property
    def texts(self) -> list[str]:
        """Every text asked for, in request order."""
        return [text for request in self.requests for text in request]


class _FailsAt(_Embedder):
    """Fails its `call`-th request, as a server that went away would."""

    def __init__(self, call: int) -> None:
        """Fail the request numbered `call` (from 1)."""
        super().__init__()
        self._call = call

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Answer, except on the doomed request."""
        if len(self.requests) + 1 == self._call:
            self.requests.append(list(texts))
            msg = "the embedding server went away"
            raise EmbedError(msg)
        return await super().embed(texts)


class _EarliestLast(_Embedder):
    """Answers the first requests last: each waits for fewer turns of the loop than the one before.

    So the vectors of a later window are ready before an earlier window's, and only the order the
    engine writes in keeps the windows in order.
    """

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Answer after a wait that shrinks with every request made."""
        turns = max(0, 60 - 5 * len(self.requests))
        self.requests.append(list(texts))
        for _ in range(turns):
            await asyncio.sleep(0)
        return [_vector_for(text) for text in texts]


class _KilledError(RuntimeError):
    """The simulated crash of the process."""


class _Chaos:
    """A Qdrant client that crashes, loses a write or fails in transport on cue.

    Everything it does not override passes through to the real (in-memory) client, except the
    methods in `_FORBIDDEN`, which fail the test. Every call is serialised by one lock: the
    in-memory client is not thread-safe, and the engine reads in one thread while it writes in
    another (as it may against a real server, which is).
    """

    def __init__(self, client: QdrantClient) -> None:
        """Wrap `client`; by default it behaves exactly like it."""
        self._client = client
        self._lock = threading.RLock()
        #: How many times each overridden method was called.
        self.calls: Counter[str] = Counter()
        #: Every write call that reached the client, in order: the method and the page ids whose
        #: points it names.
        self.writes: list[tuple[str, frozenset[int]]] = []
        #: `(method, n)`: raise `_KilledError` right after the n-th call of the method returned.
        self.kill_after: tuple[str, int] | None = None
        #: `(method, n)`: raise `_KilledError` instead of making the n-th call (a write refused).
        self.fail_at: tuple[str, int] | None = None
        #: Point ids whose upserts are silently dropped, and how many to drop (None: every one).
        self.lose: set[int] = set()
        self.lose_limit: int | None = 1
        self.lost = 0
        #: Point ids whose payload updates are silently dropped, and how many (None: every one).
        self.silence: set[int] = set()
        self.silence_limit: int | None = 1
        self.silenced = 0
        #: Method name to the number of calls that still fail in transport.
        self.flaky: Counter[str] = Counter()

    def __getattr__(self, name: str) -> Any:
        """Pass anything else through (serialised), unless the catch-up must never call it."""
        if name in _FORBIDDEN:
            msg = f"the catch-up called {name}"
            raise AssertionError(msg)
        attribute = getattr(self._client, name)
        if not callable(attribute):
            return attribute

        def serialised(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return attribute(*args, **kwargs)

        return serialised

    def _enter(self, method: str) -> None:
        """Count a call, and refuse it or fail it in transport if the test asked for that."""
        self.calls[method] += 1
        if self.fail_at == (method, self.calls[method]):
            raise _KilledError(method)
        if self.flaky[method] > 0:
            self.flaky[method] -= 1
            raise ResponseHandlingException(OSError("Qdrant went away"))

    def _leave(self, method: str) -> None:
        """Crash after the call that was marked."""
        if self.kill_after == (method, self.calls[method]):
            raise _KilledError(method)

    def _record(self, method: str, point_ids: list[int]) -> None:
        """Note a write call and the pages its points belong to."""
        pages = frozenset(point_id // PASSAGE_STRIDE for point_id in point_ids)
        self.writes.append((method, pages))

    def _loses(self, point_id: int) -> bool:
        """Whether this point's upsert is to be dropped now."""
        if point_id in self.lose and (self.lose_limit is None or self.lost < self.lose_limit):
            self.lost += 1
            return True
        return False

    def upsert(self, collection_name: str, points: list[Any], **kwargs: Any) -> Any:
        """Upsert, minus the points to lose, as a write-ahead log that lost its tail would."""
        with self._lock:
            self._enter("upsert")
            self._record("upsert", [int(point.id) for point in points])
            kept = [point for point in points if not self._loses(int(point.id))]
            result = (
                self._client.upsert(collection_name=collection_name, points=kept, **kwargs)
                if kept
                else None
            )
            self._leave("upsert")
            return result

    def batch_update_points(self, **kwargs: Any) -> Any:
        """Apply payload updates, minus the ones to silence."""
        with self._lock:
            self._enter("batch_update_points")
            operations = []
            for operation in kwargs.pop("update_operations"):
                [point_id] = operation.set_payload.points
                self._record("batch_update_points", [int(point_id)])
                if point_id in self.silence and (
                    self.silence_limit is None or self.silenced < self.silence_limit
                ):
                    self.silenced += 1
                else:
                    operations.append(operation)
            result = (
                self._client.batch_update_points(update_operations=operations, **kwargs)
                if operations
                else None
            )
            self._leave("batch_update_points")
            return result

    def delete(self, **kwargs: Any) -> Any:
        """Delete points."""
        with self._lock:
            self._enter("delete")
            self._record("delete", [int(point) for point in kwargs["points_selector"].points])
            result = self._client.delete(**kwargs)
            self._leave("delete")
            return result

    def count(self, **kwargs: Any) -> Any:
        """Count points (the plan's base count is the first call, verify's the second)."""
        with self._lock:
            self._enter("count")
            result = self._client.count(**kwargs)
            self._leave("count")
            return result


def _kill_before_state_write(patched: pytest.MonkeyPatch, nth: int) -> None:
    """Crash instead of making the `nth` write of the state file (the first is the plan's)."""
    real = catchup._write_state
    writes: list[int] = []

    def write(path: Path, state: Any) -> None:
        writes.append(1)
        if len(writes) == nth:
            raise _KilledError("before the checkpoint")
        real(path, state)

    patched.setattr(catchup, "_write_state", write)


def _kill_after_state_write(patched: pytest.MonkeyPatch, nth: int) -> None:
    """Crash right after the `nth` write of the state file is on disk (the first is the plan's)."""
    real = catchup._write_state
    writes: list[int] = []

    def write(path: Path, state: Any) -> None:
        real(path, state)
        writes.append(1)
        if len(writes) == nth:
            raise _KilledError("after the checkpoint")

    patched.setattr(catchup, "_write_state", write)


def _sections(title: str, *topics: str) -> dict[str, str]:
    """One section per topic, the first the lead: each its own text, so each its own chunk."""
    return {"" if n == 0 else topic: _para(f"{title} {topic}") for n, topic in enumerate(topics)}


def _old_articles() -> list[Article]:
    """The October snapshot: eight pages of interest and fourteen fillers (54 passages)."""
    pages = [
        make_article(1, "Alpha", _sections("Alpha", "lead", "History", "Geography", "Economy")),
        make_article(2, "Beta", _sections("Beta", "lead", "History", "Geography", "Economy")),
        make_article(3, "Gamma", _sections("Gamma", "lead", "History", "Geography", "Economy")),
        make_article(4, "Delta", _sections("Delta", "lead", "History", "Geography")),
        make_article(5, "Epsilon", _sections("Epsilon", "lead", "History", "Geography")),
        make_article(6, "Zeta", _sections("Zeta", "lead", "History")),
        make_article(7, "Eta", _sections("Eta", "lead", "History")),
        make_article(8, "Theta", _sections("Theta", "lead", "History", "Geography", "Economy")),
    ]
    pages.extend(
        make_article(page, f"Filler{page}", _sections(f"Filler{page}", "lead", "History"))
        for page in range(11, 25)
    )
    return pages


def _new_articles(*, revision_only: bool = False) -> list[Article]:
    """The December snapshot: every kind of change, 23 articles, 57 passages.

    Page 2 has one section edited; 3 gains a section after its lead; 4 is renamed; 5 becomes a
    disambiguation page; 6 is removed; 8 loses its last section; 9 and 10 are added. Page 7 is
    the same unless `revision_only`, which gives it a new revision with the same text.
    """
    pages = {article.page_id: article for article in _old_articles()}
    four = ("lead", "History", "Geography", "Economy")
    pages[2] = make_article(
        2,
        "Beta",
        {**_sections("Beta", *four), "Geography": _para("Beta Geography, revised")},
        revision_id=22,
    )
    pages[3] = make_article(
        3,
        "Gamma",
        _sections("Gamma", "lead", "Climate", "History", "Geography", "Economy"),
        revision_id=32,
    )
    pages[4] = make_article(
        4, "Deltaville", _sections("Delta", "lead", "History", "Geography"), revision_id=42
    )
    pages[5] = make_article(
        5,
        "Epsilon",
        _sections("Epsilon", "lead", "History", "Geography"),
        is_disambiguation=True,
        revision_id=52,
    )
    del pages[6]
    pages[8] = make_article(
        8, "Theta", _sections("Theta", "lead", "History", "Geography"), revision_id=82
    )
    pages[9] = make_article(9, "Iota", _sections("Iota", "lead", "History", "Geography"))
    pages[10] = make_article(10, "Kappa", _sections("Kappa", "lead", "History"))
    if revision_only:
        pages[7] = replace(pages[7], revision_id=72)
    return sorted(pages.values(), key=lambda article: article.page_id)


#: What the plan lists for `_new_articles()`.
_LISTED = {
    "added": 2,
    "removed": 1,
    "changed": 3,
    "renamed": 1,
    "disambiguation": 1,
    "recheck": 0,
}


#: The pages `_new_articles()` lists, and every page of either store (the ones it does not list
#: are unchanged, and the audit looks at them).
_LISTED_PAGES = frozenset({2, 3, 4, 5, 6, 8, 9, 10})
_ALL_PAGES = frozenset(range(1, 25))


def _unhashed(legacy: bool, listed: Collection[int] = _LISTED_PAGES) -> set[int]:
    """The pages that still have no `embed_hash` after a catch-up of a legacy collection.

    Only the pages the catch-up listed are rewritten, and so gain it; the others stay as the full
    run before the field existed left them.
    """
    return set(_ALL_PAGES - set(listed)) if legacy else set()


#: Seed the collection as the live one is (no point has `embed_hash`) or as a full run now does.
_SEEDS = pytest.mark.parametrize("legacy", [False, True], ids=["hashed", "legacy"])


class _Sleeps:
    """Stands in for `asyncio.sleep`: records the waits, takes no time, and may act at each."""

    def __init__(self, during: Callable[[], None] | None = None) -> None:
        """Record the waits; call `during` at each one, if given (a power cut, say)."""
        self.seconds: list[float] = []
        self._during = during

    async def __call__(self, seconds: float) -> None:
        """Record the wait, and do what the test wants to happen while it lasts."""
        self.seconds.append(seconds)
        if self._during is not None:
            self._during()


@dataclass
class _World:
    """A box in miniature: a collection a full run left at October, and the two stores."""

    root: Path
    config: MirrorConfig
    client: QdrantClient
    old: list[Article]
    new: list[Article]
    #: Every wait the catch-ups run on this box made, none of which took any time.
    sleeps: _Sleeps = field(default_factory=_Sleeps)


def _config(root: Path, **overrides: object) -> MirrorConfig:
    """Settings for the fake model: small requests, three in flight, `root` as the data root."""
    fields: dict[str, object] = {
        "embedding_dimensions": _DIMS,
        "embedding_batch": 2,
        "embedding_concurrency": 3,
    }
    fields.update(overrides)
    return make_config(root, **fields)


def _world(
    root: Path,
    *,
    old: list[Article] | None = None,
    new: list[Article] | None = None,
    legacy: bool = False,
    **overrides: object,
) -> _World:
    """Write both stores and seed the collection by the real full run over the old one.

    With `legacy`, `embed_hash` is then stripped from every point, which is the live collection:
    it was written before the field existed, and a catch-up has to know what its vectors were
    made from by the invariant in `catchup`'s docstring.
    """
    config = _config(root / "live", **overrides)
    old = _old_articles() if old is None else old
    new = _new_articles() if new is None else new
    write_store(config, old, make_snapshot("2026-10-01"))
    write_store(config, new, make_snapshot("2026-12-01"))
    client = memory_client()
    asyncio.run(
        run_embed(config, FakeSource(old, make_snapshot("2026-10-01")), client, _Embedder())
    )
    if legacy:
        ids = [point_id for point_id, _, _ in _dump(client, _COLLECTION)]
        client.delete_payload(_COLLECTION, keys=["embed_hash"], points=ids)
    return _World(root, config, client, old, new)


def _run(
    world: _World,
    embedder: _Embedder | None = None,
    *,
    tag: str = _NEW_TAG,
    client: Any = None,
    dry_run: bool = False,
    sleeps: _Sleeps | None = None,
    **options: Any,
) -> CatchUpReport:
    """Run the catch-up to the store of snapshot `tag`, as the `embed` command would.

    The client is wrapped in a `_Chaos` that does nothing unless told to, for its lock. The
    settling wait is recorded in `sleeps` (the world's, by default) and takes no time.
    """
    store = open_store_for_snapshot(world.config, tag)
    try:
        return asyncio.run(
            run_catch_up(
                world.config,
                client or _Chaos(world.client),
                store,
                None if dry_run else (embedder or _Embedder()),
                dry_run=dry_run,
                sleep=sleeps or world.sleeps,
                **options,
            )
        )
    finally:
        store.close()


def _choose(world: _World, *, tag: str = _NEW_TAG, full: bool = False, config: Any = None) -> str:
    """What `choose_mode` says for the store of snapshot `tag`."""
    store = open_store_for_snapshot(world.config, tag)
    try:
        return choose_mode(config or world.config, world.client, store, full=full)
    finally:
        store.close()


def _state(world: _World) -> dict[str, Any]:
    """The semantic collection's state file, parsed."""
    path = world.config.data_dir / "state" / f"index_semantic_{_OLD_TAG}.json"
    return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _state_bytes(world: _World) -> bytes:
    """The state file exactly as it is on disk."""
    return (world.config.data_dir / "state" / f"index_semantic_{_OLD_TAG}.json").read_bytes()


def _lists(world: _World) -> list[Path]:
    """Every file of the catch-up in the state directory (lists, scratch files)."""
    return sorted((world.config.data_dir / "state").glob("catchup_*"))


def _dump(
    client: Any, name: str, unhashed: Collection[int] = ()
) -> list[tuple[int, dict[str, Any], list[float]]]:
    """Every point of a collection by id: payload and vector. `unhashed` pages lose `embed_hash`."""
    points, _ = client.scroll(name, limit=10_000, with_payload=True, with_vectors=True)
    dump = []
    for point in sorted(points, key=lambda point: int(point.id)):
        payload = dict(point.payload)
        if int(point.id) // PASSAGE_STRIDE in unhashed:
            payload.pop("embed_hash", None)
        dump.append((int(point.id), payload, point.vector))
    return dump


def _page_points(world: _World, page_id: int) -> list[tuple[int, dict[str, Any], list[float]]]:
    """The points of one page, as `_dump` gives them."""
    return [
        point
        for point in _dump(world.client, _COLLECTION)
        if point[0] // PASSAGE_STRIDE == page_id
    ]


def _assert_same_points(
    got: list[tuple[int, dict[str, Any], list[float]]],
    want: list[tuple[int, dict[str, Any], list[float]]],
) -> None:
    """Same ids and payloads, and the same vectors to within a renormalization."""
    assert [(point_id, payload) for point_id, payload, _ in got] == [
        (point_id, payload) for point_id, payload, _ in want
    ]
    # Approximately: the in-memory client renormalizes a vector that is written again (a move
    # copies a stored, normalized vector), which moves a component by about 1e-8. The on-box
    # check that float16 round-trips exactly is separate (docs/ROADMAP.md).
    for (_, _, have), (_, _, expected) in zip(got, want, strict=True):
        assert have == pytest.approx(expected, abs=1e-6)


def _assert_full_run(
    world: _World,
    tmp_path: Path,
    *,
    new: list[Article] | None = None,
    date: str = "2026-12-01",
    unhashed: Collection[int] = (),
) -> None:
    """The collection equals what a full run over the new store writes into a fresh one.

    Ids, payloads (`embed_hash` included) and vectors, and the point count the state records.
    `unhashed` pages are compared without `embed_hash` (the legacy points of an unlisted page
    stay as they were).
    """
    reference = memory_client()
    snapshot = make_snapshot(date)
    asyncio.run(
        run_embed(
            _config(tmp_path / "reference"),
            FakeSource(world.new if new is None else new, snapshot),
            reference,
            _Embedder(),
        )
    )
    want = _dump(reference, embed.collection_name(snapshot.tag), unhashed)
    _assert_same_points(_dump(world.client, _COLLECTION, unhashed), want)
    state = _state(world)
    assert state["passages"] == len(want)
    assert state["applied_snapshot"] == snapshot.tag


def _texts_to_embed(old: list[Article], new: list[Article]) -> list[str]:
    """The passage texts of `new` that no passage of the same page in `old` was embedded from.

    An oracle independent of `reconcile`: reuse is by exact embedded text, within the page.
    """
    before = {article.page_id: article for article in old}
    wanted = []
    for article in new:
        previous = before.get(article.page_id)
        known = (
            {embed_hash(previous, chunk) for chunk, _ in embeddable_passages(previous)[0]}
            if previous is not None
            else set()
        )
        wanted.extend(
            text
            for chunk, text in embeddable_passages(article)[0]
            if embed_hash(article, chunk) not in known
        )
    return wanted


# -- the engine: the result ----------------------------------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize(
    ("window_pages", "windows_queued"), [(256, 4), (1, 1), (2, 3)], ids=["one", "single", "pairs"]
)
def test_catch_up_result_equals_a_full_run_over_the_new_store(
    tmp_path: Path, window_pages: int, windows_queued: int
) -> None:
    world = _world(tmp_path)
    report = _run(world, window_pages=window_pages, windows_queued=windows_queued)
    assert report.mode == "catch_up"
    assert (report.applied, report.target, report.dry_run) == (_OLD_TAG, _NEW_TAG, False)
    assert report.listed == _LISTED
    assert (report.embedded, report.moved, report.kept, report.deleted) == (10, 3, 10, 3)
    assert report.passages == 57
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_embeds_only_texts_absent_from_the_old_page(tmp_path: Path) -> None:
    world = _world(tmp_path)
    embedder = _Embedder()
    _run(world, embedder, window_pages=2)
    wanted = _texts_to_embed(world.old, world.new)
    assert len(wanted) == 10  # page 2's edit and 3's new section; every passage of 4, 9 and 10
    assert sorted(embedder.texts) == sorted(wanted)
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_legacy_points_without_embed_hash_are_reused_and_gain_it(tmp_path: Path) -> None:
    world = _world(tmp_path)
    # As written before the field existed: no point carries embed_hash.
    ids = [point_id for point_id, _, _ in _dump(world.client, _COLLECTION)]
    world.client.delete_payload(_COLLECTION, keys=["embed_hash"], points=ids)
    embedder = _Embedder()
    _run(world, embedder, window_pages=2)
    # Just as many embeddings as with hashes: the old text is known by the invariant, not by a
    # field, so shifted and untouched passages are reused.
    assert sorted(embedder.texts) == sorted(_texts_to_embed(world.old, world.new))
    listed = {2, 3, 4, 5, 6, 8, 9, 10}
    final = _dump(world.client, _COLLECTION)
    assert all(
        ("embed_hash" in payload) == (point_id // PASSAGE_STRIDE in listed)
        for point_id, payload, _ in final
    )
    # The unlisted pages are as the full run left them, legacy; the rest equals a full run.
    _assert_full_run(world, tmp_path, unhashed=set(range(1, 25)) - listed)


@pytest.mark.contract
def test_catch_up_revision_only_page_is_not_listed_and_keeps_its_points(tmp_path: Path) -> None:
    world = _world(tmp_path, new=_new_articles(revision_only=True))
    before = _dump(world.client, _COLLECTION, [])
    report = _run(world, window_pages=2)
    assert report.listed == _LISTED
    after = _dump(world.client, _COLLECTION)
    page_7 = [point for point in after if point[0] // PASSAGE_STRIDE == 7]
    assert page_7 == [point for point in before if point[0] // PASSAGE_STRIDE == 7]
    assert {payload["revision_id"] for _, payload, _ in page_7} == {71}


def _shifted_articles() -> list[Article]:
    """October with a section gone from the middle of page 1 and a doubled text on page 2.

    Page 1 loses its History: its Geography and Economy chunks shift down by one, so each takes
    its vector from a point (the next id up) that the same window overwrites or, for the last
    id, deletes. Page 2 gains a second section, titled differently, with the very same text as
    its History: two passages of one page embed identically.
    """
    pages = {article.page_id: article for article in _old_articles()}
    pages[1] = make_article(
        1, "Alpha", _sections("Alpha", "lead", "Geography", "Economy"), revision_id=12
    )
    sections = _sections("Beta", "lead", "History", "Geography", "Economy")
    doubled = {**sections, "History ": sections["History"]}
    pages[2] = make_article(2, "Beta", doubled, revision_id=22)
    return sorted(pages.values(), key=lambda article: article.page_id)


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize(
    "kill",
    [None, ("upsert", 1), ("batch_update_points", 1)],
    ids=["clean", "after-upsert", "after-set-payload"],
)
def test_catch_up_section_removed_from_the_middle_and_doubled_texts_equal_a_full_run(
    tmp_path: Path, legacy: bool, kill: tuple[str, int] | None
) -> None:
    new = _shifted_articles()
    world = _world(tmp_path, new=new, legacy=legacy)
    if kill is not None:
        chaos = _Chaos(world.client)
        chaos.kill_after = kill
        with pytest.raises(_KilledError):
            _run(world, client=chaos, window_pages=1)
    report = _run(world, window_pages=1)
    assert report.listed == {**dict.fromkeys(_LISTED, 0), "changed": 2}
    _assert_full_run(world, tmp_path, new=new, unhashed=_unhashed(legacy, {1, 2}))


@pytest.mark.contract
def test_catch_up_windows_close_at_the_vector_cap_and_hand_back_the_pages_they_did_not_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, embedding_batch=1)
    sizes: list[int] = []
    real = catchup._start_requests

    def spy(texts: Any, *args: Any) -> Any:
        sizes.append(len(texts))
        return real(texts, *args)

    monkeypatch.setattr(catchup, "_start_requests", spy)
    _run(world, window_pages=100, window_vectors=4)
    # The cap is 4 vectors, embeds and moves together. Page 3 alone brings
    # the first window to 5 (one embed, three moves; 2 texts), 4 and 9 the second to 6, and the
    # block's other pages were read for the first window and given back for the next.
    assert sizes == [2, 6, 2]
    _assert_full_run(world, tmp_path)


def _spy_windows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Record `(pages, vectors)` of every window built: texts to embed plus moves."""
    windows: list[tuple[int, int]] = []
    real = catchup._build_window

    def spy(ctx: Any, entries: Any) -> Any:
        window = real(ctx, entries)
        if window is not None:
            windows.append((window.pages, len(window.texts) + len(window.moves)))
        return window

    monkeypatch.setattr(catchup, "_build_window", spy)
    return windows


@pytest.mark.contract
def test_catch_up_window_closes_once_it_holds_the_vector_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    windows = _spy_windows(monkeypatch)
    _run(world, window_pages=100, window_vectors=4)
    assert len(windows) > 1
    assert all(vectors >= 4 for _, vectors in windows[:-1])
    assert sum(pages for pages, _ in windows) == 8


@pytest.mark.contract
def test_catch_up_window_closes_at_the_page_cap_though_it_holds_few_vectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    windows = _spy_windows(monkeypatch)
    _run(world, window_pages=3, window_vectors=1_000)
    assert [pages for pages, _ in windows] == [3, 3, 2]
    assert all(vectors < 1_000 for _, vectors in windows)


def _progress_state() -> Any:
    """A state with no catch-up work done, for a progress line."""
    return embed._EmbedState("2026-10-01", -1, 0, 0, 0, 0, False, "chunker", "model", 4, "form")


def _progress_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The catch-up progress lines logged so far."""
    return [
        message
        for message in (record.getMessage() for record in caplog.records)
        if "listed pages (" in message
    ]


@pytest.mark.unit
def test_catch_up_progress_line_carries_the_three_stage_timings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([0.0, 10.0])
    times = catchup._StageTimes()
    progress = catchup._CatchUpProgress(
        lambda: next(ticks), 5.0, 100, 0, _progress_state(), times
    )
    # Starting zeroes the times; these are what the pipeline would have added since.
    times.build, times.embed_wait, times.write = 3.0, 7.0, 1.0
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        progress.report("collection", _progress_state(), 10, "applied")
    (line,) = _progress_lines(caplog)
    assert "busy: build 3 s, embed wait 7 s, write 1 s" in line


@pytest.mark.unit
def test_catch_up_progress_stage_timings_reset_after_a_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([0.0, 10.0, 20.0])
    times = catchup._StageTimes()
    progress = catchup._CatchUpProgress(
        lambda: next(ticks), 5.0, 100, 0, _progress_state(), times
    )
    times.build, times.embed_wait, times.write = 3.0, 7.0, 1.0
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        progress.report("collection", _progress_state(), 10, "applied")
        progress.report("collection", _progress_state(), 20, "applied")
    first, second = _progress_lines(caplog)
    assert "build 3 s, embed wait 7 s, write 1 s" in first
    assert "busy: build 0 s, embed wait 0 s, write 0 s" in second


@pytest.mark.unit
def test_catch_up_progress_stage_timings_stay_when_no_line_is_due(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([0.0, 1.0])
    times = catchup._StageTimes()
    progress = catchup._CatchUpProgress(
        lambda: next(ticks), 5.0, 100, 0, _progress_state(), times
    )
    times.build = 3.0
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        progress.report("collection", _progress_state(), 10, "applied")
    assert not _progress_lines(caplog)
    assert times.build == 3.0


@pytest.mark.contract
def test_catch_up_apply_fills_every_stage_timing_from_the_injected_clock(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)
    ticks = itertools.count()
    # Every reading is one second later than the last, so each stage that reads the clock twice
    # around its work is busy for at least a second, whatever the real time was.
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        _run(world, progress_seconds=0.0, window_pages=2, clock=lambda: float(next(ticks)))
    applied = [line for line in _progress_lines(caplog) if "applied" in line]
    match = re.search(r"build (\d+) s, embed wait (\d+) s, write (\d+) s", applied[0])
    assert match is not None
    assert all(int(seconds) >= 1 for seconds in match.groups())


@pytest.mark.contract
def test_catch_up_pages_given_back_to_the_next_window_are_read_from_qdrant_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    real = catchup._scroll_pages
    scrolled: list[int] = []

    def spy(client: Any, name: str, page_ids: Any, fields: Any) -> Any:
        if fields is True:  # the apply's read of the whole payload; verify reads a few keys
            scrolled.extend(page_ids)
        return real(client, name, page_ids, fields)

    monkeypatch.setattr(catchup, "_scroll_pages", spy)
    # One block of eight pages, three windows (the cap of the test above): the pages the first
    # window did not use are given back with the points already read, and so are the added pages,
    # which have none.
    _run(world, window_pages=100)
    assert sorted(scrolled) == [2, 3, 4, 5, 6, 8, 9, 10]
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_windows_are_written_in_order_though_their_vectors_arrive_last_first(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    _run(world, _EarliestLast(), client=chaos, window_pages=2)
    # Windows of two pages: [2, 3], [4, 5], [6, 8], [9, 10]. Every write names the pages of one
    # window, and no write of a window comes after a write of a later one.
    window_of = {2: 0, 3: 0, 4: 1, 5: 1, 6: 2, 8: 2, 9: 3, 10: 3}
    order = [window_of[page] for _, pages in chaos.writes for page in sorted(pages)]
    assert order == sorted(order)
    assert set(order) == {0, 1, 2, 3}
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_failed_commit_leaves_the_checkpoint_at_the_last_committed_window(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    # Windows of two pages: [2, 3], [4, 5], [6, 8], [9, 10]. The second window's upsert fails while
    # the later windows are already being built (four may be in progress at once).
    chaos.fail_at = ("upsert", 2)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    pending = _state(world)
    assert (pending["catchup_phase"], pending["catchup_last_page_id"]) == ("apply", 3)
    assert pending["applied_snapshot"] == _OLD_TAG
    # Nothing after the failed commit was written: not its own set-payload, not window 3's delete
    # or window 4's upsert.
    assert chaos.calls["upsert"] == 2
    assert chaos.calls["batch_update_points"] == 1
    assert chaos.calls["delete"] == 0
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path)


# -- the engine: crashes, resumes and lost writes -----------------------------------------------


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize(
    ("step", "nth", "checkpoint"),
    [
        ("upsert", 1, -1),
        ("upsert", 2, 3),
        ("upsert", 3, 8),
        ("batch_update_points", 1, -1),
        ("batch_update_points", 2, 3),
        ("delete", 1, 5),
        ("checkpoint", 2, -1),
        ("checkpoint", 3, 3),
    ],
    ids=[
        "first-upsert",
        "after-upsert",
        "last-upsert",
        "first-set-payload",
        "after-set-payload",
        "after-delete",
        "before-first-checkpoint",
        "before-checkpoint",
    ],
)
def test_catch_up_killed_at_a_commit_step_and_resumed_equals_a_full_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
    step: str,
    nth: int,
    checkpoint: int,
) -> None:
    # Windows of two pages: [2, 3], [4, 5], [6, 8], [9, 10]. Upserts happen in windows 1, 2 and 4,
    # set-payloads in 1, 2 and 3, deletes in 3; the state is written by the plan, then once a
    # window. The checkpoint is the last page of the window before the one that was killed.
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    with monkeypatch.context() as patched:
        if step == "checkpoint":
            _kill_before_state_write(patched, nth)
        else:
            chaos.kill_after = (step, nth)
        with pytest.raises(_KilledError):
            _run(world, client=chaos, window_pages=2)
    pending = _state(world)
    assert (pending["applied_snapshot"], pending["catchup_target"]) == (_OLD_TAG, _NEW_TAG)
    assert (pending["catchup_phase"], pending["catchup_last_page_id"]) == ("apply", checkpoint)
    report = _run(world, window_pages=2)
    assert report.passages == 57
    assert _lists(world) == []
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))


@pytest.mark.contract
def test_catch_up_resumes_from_the_checkpoint_after_the_embedding_server_failed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)
    with pytest.raises(EmbedError, match="went away"):
        _run(world, _FailsAt(3), window_pages=2, windows_queued=1)
    pending = _state(world)
    assert (pending["catchup_phase"], pending["applied_snapshot"]) == ("apply", _OLD_TAG)
    assert pending["catchup_last_page_id"] >= 3
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        _run(world, window_pages=2)
    assert "resuming the apply phase" in caplog.text
    assert "planning again" not in caplog.text
    _assert_full_run(world, tmp_path)


# -- the engine: what a power cut can take back --------------------------------------------------
#
# A write acknowledged with `wait=True` can be lost in a power cut until Qdrant and the file system
# have flushed it. So verify has no checkpoint of its own, and the catch-up waits before it is
# recorded as done. The tests simulate the cut after verify passed (the process dies, and a page's
# points go back to what they were before the apply) and require the next run to find it.


def _power_cut(world: _World, points: list[tuple[int, dict[str, Any], list[float]]]) -> None:
    """Qdrant loses the unflushed writes of some pages: their points are as they were before."""
    world.client.upsert(
        _COLLECTION,
        points=[
            models.PointStruct(id=point_id, vector=vector, payload=payload)
            for point_id, payload, vector in points
        ],
        wait=True,
    )


@pytest.mark.contract
def test_catch_up_killed_in_verify_resumes_in_verify_from_the_first_page(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("count", 2)  # the plan's base count is the first; verify's is the second
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    pending = _state(world)
    # No checkpoint of verify's own: the one in the state is the apply's, and apply is over.
    assert (pending["catchup_phase"], pending["catchup_last_page_id"]) == ("verify", -1)
    assert pending["applied_snapshot"] == _OLD_TAG
    embedder = _Embedder()
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        report = _run(world, embedder, window_pages=2)
    assert "verifying 8 listed pages" in caplog.text
    assert embedder.requests == []  # nothing is applied again
    assert report.passages == 57
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
@_SEEDS
def test_catch_up_write_lost_after_verify_passed_is_found_by_the_verify_that_resumes(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    october = _page_points(world, 2)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("count", 2)  # verify has passed, the process dies at its count
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    # The power cut: page 2's points are October's again. The state file survived it, so the
    # state still says "verify", and a verify that remembered its progress would skip page 2.
    _power_cut(world, october)
    assert _state(world)["catchup_phase"] == "verify"
    embedder = _Embedder()
    _run(world, embedder, window_pages=2)
    # Page 2's edited passage had to be embedded again, nothing else; and applied moved only now.
    assert len(embedder.texts) == 1
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))


@pytest.mark.contract
def test_catch_up_rename_lost_after_verify_passed_does_not_poison_the_next_month(
    tmp_path: Path,
) -> None:
    # The live collection is legacy. Page 4 is renamed, so its points are made again under the
    # new title, with the same text hash; if a power cut took them back after verify had passed,
    # and the catch-up were recorded done, the next month would take those old-title vectors as
    # sources for the new title's text, through the invariant for points without `embed_hash`.
    world = _world(tmp_path, legacy=True)
    october = _page_points(world, 4)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("count", 2)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    _power_cut(world, october)
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy=True))
    # Next month page 4 changes one section; the catch-up December to January reuses the rest.
    january = _january_articles()
    write_store(world.config, january, make_snapshot("2027-01-01"))
    _run(world, tag="20270101", window_pages=2)
    _assert_full_run(
        world, tmp_path, new=january, date="2027-01-01", unhashed=_unhashed(legacy=True)
    )


def _january_articles() -> list[Article]:
    """The December snapshot with one more edit: page 4 (renamed in December) rewrites a section."""
    pages = {article.page_id: article for article in _new_articles()}
    sections = _sections("Delta", "lead", "History", "Geography")
    sections["Geography"] = _para("Delta Geography, rewritten in January")
    pages[4] = make_article(4, "Deltaville", sections, revision_id=43)
    return sorted(pages.values(), key=lambda article: article.page_id)


@pytest.mark.contract
def test_catch_up_waits_once_before_finishing_and_counts_again(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    world = _world(tmp_path)
    world.sleeps = _Sleeps(lambda: seen.append({**_state(world), "lists": len(_lists(world))}))
    _run(world, window_pages=2)
    # One wait, of the configured length, and while it lasted the catch-up was not yet recorded.
    assert world.sleeps.seconds == [catchup._SETTLE_SECONDS] == [60.0]
    assert [(state["applied_snapshot"], state["lists"]) for state in seen] == [(_OLD_TAG, 1)]
    assert seen[0]["catchup_phase"] == "verify"
    assert _state(world)["applied_snapshot"] == _NEW_TAG


@pytest.mark.contract
def test_catch_up_count_that_moved_during_the_wait_sends_the_run_back_through_verify(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)

    def lose_a_point_once() -> None:
        # The first wait: Qdrant restarts and one point of a new page, written a moment ago and
        # not yet flushed, is gone. Only the count shows it (a brand-new point id).
        if len(world.sleeps.seconds) == 1:
            world.client.delete(
                _COLLECTION,
                points_selector=models.PointIdsList(points=[passage_point_id(3, 4)]),
            )

    world.sleeps = _Sleeps(lose_a_point_once)
    embedder = _Embedder()
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        _run(world, embedder, window_pages=2)
    assert "after the wait where 57 were counted before it; verifying again" in caplog.text
    assert "applying the whole list again" in caplog.text
    # Verified again, the whole list applied once more, and a second wait before it was done.
    assert world.sleeps.seconds == [60.0, 60.0]
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_count_that_moves_during_two_waits_refuses_and_keeps_applied(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)

    def lose_a_point() -> None:
        world.client.delete(
            _COLLECTION, points_selector=models.PointIdsList(points=[passage_point_id(3, 4)])
        )

    world.sleeps = _Sleeps(lose_a_point)
    with pytest.raises(EmbedRefused, match=r"held 57 points when verified and 56 after waiting"):
        _run(world, window_pages=2)
    assert _state(world)["applied_snapshot"] == _OLD_TAG
    assert world.sleeps.seconds == [60.0, 60.0]


@pytest.mark.contract
@_SEEDS
def test_catch_up_killed_after_finish_wrote_the_state_is_swept_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    with monkeypatch.context() as patched:
        # The plan's write, one per window (four), the switch to verify and the finish's; verify
        # itself writes none.
        _kill_after_state_write(patched, 7)
        with pytest.raises(_KilledError):
            _run(world, window_pages=2)
    done = _state(world)
    assert (done["applied_snapshot"], done["catchup_target"]) == (_NEW_TAG, "")
    assert done["passages"] == 57
    assert [path.suffix for path in _lists(world)] == [".list"]  # the sweep never ran
    embedder = _Embedder()
    report = _run(world, embedder, window_pages=2)
    assert (report.mode, report.passages) == ("nothing", 57)
    assert embedder.requests == []
    assert _lists(world) == []
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))


@pytest.mark.contract
def test_catch_up_dry_run_of_a_pending_catch_up_reports_the_list_and_writes_nothing(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 2)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    state, files = _state_bytes(world), [path.read_bytes() for path in _lists(world)]
    report = _run(world, dry_run=True)
    assert (report.dry_run, report.listed) == (True, _LISTED)
    assert _state_bytes(world) == state
    assert [path.read_bytes() for path in _lists(world)] == files


@pytest.mark.contract
def test_catch_up_target_store_that_is_not_the_one_planned_from_refuses_on_resume(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 1)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    # The same snapshot, but page 8 is not the text the change list was planned from.
    edited = [
        make_article(8, "Theta", _sections("Theta", "lead", "Climate"), revision_id=83)
        if article.page_id == 8
        else article
        for article in world.new
    ]
    store = FakeSource(edited, make_snapshot("2026-12-01"))
    with pytest.raises(EmbedRefused, match=r"page 8 is not as the change list recorded it"):
        asyncio.run(
            run_catch_up(
                world.config,
                world.client,
                store,  # type: ignore[arg-type]
                _Embedder(),
                window_pages=2,
                sleep=world.sleeps,
            )
        )
    assert _state(world)["applied_snapshot"] == _OLD_TAG


@pytest.mark.contract
def test_catch_up_an_embedder_that_answers_too_few_vectors_stops_the_run(tmp_path: Path) -> None:
    class Short(_Embedder):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            return (await super().embed(texts))[:-1]

    world = _world(tmp_path)
    october = _dump(world.client, _COLLECTION)
    with pytest.raises(EmbedError, match=r"got \d+ vectors for \d+ passages"):
        _run(world, Short(), window_pages=2, windows_queued=1)
    state = _state(world)
    assert (state["applied_snapshot"], state["catchup_phase"]) == (_OLD_TAG, "apply")
    assert state["catchup_last_page_id"] == -1  # the first window was not written
    _assert_same_points(_dump(world.client, _COLLECTION), october)


@pytest.mark.contract
@_SEEDS
def test_catch_up_lost_upsert_found_by_verify_and_repaired(tmp_path: Path, legacy: bool) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    # Page 2's Geography passage was edited: its upsert is dropped, so the point keeps its old
    # text, which only a look at the points can tell.
    chaos.lose = {passage_point_id(2, 2)}
    embedder = _Embedder()
    _run(world, embedder, client=chaos, window_pages=2)
    assert chaos.lost == 1
    beta = world.new[1]
    revised = passage_embedding_text(
        beta, next(chunk for chunk, _ in embeddable_passages(beta)[0] if chunk.index == 2)
    )
    assert embedder.texts.count(revised) == 2  # once in the window, once in the repair
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))


@pytest.mark.contract
@_SEEDS
def test_catch_up_lost_new_id_found_by_count_and_whole_list_reapplied(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    # Page 3 gains a passage: its last id is new, so the lost upsert leaves every payload right
    # and the page a point short. Only the count shows it.
    chaos.lose = {passage_point_id(3, 4)}
    embedder = _Embedder()
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        _run(world, embedder, client=chaos, window_pages=2)
    assert chaos.lost == 1
    assert "applying the whole list again" in caplog.text
    gamma = world.new[2]
    economy = passage_embedding_text(
        gamma, next(chunk for chunk, _ in embeddable_passages(gamma)[0] if chunk.index == 4)
    )
    # The vector was copied from a point the same window then overwrote, so it is embedded again,
    # and nothing else is.
    assert sorted(embedder.texts) == sorted([*_texts_to_embed(world.old, world.new), economy])
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))


@pytest.mark.contract
@_SEEDS
def test_catch_up_killed_during_the_whole_list_reapply_starts_it_again_from_the_first_page(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    chaos.lose = {passage_point_id(3, 4)}
    # Windows 1, 2 and 4 each make one upsert; the fourth is the first of the second pass.
    chaos.kill_after = ("upsert", 4)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    assert chaos.lost == 1
    pending = _state(world)
    assert (pending["applied_snapshot"], pending["catchup_phase"]) == (_OLD_TAG, "apply")
    # The second pass forgot the first: from the first page, the count back at the base.
    assert (pending["catchup_last_page_id"], pending["catchup_expected"]) == (-1, 54)
    embedder = _Embedder()
    report = _run(world, embedder, window_pages=2)
    assert report.passages == 57
    assert embedder.requests == []  # the killed pass had written the missing point
    _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))


@pytest.mark.contract
def test_catch_up_verify_residue_twice_raises_and_keeps_applied(tmp_path: Path) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.lose = {passage_point_id(2, 2)}
    chaos.lose_limit = None  # the repair is lost as well
    with pytest.raises(EmbedRefused, match=r"1 listed pages .* still do not match.*page ids 2"):
        _run(world, client=chaos, window_pages=2)
    state = _state(world)
    assert state["applied_snapshot"] == _OLD_TAG
    assert (state["catchup_target"], state["catchup_phase"]) == (_NEW_TAG, "verify")
    assert [path.suffix for path in _lists(world)] == [".list"]


@pytest.mark.contract
def test_catch_up_lost_upsert_on_a_renamed_page_is_found_by_its_revision_and_repaired(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    # Page 4 is renamed: its text hash does not change, so only the new revision gives away a
    # point that kept its old title's vector.
    chaos.lose = {passage_point_id(4, 1)}
    embedder = _Embedder()
    _run(world, embedder, client=chaos, window_pages=2)
    assert chaos.lost == 1
    assert len(embedder.texts) == len(_texts_to_embed(world.old, world.new)) + 1
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_lost_payload_update_on_a_flag_only_page_is_found_and_repaired(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    # Page 5 becomes a disambiguation page: nothing but the flag and the revision change.
    chaos.silence = {passage_point_id(5, 2)}
    _run(world, client=chaos, window_pages=2)
    assert chaos.silenced == 1
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_audit_finds_damage_on_an_unlisted_page_and_repairs_it(tmp_path: Path) -> None:
    world = _world(tmp_path)
    # Damage of the kind no diff of the stores can see: a point of an unchanged page that says it
    # was cut from another text. The count is still right.
    world.client.set_payload(
        _COLLECTION, payload={"text_hash": 12345}, points=[passage_point_id(11, 0)]
    )
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_audit_residue_twice_raises_and_keeps_applied(tmp_path: Path) -> None:
    world = _world(tmp_path)
    point_id = passage_point_id(11, 0)
    world.client.set_payload(_COLLECTION, payload={"text_hash": 12345}, points=[point_id])
    chaos = _Chaos(world.client)
    chaos.silence = {point_id}
    chaos.silence_limit = None
    with pytest.raises(EmbedRefused, match=r"1 audited pages .* still do not match.*page ids 11"):
        _run(world, client=chaos, window_pages=2)
    assert _state(world)["applied_snapshot"] == _OLD_TAG


@pytest.mark.contract
def test_catch_up_count_still_wrong_after_the_reapply_raises_and_keeps_applied(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.lose = {passage_point_id(3, 4)}
    chaos.lose_limit = None
    with pytest.raises(EmbedRefused, match=r"holds 56 points .* where 57 are expected"):
        _run(world, client=chaos, window_pages=2)
    assert _state(world)["applied_snapshot"] == _OLD_TAG


@pytest.mark.contract
def test_catch_up_transport_failures_are_retried_and_the_result_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(catchup, "_UPSERT_RETRY_SECONDS", 0.0)
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.flaky.update({"upsert": 1, "batch_update_points": 1, "delete": 1})
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.catchup"):
        _run(world, client=chaos, window_pages=2)
    assert caplog.text.count("failed in transport") == 3
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_catch_up_pending_without_its_change_list_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 1)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    for path in _lists(world):
        path.unlink()
    with pytest.raises(EmbedRefused, match=r"change list .* missing or unreadable"):
        _run(world, window_pages=2)
    assert _state(world)["applied_snapshot"] == _OLD_TAG


def _kill_in_the_first_window(world: _World) -> Path:
    """Run until the first window's upsert is written and the process dies; the list's path."""
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 1)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    [path] = _lists(world)
    return path


def _garbage(lines: list[str]) -> list[str]:
    """Page 4's line is not a line of a list."""
    return [*lines[:3], "this is not a change list line", *lines[4:]]


def _descending(lines: list[str]) -> list[str]:
    """Pages 4 and 5 swapped: the ids no longer ascend."""
    return [*lines[:3], lines[4], lines[3], *lines[5:]]


def _unknown_kind(lines: list[str]) -> list[str]:
    """Page 4 is of a kind the engine does not know."""
    page, _, rest = lines[3].partition(" ")
    return [*lines[:3], f"{page} frobnicated {rest.partition(' ')[2]}", *lines[4:]]


def _short(lines: list[str]) -> list[str]:
    """Page 4's line lost its last fields."""
    return [*lines[:3], " ".join(lines[3].split()[:3]), *lines[4:]]


@pytest.mark.contract
@pytest.mark.parametrize(
    "damage",
    [_garbage, _descending, _unknown_kind, _short],
    ids=["garbage", "ids-descend", "unknown-kind", "short-line"],
)
def test_catch_up_resume_with_a_damaged_change_list_refuses_and_goes_on_once_it_is_whole(
    tmp_path: Path, damage: Callable[[list[str]], list[str]]
) -> None:
    world = _world(tmp_path)
    path = _kill_in_the_first_window(world)
    original = path.read_text(encoding="utf-8")
    path.write_text("\n".join(damage(original.splitlines())) + "\n", encoding="utf-8")
    with pytest.raises(EmbedRefused, match=r"is damaged; run `embed --full`"):
        _run(world, window_pages=2)
    assert _state(world)["applied_snapshot"] == _OLD_TAG
    # A refusal changes nothing it need not: with the list back as it was, the run goes on.
    path.write_text(original, encoding="utf-8")
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path)


def _another_target(header: dict[str, Any]) -> dict[str, Any]:
    """A header that names a different target."""
    return {**header, "target": "20270101"}


def _another_start(header: dict[str, Any]) -> dict[str, Any]:
    """A header that names a different starting snapshot."""
    return {**header, "applied": "20260901"}


def _no_counts(header: dict[str, Any]) -> dict[str, Any]:
    """A header without the counts a resume reports from."""
    return {key: value for key, value in header.items() if key != "counts"}


@pytest.mark.contract
@pytest.mark.parametrize(
    ("alter", "message"),
    [
        (_another_target, r"change list .* is for another catch-up"),
        (_another_start, r"change list .* is for another catch-up"),
        (_no_counts, r"change list .* missing or unreadable"),
    ],
    ids=["other-target", "other-start", "no-counts"],
)
def test_catch_up_resume_with_a_change_list_header_that_does_not_fit_refuses(
    tmp_path: Path, alter: Callable[[dict[str, Any]], dict[str, Any]], message: str
) -> None:
    world = _world(tmp_path)
    path = _kill_in_the_first_window(world)
    first, _, rest = path.read_text(encoding="utf-8").partition("\n")
    path.write_text(json.dumps(alter(json.loads(first))) + "\n" + rest, encoding="utf-8")
    state = _state_bytes(world)
    with pytest.raises(EmbedRefused, match=message):
        _run(world, window_pages=2)
    assert _state_bytes(world) == state


@pytest.mark.contract
def test_catch_up_resume_with_a_header_that_is_not_json_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    path = _kill_in_the_first_window(world)
    _, _, rest = path.read_text(encoding="utf-8").partition("\n")
    path.write_text("{this is not json\n" + rest, encoding="utf-8")
    with pytest.raises(EmbedRefused, match=r"change list .* missing or unreadable"):
        _run(world, window_pages=2)
    assert _state(world)["applied_snapshot"] == _OLD_TAG


# -- the engine: the target changes while the catch-up is pending -------------------------------


def _second_target(*, drop_kappa: bool) -> list[Article]:
    """A later snapshot than `_new_articles()`: page 2 is back to its October text.

    So the diff against October no longer lists page 2, though a catch-up to the first target
    rewrote it. With `drop_kappa`, page 10 (added by the first target) is gone too: in neither
    October's store nor this one.
    """
    pages = {article.page_id: article for article in _new_articles()}
    pages[2] = next(article for article in _old_articles() if article.page_id == 2)
    if drop_kappa:
        del pages[10]
    return sorted(pages.values(), key=lambda article: article.page_id)


@pytest.mark.contract
@_SEEDS
def test_catch_up_target_changed_while_pending_replans_with_the_union(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    second = _second_target(drop_kappa=True)
    write_store(world.config, second, make_snapshot("2027-01-01"))
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 3)  # the last window ([9, 10]) is written, its checkpoint not
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    # The new target is planned again; its first embedding fails, so the plan can be looked at.
    with (
        caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"),
        pytest.raises(EmbedError, match="went away"),
    ):
        _run(world, _FailsAt(1), tag="20270101", window_pages=2)
    assert "planning again" in caplog.text
    assert [path.name for path in _lists(world)] == ["catchup_20261001_20261001_20270101.list"]
    entries = {entry.page_id: entry for entry in catchup._iter_list(_lists(world)[0])}
    assert (entries[2].kind, entries[2].target_hash) == ("recheck", world.old[1].text_hash)
    assert (entries[10].kind, entries[10].target_hash) == ("recheck", None)
    assert {page for page, entry in entries.items() if entry.kind != "recheck"} == {
        3, 4, 5, 6, 8, 9,
    }
    state = _state(world)
    assert (state["catchup_target"], state["catchup_phase"]) == ("20270101", "apply")
    assert (state["catchup_last_page_id"], state["catchup_expected"]) == (-1, 54)
    assert state["catchup_base"] == 54
    assert (state["catchup_embedded"], state["catchup_moved"]) == (0, 0)
    report = _run(world, tag="20270101", window_pages=2)
    assert (report.applied, report.target) == (_OLD_TAG, "20270101")
    assert (report.listed["recheck"], report.passages) == (2, 55)
    assert _lists(world) == []
    _assert_full_run(world, tmp_path, new=second, date="2027-01-01", unhashed=_unhashed(legacy))


def _without_embed_hash(
    points: list[tuple[int, dict[str, Any], list[float]]],
) -> list[tuple[int, dict[str, Any], list[float]]]:
    """The same points with `embed_hash` taken out of every payload."""
    return [
        (point_id, {key: value for key, value in payload.items() if key != "embed_hash"}, vector)
        for point_id, payload, vector in points
    ]


@pytest.mark.contract
@_SEEDS
def test_catch_up_reverted_page_in_old_list_is_repaired(tmp_path: Path, legacy: bool) -> None:
    world = _world(tmp_path, legacy=legacy)
    write_store(world.config, _second_target(drop_kappa=False), make_snapshot("2027-01-01"))
    october = _page_points(world, 2)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 1)  # page 2's window is written, and then the process dies
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    # Page 2 now holds the first target's text...
    assert _page_points(world, 2) != october
    report = _run(world, tag="20270101", window_pages=2)
    assert report.listed["recheck"] == 1
    # ...and the second target, which is October's text for it, puts October's points back (a
    # legacy page gains its `embed_hash` on the way, which October's points did not have).
    _assert_same_points(
        _without_embed_hash(_page_points(world, 2)), _without_embed_hash(october)
    )
    _assert_full_run(
        world,
        tmp_path,
        new=_second_target(drop_kappa=False),
        date="2027-01-01",
        unhashed=_unhashed(legacy),
    )


def _kill_with_the_last_window_written(world: _World) -> None:
    """Run the first target until its last window is written and its checkpoint is not."""
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 3)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize("goes_on_with", ["second", "first"])
def test_catch_up_killed_in_the_replan_after_the_new_list_is_published_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool, goes_on_with: str
) -> None:
    world = _world(tmp_path, legacy=legacy)
    second = _second_target(drop_kappa=True)
    write_store(world.config, second, make_snapshot("2027-01-01"))
    _kill_with_the_last_window_written(world)
    before = _state_bytes(world)
    with monkeypatch.context() as patched:
        _kill_before_state_write(patched, 1)  # the re-plan's own: the list is out, the state is not
        with pytest.raises(_KilledError):
            _run(world, tag="20270101", window_pages=2)
    # The state still names the first target and its list; the second's list is a stray beside it.
    assert _state_bytes(world) == before
    assert [path.name for path in _lists(world)] == [
        "catchup_20261001_20261001_20261201.list",
        "catchup_20261001_20261001_20270101.list",
    ]
    if goes_on_with == "second":
        report = _run(world, tag="20270101", window_pages=2)
        assert report.listed["recheck"] == 2
        _assert_full_run(world, tmp_path, new=second, date="2027-01-01", unhashed=_unhashed(legacy))
    else:
        # The keyword index went back to the first target: its catch-up resumes, and the stray goes.
        _run(world, window_pages=2)
        _assert_full_run(world, tmp_path, unhashed=_unhashed(legacy))
    assert _lists(world) == []


@pytest.mark.contract
@_SEEDS
def test_catch_up_killed_in_the_replan_after_its_state_is_written_resumes_the_new_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    second = _second_target(drop_kappa=True)
    write_store(world.config, second, make_snapshot("2027-01-01"))
    _kill_with_the_last_window_written(world)
    with monkeypatch.context() as patched:
        # Right after the re-plan's state is written, before the first list is deleted.
        _kill_after_state_write(patched, 1)
        with pytest.raises(_KilledError):
            _run(world, tag="20270101", window_pages=2)
    pending = _state(world)
    assert (pending["catchup_target"], pending["catchup_phase"]) == ("20270101", "apply")
    assert (pending["catchup_last_page_id"], pending["catchup_expected"]) == (-1, 54)
    assert len(_lists(world)) == 2  # both are there
    report = _run(world, tag="20270101", window_pages=2)
    assert (report.target, report.listed["recheck"]) == ("20270101", 2)
    assert _lists(world) == []  # the finish swept the first target's list as well
    _assert_full_run(world, tmp_path, new=second, date="2027-01-01", unhashed=_unhashed(legacy))


@pytest.mark.contract
@_SEEDS
def test_catch_up_back_to_the_applied_snapshot_while_pending_restores_it(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    # A rewritten page of a legacy collection gains `embed_hash`, so a legacy October is compared
    # without it; a hashed one is compared whole.
    stripped = _ALL_PAGES if legacy else frozenset[int]()
    october = _dump(world.client, _COLLECTION, stripped)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 3)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    # The keyword index was rolled back to October while the catch-up to December was pending.
    assert _choose(world, tag=_OLD_TAG) == "catch_up"
    report = _run(world, tag=_OLD_TAG, window_pages=2)
    assert (report.applied, report.target) == (_OLD_TAG, _OLD_TAG)
    assert (_state(world)["applied_snapshot"], _state(world)["catchup_target"]) == (_OLD_TAG, "")
    _assert_same_points(_dump(world.client, _COLLECTION, stripped), october)
    assert _state(world)["passages"] == 54


# -- the engine: refusals, and what a refusal leaves ---------------------------------------------


def _nothing_written(world: _World, state_before: bytes, points_before: Any) -> None:
    """No list, no scratch file, the state file byte for byte, the collection unchanged."""
    assert _lists(world) == []
    assert _state_bytes(world) == state_before
    _assert_same_points(_dump(world.client, _COLLECTION), points_before)


@pytest.mark.contract
def test_catch_up_valve_refuses_and_writes_nothing(tmp_path: Path) -> None:
    old = [
        make_article(page, f"Page{page}", _sections(f"Page{page}", "lead", "History"))
        for page in range(1, 6)
    ]
    new = [
        make_article(
            page,
            f"Page{page}",
            _sections(f"Page{page}", "lead", "History", "Reception"),
            revision_id=page * 10 + 2,
        )
        if page <= 3
        else old[page - 1]
        for page in range(1, 6)
    ]
    world = _world(tmp_path, old=old, new=new)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    embedder = _Embedder()
    with pytest.raises(EmbedRefused, match=r"3 of the 5 articles .* more than the 40%") as refused:
        _run(world, embedder, window_pages=2)
    assert "embed --full" in str(refused.value)
    assert "Page1" not in str(refused.value)
    assert embedder.requests == []
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_catch_up_valve_does_not_count_a_disambiguation_flip(tmp_path: Path) -> None:
    old = [
        make_article(page, f"Page{page}", _sections(f"Page{page}", "lead", "History"))
        for page in range(1, 4)
    ]
    new = [replace(article, is_disambiguation=True, revision_id=99) for article in old]
    world = _world(tmp_path, old=old, new=new)
    report = _run(world)
    assert (report.listed["disambiguation"], report.embedded) == (3, 0)
    assert report.kept == 6


@pytest.mark.contract
def test_catch_up_embed_trip_refuses_and_a_rerun_refuses_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    monkeypatch.setattr(catchup, "_TRIP_AFTER_PASSAGES", 5)
    monkeypatch.setattr(catchup, "_TRIP_FRACTION", 0.10)
    # The first window has pages 2 and 3: 2 embedded, 3 moved and 4 kept, 9 passages written.
    with pytest.raises(EmbedRefused, match=r"2 of the 9 passages written so far"):
        _run(world, window_pages=2)
    state = _state(world)
    assert (state["applied_snapshot"], state["catchup_phase"]) == (_OLD_TAG, "apply")
    assert state["catchup_last_page_id"] == 3  # the window that tripped it is written
    assert (state["catchup_embedded"], state["catchup_moved"], state["catchup_kept"]) == (2, 3, 4)
    # The counters are in the state, so the next start refuses before it builds a window.
    again = _Embedder()
    with pytest.raises(EmbedRefused, match=r"2 of the 9 passages written so far") as refused:
        _run(world, again, window_pages=2)
    assert "embed --full" in str(refused.value)
    assert again.requests == []
    assert _state(world)["catchup_last_page_id"] == 3


@pytest.mark.contract
def test_catch_up_embed_trip_stays_quiet_below_the_passage_count_and_below_the_ratio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    # Past the count, with a ratio of 10 embedded in 57 written and a limit of 60%.
    monkeypatch.setattr(catchup, "_TRIP_AFTER_PASSAGES", 5)
    _run(world, window_pages=2)
    assert _state(world)["applied_snapshot"] == _NEW_TAG
    world = _world(tmp_path / "second")
    # Above the ratio, but never as many passages as the count asks for.
    monkeypatch.setattr(catchup, "_TRIP_AFTER_PASSAGES", 1_000)
    monkeypatch.setattr(catchup, "_TRIP_FRACTION", 0.0)
    _run(world, window_pages=2)
    assert _state(world)["applied_snapshot"] == _NEW_TAG


@pytest.mark.contract
def test_catch_up_base_count_mismatch_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.client.delete(
        _COLLECTION,
        points_selector=models.PointIdsList(points=[passage_point_id(1, 0)]),
    )
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    with pytest.raises(EmbedRefused, match=r"holds 53 points but its state says 54") as refused:
        _run(world)
    assert "embed --full" in str(refused.value)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_catch_up_store_of_applied_missing_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    store_path(world.config.data_dir, make_snapshot("2026-10-01")).unlink()
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    with pytest.raises(EmbedRefused, match=r"article store of snapshot 20261001") as refused:
        _run(world)
    assert "embed --full" in str(refused.value)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_catch_up_dry_run_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world(tmp_path)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)

    def no_lookup(self: ArticleStore, page_id: int) -> Any:
        msg = "the plan looked a page up"
        raise AssertionError(msg)

    # The plan is two sequential signature streams: never a lookup of one page.
    monkeypatch.setattr(ArticleStore, "get", no_lookup)
    report = _run(world, dry_run=True)
    assert report.dry_run is True
    assert (report.mode, report.listed, report.passages) == ("catch_up", _LISTED, 54)
    assert (report.embedded, report.moved, report.kept, report.deleted) == (0, 0, 0, 0)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_catch_up_without_an_embedder_refuses_unless_it_is_a_dry_run(tmp_path: Path) -> None:
    world = _world(tmp_path)
    store = open_store_for_snapshot(world.config, _NEW_TAG)
    try:
        with pytest.raises(ValueError, match="needs an embedder"):
            asyncio.run(run_catch_up(world.config, world.client, store, None))
    finally:
        store.close()


@pytest.mark.contract
def test_catch_up_never_touches_collection_settings_or_aliases(tmp_path: Path) -> None:
    world = _world(tmp_path)
    settings = world.client.get_collection(_COLLECTION).config.model_dump_json()
    aliases = world.client.get_aliases().model_dump_json()
    _run(world, client=_Chaos(world.client), window_pages=2)
    assert world.client.get_collection(_COLLECTION).config.model_dump_json() == settings
    assert world.client.get_aliases().model_dump_json() == aliases
    assert [entry.name for entry in world.client.get_collections().collections] == [_COLLECTION]


@pytest.mark.contract
def test_catch_up_plans_with_room_for_the_vacuum_above_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, min_free_disk_gb=7)
    asked: list[tuple[Any, ...]] = []

    def spy(*args: Any, **kwargs: Any) -> None:
        asked.append((*args, kwargs))

    monkeypatch.setattr(catchup, "ensure_free_space", spy)
    _run(world, window_pages=2)
    # Two segments at the cap, 10,000,000 KB x 1024 x 1.27, vacuumed at once: 24.2 GB, rounded up.
    assert asked == [(world.config.data_dir, 7, f"the catch-up of {_COLLECTION}", {"room_gb": 25})]


@pytest.mark.contract
def test_catch_up_without_the_disk_room_refuses_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)

    def full_disk(*args: Any, **kwargs: Any) -> None:
        msg = "not enough free disk"
        raise BuildError(msg)

    monkeypatch.setattr(catchup, "ensure_free_space", full_disk)
    with pytest.raises(BuildError, match="not enough free disk"):
        _run(world)
    _nothing_written(world, state, points)


# -- the engine: finishing, and what is logged ---------------------------------------------------


@pytest.mark.contract
def test_catch_up_finish_clears_catchup_fields_and_deletes_the_list(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _run(world, window_pages=2)
    state = _state(world)
    assert (state["applied_snapshot"], state["passages"], state["articles"]) == (_NEW_TAG, 57, 23)
    assert state["complete"] is True
    assert state["catchup_target"] == state["catchup_phase"] == ""
    assert (state["catchup_last_page_id"], state["catchup_base"], state["catchup_expected"]) == (
        -1,
        -1,
        -1,
    )
    counters = [state[f"catchup_{kind}"] for kind in ("embedded", "moved", "kept", "deleted")]
    assert counters == [0, 0, 0, 0]
    assert _lists(world) == []
    # The collection keeps its born name and the alias still points at it.
    assert embed._alias_target(world.client) == _COLLECTION
    info = embed.semantic_index_info(world.config.data_dir, _COLLECTION)
    assert info is not None
    assert (info.applied_snapshot, info.catchup_target) == (_NEW_TAG, "")


@pytest.mark.contract
def test_catch_up_a_collection_that_already_reflects_the_target_is_left_alone(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    report = _run(world, tag=_OLD_TAG)
    assert (report.mode, report.listed, report.passages) == ("nothing", {}, 54)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_catch_up_logs_counts_never_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.lose = {passage_point_id(2, 2)}
    with caplog.at_level(logging.DEBUG):
        _run(world, client=chaos, progress_seconds=0.0, window_pages=2)
    logged = [record.getMessage() for record in caplog.records]
    assert any("catch-up" in line and "listed pages" in line for line in logged)
    assert any("do not match the target" in line for line in logged)  # a repair was logged too
    forbidden = [article.title for article in (*world.old, *world.new)] + [
        "committee",
        "covered here",
        "revised",
    ]
    for line in logged:
        assert not [secret for secret in forbidden if secret in line], line


# -- the engine: choose_mode, one test per row ---------------------------------------------------


@pytest.mark.contract
def test_choose_mode_full_flag_is_a_full_run(tmp_path: Path) -> None:
    assert _choose(_world(tmp_path), full=True) == "full"


@pytest.mark.contract
def test_choose_mode_incomplete_collection_of_the_target_resumes_that_full_run(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    with pytest.raises(EmbedError, match="went away"):
        asyncio.run(
            run_embed(
                world.config,
                FakeSource(world.new, make_snapshot("2026-12-01")),
                world.client,
                _FailsAt(2),
            )
        )
    assert world.client.collection_exists(f"wikipedia_semantic_{_NEW_TAG}")
    assert _choose(world) == "full"


@pytest.mark.contract
def test_choose_mode_no_alias_is_a_first_full_run(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.client.update_collection_aliases(
        change_aliases_operations=[
            models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=embed.ALIAS))
        ]
    )
    assert _choose(world) == "full"


@pytest.mark.contract
def test_choose_mode_alias_without_a_readable_state_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    (world.config.data_dir / "state" / f"index_semantic_{_OLD_TAG}.json").write_text("{")
    with pytest.raises(EmbedRefused, match="no readable, complete state"):
        _choose(world)


@pytest.mark.contract
def test_choose_mode_alias_with_an_incomplete_state_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    path = world.config.data_dir / "state" / f"index_semantic_{_OLD_TAG}.json"
    path.write_text(json.dumps({**_state(world), "complete": False}))
    with pytest.raises(EmbedRefused, match="no readable, complete state"):
        _choose(world)


@pytest.mark.contract
def test_choose_mode_other_settings_refuse(tmp_path: Path) -> None:
    world = _world(tmp_path)
    other = _config(world.root / "live", embedding_model="another-model")
    with pytest.raises(EmbedRefused, match=r"model 'bge-m3' -> 'another-model'.*embed --full"):
        _choose(world, config=other)


@pytest.mark.contract
def test_choose_mode_collection_ahead_of_the_target_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    write_store(world.config, _old_articles(), make_snapshot("2026-09-01"))
    with pytest.raises(EmbedRefused, match=r"reflects snapshot 20261001, later than the 20260901"):
        _choose(world, tag="20260901")


@pytest.mark.contract
def test_choose_mode_collection_at_the_target_with_nothing_pending_is_nothing(
    tmp_path: Path,
) -> None:
    assert _choose(_world(tmp_path), tag=_OLD_TAG) == "nothing"


@pytest.mark.contract
def test_choose_mode_store_of_the_applied_snapshot_missing_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    store_path(world.config.data_dir, make_snapshot("2026-10-01")).unlink()
    with pytest.raises(EmbedRefused, match=r"article store of snapshot 20261001"):
        _choose(world)


@pytest.mark.contract
def test_choose_mode_a_collection_behind_the_target_is_a_catch_up(tmp_path: Path) -> None:
    assert _choose(_world(tmp_path)) == "catch_up"


# -- after the run: waiting for the collection to turn green -------------------------------------


class _Time:
    """A clock and a sleep that share one counter: sleeping advances time and takes none."""

    def __init__(self, on_sleep: Callable[[int], None] | None = None) -> None:
        self.now = 0.0
        self.slept: list[float] = []
        self._on_sleep = on_sleep

    def clock(self) -> float:
        """The injected monotonic clock."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """The injected sleep: record it, advance the clock, and let the test act."""
        self.slept.append(seconds)
        self.now += seconds
        if self._on_sleep is not None:
            self._on_sleep(len(self.slept))


class _FlakyQdrant(FakeQdrant):
    """A `FakeQdrant` whose first `failures` descriptions of a collection raise `error`."""

    def __init__(self, status: str, failures: int, error: Exception) -> None:
        super().__init__({SEMANTIC: semantic_info(status=status)})
        self.failures = failures
        self.error = error

    def get_collection(self, collection_name: str, **kwargs: Any) -> models.CollectionInfo:
        """Raise the error while failures remain, then answer."""
        if self.failures > 0:
            self.failures -= 1
            raise self.error
        return super().get_collection(collection_name, **kwargs)


def _wait(
    client: Any, time: _Time, caplog: pytest.LogCaptureFixture, **limits: float
) -> tuple[bool, list[str]]:
    """Run `wait_for_green` on the injected time; return its answer and the messages it logged."""
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        green = wait_for_green(client, clock=time.clock, sleep=time.sleep, **limits)
    return green, [record.getMessage() for record in caplog.records]


@pytest.mark.unit
def test_wait_for_green_a_green_collection_returns_at_once_without_sleeping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    time = _Time()
    green, messages = _wait(FakeQdrant({SEMANTIC: semantic_info(status="green")}), time, caplog)
    assert green is True
    assert time.slept == []
    assert any("is green after 0 s" in message for message in messages)


@pytest.mark.unit
def test_wait_for_green_a_yellow_collection_is_polled_every_minute_until_it_turns_green(
    caplog: pytest.LogCaptureFixture,
) -> None:
    qdrant = FakeQdrant({SEMANTIC: semantic_info(status="yellow")})
    time = _Time(lambda sleeps: qdrant.set_status(SEMANTIC, "green") if sleeps == 3 else None)
    green, _ = _wait(qdrant, time, caplog)
    assert green is True
    assert time.slept == [60.0, 60.0, 60.0]
    assert set(qdrant.described) == {SEMANTIC}  # the collection the alias points at


@pytest.mark.unit
def test_wait_for_green_a_collection_that_stays_yellow_times_out_with_a_warning_naming_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    time = _Time()
    green, _ = _wait(FakeQdrant({SEMANTIC: semantic_info(status="yellow")}), time, caplog)
    assert green is False
    assert sum(time.slept) == catchup.GREEN_WAIT_SECONDS == 6 * 3600.0
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "still yellow after 21600 s" in warning.getMessage()


@pytest.mark.unit
def test_wait_for_green_logs_a_progress_line_every_ten_minutes_with_the_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    qdrant = FakeQdrant({SEMANTIC: semantic_info(status="yellow")})
    time = _Time(lambda sleeps: qdrant.set_status(SEMANTIC, "green") if sleeps == 35 else None)
    _, messages = _wait(qdrant, time, caplog)
    progress = [message for message in messages if "waiting for the semantic" in message]
    assert [message.rsplit(" ", 2)[-2] for message in progress] == ["600", "1200", "1800"]
    assert all("yellow" in message for message in progress)


@pytest.mark.unit
def test_wait_for_green_one_transient_qdrant_error_is_tolerated_and_asked_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    qdrant = _FlakyQdrant("green", 1, ResponseHandlingException(OSError("connection refused")))
    time = _Time()
    green, messages = _wait(qdrant, time, caplog)
    assert green is True
    assert time.slept == [60.0]
    warnings = [m for m in messages if "could not read the collection's status" in m]
    assert warnings == [
        "catch-up: could not read the collection's status (ResponseHandlingException); "
        "asking again"
    ]


@pytest.mark.unit
def test_wait_for_green_a_qdrant_that_never_answers_ends_like_a_timeout_with_one_error_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    qdrant = _FlakyQdrant("green", 10**6, ResponseHandlingException(OSError("down")))
    time = _Time()
    green, messages = _wait(qdrant, time, caplog, limit_seconds=3600.0)
    assert green is False
    assert sum(time.slept) == 3600.0
    # One line for the streak of errors, one for the timeout, which names the unknown status.
    assert sum("could not read" in message for message in messages) == 1
    assert any("still unknown after 3600 s" in message for message in messages)


@pytest.mark.unit
def test_wait_for_green_an_unset_alias_counts_as_not_green_yet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    qdrant = FakeQdrant({SEMANTIC: semantic_info(status="green")}, aliases={})
    green, _ = _wait(qdrant, _Time(), caplog, limit_seconds=300.0)
    assert green is False
    assert qdrant.described == []
