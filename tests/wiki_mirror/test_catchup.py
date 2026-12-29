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
reconcile repeated after every possible partial application. A kept point is written by the
keys that differ, in groups (`KeepGroup`), and a kept point of a collection that has no
`embed_hash` stays without it: the tests name the groups, the legacy and hashed points that
share one, the points that need different keys, a legacy point that carries the target's text
hash (a window repeated after it was written) and so is still recognised, and one that carries a
superseded target's, which is embedded again. A short group of tests on `_Window` and
`_keep_operations` follows: pages with the same keys share an operation, which is split at
`_KEEP_POINTS`, and `kept` counts points.

The engine tests (`choose_mode`, `run_catch_up`) follow, from "the engine". They run against
Qdrant's in-memory local mode, two real article stores under a test `data_dir` and a fake embedder
whose vectors are a function of the text, and their oracle is a full run (`embed.run_embed`) over
the new store into a fresh collection: whatever the catch-up does, the collection it leaves must
have the same ids, payloads and vectors. Faults are injected through `_Chaos`, a client wrapper
that crashes after a chosen write, loses a write silently, or fails in transport; and through a
patched state writer for the crash just before (or just after) a checkpoint. The collection is
seeded both as a full run now writes it and as the live one is (no point has `embed_hash`), and
the tests that matter for resuming run on both. In the legacy seed the oracle allows a point to
lack `embed_hash` only where it is a kept point (its embedded text is October's at the same id),
and the main legacy test requires exactly those points to lack it. A catch-up writes about one
set-payload operation a page (`_Chaos.payload_operations` counts them), the next month's catch-up
still keeps what this one kept, and a crash after the keep updates embeds none of them again.
Verify is qualified on its own too (`_residue`, from payloads alone): it accepts kept legacy
points, and finds a lost keep update (old text hash, revision or flag), a lost upsert over a
legacy point on a changed page and on a renamed page, where the missing hash is what shows it.
Failure paths named there: a crash after every
step of a window's commit, a failed commit with later windows already built, a write lost after
verify passed (a power cut) and the settling wait that guards it, a crash in the re-plan (before
and after its state is written), in the whole-list re-apply and in the finish, a lost upsert of an
existing point (found by verify) and of a brand-new one (found only by the count), residue that
survives its repair, a target that changes while the catch-up is pending, one that reverts a page
the old target touched, a damaged change list or one for another catch-up, a section removed from
the middle of a page, the safety valve, the embed trip (and its refusal on a rerun), a collection
whose count is not what its state says, a store of the applied snapshot that is gone, a transport
failure, and a log that must carry no title or text.

The pages of the list are prepared by several builder threads, ahead of the window being built
(`catchup._ReadAhead`), and a wider world (`_wide_world`: ninety-eight pages, about forty listed)
gives them blocks enough to run at once. The windows, their operations, the texts embedded and
the end state must be those of one builder, and of a model that packs the pages one at a time
(`_serial_windows`), under five ways of cutting the list; the commits stay in window order when a
later block is ready first, and the checkpoints go with them; the first failure in list order is
the one raised, from a builder or from a commit, and leaves no thread running and nothing written
after it; the pages prepared ahead reach their bound and never pass it, and the builders run at the
same time and never more than their number; a crash and a resume, and a repair, go as with one.

A finished catch-up does not wait for Qdrant's optimizer (D17): there is no wait to qualify here,
and `test_catchup_module_no_longer_has_a_wait_for_green` pins that it is gone.

The repair (`run_repair`, "the repair" at the end) is qualified last, over the October world: a
collection that a full run just wrote, damaged by hand the way Qdrant 1.12.4 damaged the live one
(deleted points that came back, a stale copy of a point) and the ways a sweep must also find
(a page the store lacks, in the middle and above the last page; a stale payload; a vector on the
wrong id). The oracle is the same: the collection ends equal to a full run over the store it
reflects, and a clean one is not written to at all, legacy points included. Failure paths named
there: a crash after every kind of write and at the checkpoints, resumed with nothing embedded
twice; a dry run that writes nothing, not even the state; a catch-up that is pending, and a
repair that is, each refusing the other; a store of the wrong size; the trip and its refusal on a
rerun, for the tail above the store's last page too, checked before any of it is deleted; a
Qdrant older than the fix for deletes (refused for a write run, warned about for a dry run, an
unreadable version refused); a crash at every checkpoint of one-page windows over pages the store
lacks; a lost write found by the final count (and the second sweep it costs, once); a count that
moves during the settling wait; and a log that carries no text.

See docs/DESIGN.md section 12.6.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException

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
    KeepGroup,
    PageOps,
    RepairReport,
    choose_mode,
    reconcile,
    run_catch_up,
    run_repair,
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
from wiki_mirror.progress import (
    PROGRESS_FILE_NAME,
    ProgressPublisher,
    SemanticProgress,
    progress_file,
    read_progress,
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
        for group in ops.keep_updates:
            for point_id in group.point_ids:
                # A set-payload merges: the keys the group does not name stay as they are.
                self.points[point_id].payload.update(group.payload)
        for point_id in ops.deletes:
            del self.points[point_id]


def _chunk(article: Article, index: int) -> Chunk:
    """The article's passage number `index`."""
    return next(chunk for chunk, _ in embeddable_passages(article)[0] if chunk.index == index)


def _kept(ops: PageOps) -> list[int]:
    """The ids of every point `ops` keeps (updates the payload of), ascending, across its groups."""
    return sorted(point_id for group in ops.keep_updates for point_id in group.point_ids)


def _assert_is_full_run(held: _Collection, target: Article) -> None:
    """The points equal what a full run over `target` writes, but for a kept legacy point's hash.

    A kept point of an earlier full run has no `embed_hash` (it keeps deriving it); every other
    point, and every vector, is exactly the full run's.
    """
    expected = _Collection.full_run(target).points
    assert held.points.keys() == expected.keys()
    for point_id, point in held.points.items():
        want = expected[point_id]
        assert point.vector == want.vector
        if "embed_hash" in point.payload:
            assert point.payload == want.payload
        else:
            assert point.payload == {k: v for k, v in want.payload.items() if k != "embed_hash"}


# -- the page keeps its text ---------------------------------------------------------------------


@pytest.mark.unit
def test_reconcile_unchanged_text_keeps_every_legacy_point_and_updates_only_the_revision() -> None:
    old = _page()
    target = _page(revision_id=72)
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    # One group for the page, naming the one key that differs; a legacy point is not given a hash.
    assert ops.keep_updates == (KeepGroup({"revision_id": 72}, tuple(_id(n) for n in range(5))),)
    assert (ops.moves, ops.embeds, ops.deletes, ops.delta) == ((), (), (), 0)
    held.apply(ops)
    _assert_is_full_run(held, target)
    assert all("embed_hash" not in point.payload for point in held.points.values())


@pytest.mark.unit
def test_reconcile_disambiguation_only_updates_payload_without_vectors() -> None:
    old = _page()
    target = _page(is_disambiguation=True)
    held = _Collection.full_run(old)
    ops = reconcile(_PAGE, target, old, held.held())
    assert ops.keep_updates == (
        KeepGroup({"disambiguation": True}, tuple(_id(n) for n in range(5))),
    )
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
    assert _kept(ops) == [_id(0)]
    assert (ops.deletes, ops.delta) == ((), 1)
    held.apply(ops)
    _assert_is_full_run(held, target)


@pytest.mark.unit
def test_reconcile_edited_chunk_is_embedded_and_neighbours_kept_by_one_group() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")})
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    assert [dst for dst, _, _ in ops.embeds] == [_id(2)]
    assert (ops.moves, ops.deletes, ops.delta) == ((), (), 0)
    # The kept points carry the page's new text hash, which is the only thing that changed, so
    # one operation writes it to all four; the embedded point gets its whole payload instead.
    assert ops.keep_updates == (
        KeepGroup({"text_hash": target.text_hash}, (_id(0), _id(1), _id(3), _id(4))),
    )
    held.apply(ops)
    _assert_is_full_run(held, target)
    hashed = {number for number in range(5) if "embed_hash" in held.points[_id(number)].payload}
    assert hashed == {2}  # only the embedded point has one, as only it was written whole


@pytest.mark.unit
def test_reconcile_kept_hashed_points_are_updated_without_an_embed_hash_key() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")}, revision_id=72)
    held = _Collection.full_run(old)
    ops = reconcile(_PAGE, target, old, held.held())
    # A hashed point's `embed_hash` is the new one already (it is kept because it is).
    assert ops.keep_updates == (
        KeepGroup(
            {"revision_id": 72, "text_hash": target.text_hash},
            (_id(0), _id(1), _id(3), _id(4)),
        ),
    )
    held.apply(ops)
    assert held.points == _Collection.full_run(target).points


@pytest.mark.unit
def test_reconcile_legacy_and_hashed_points_of_one_page_share_a_group() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")})
    held = _Collection.full_run(old, legacy=True)
    # A page the first catch-up (which gave a kept point its hash) left half-and-half.
    for number in (1, 3):
        held.points[_id(number)].payload["embed_hash"] = embed_hash(old, _chunk(old, number))
    ops = reconcile(_PAGE, target, old, held.held())
    assert ops.keep_updates == (
        KeepGroup({"text_hash": target.text_hash}, (_id(0), _id(1), _id(3), _id(4))),
    )


@pytest.mark.unit
def test_reconcile_points_that_need_different_keys_are_different_groups() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")}, revision_id=72)
    held = _Collection.full_run(old, legacy=True)
    # Chunk 1 already has the new revision (say a repair wrote it), and chunk 4 already has the
    # whole new payload: it needs nothing.
    held.points[_id(1)].payload["revision_id"] = 72
    held.points[_id(4)].payload.update(revision_id=72, text_hash=target.text_hash)
    ops = reconcile(_PAGE, target, old, held.held())
    assert ops.keep_updates == (
        KeepGroup({"revision_id": 72, "text_hash": target.text_hash}, (_id(0), _id(3))),
        KeepGroup({"text_hash": target.text_hash}, (_id(1),)),
    )
    held.apply(ops)
    _assert_is_full_run(held, target)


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


#: Four sections, the second headed by the page's own title: `compose_indexed_text` leaves the
#: title out of that passage (it equals the heading, ignoring case), so a rename to another case
#: of the title leaves that passage's embedding text as it was, and changes the other three's.
_TITLED_SECTIONS = {
    "": _para("The lead"),
    "Atlantis": _para("Atlantis"),
    "History": _para("History"),
    "Economy": _para("Economy"),
}


def _case_renamed_pages() -> tuple[Article, Article]:
    """A page with a section headed by its title, before and after a rename to ALL CAPS."""
    return _page(_TITLED_SECTIONS), _page(_TITLED_SECTIONS, title="ATLANTIS", revision_id=72)


@pytest.mark.unit
def test_reconcile_case_only_rename_gives_the_kept_legacy_point_its_embed_hash() -> None:
    old, target = _case_renamed_pages()
    held = _Collection.full_run(old, legacy=True)
    ops = reconcile(_PAGE, target, old, held.held())
    # The passage whose text did not change is kept, and the others, which carry the title, are
    # embedded again. A legacy point is written with its `embed_hash` on a renamed page, so that
    # every point of one has it.
    assert [dst for dst, _, _ in ops.embeds] == [_id(0), _id(2), _id(3)]
    hashed = {"embed_hash": embed_hash(target, _chunk(target, 1)), "revision_id": 72}
    assert ops.keep_updates == (KeepGroup(hashed, (_id(1),)),)
    held.apply(ops)
    _assert_is_full_run(held, target)
    assert all("embed_hash" in point.payload for point in held.points.values())
    # Reconciled again, the page needs nothing.
    again = reconcile(_PAGE, target, old, held.held())
    assert (again.keep_updates, again.moves, again.embeds, again.deletes) == ((), (), (), ())


@pytest.mark.unit
def test_reconcile_case_only_rename_of_a_hashed_page_writes_no_hash() -> None:
    old, target = _case_renamed_pages()
    ops = reconcile(_PAGE, target, old, _Collection.full_run(old).held())
    assert ops.keep_updates == (KeepGroup({"revision_id": 72}, (_id(1),)),)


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
    assert _kept(ops) == [_id(n) for n in range(4)]
    assert (ops.moves, ops.embeds, ops.delta) == ((), (), -1)
    held.apply(ops)
    _assert_is_full_run(held, target)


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
    # Already the target's page: the legacy points need nothing written.
    assert ops.keep_updates == ()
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
    _assert_is_full_run(held, target)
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
    # The lead was kept, so its point carries `changed`'s text hash and no embed hash: for a target
    # that is neither text it knows, nothing says what its vector is, and the lead is embedded
    # again (the cost of a superseded target; the vector is never guessed). Every other passage
    # comes back by a move from a point that names its own text.
    assert [dst for dst, _, _ in ops.embeds] == [_id(0)]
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


@pytest.mark.unit
def test_reconcile_legacy_point_kept_for_a_superseded_target_is_embedded_again() -> None:
    old = _page()
    first = _page({**_SECTIONS, "Geography": _para("Geography, as revised")})
    second = _page({**_SECTIONS, "Geography": _para("Geography, revised again")})
    held = _Collection.full_run(old, legacy=True)
    held.apply(reconcile(_PAGE, first, old, held.held()))
    # The first target kept four points, which now carry its text hash and no embed hash. The
    # second target is neither that text nor the old one, so they are not trusted: embedded again.
    ops = reconcile(_PAGE, second, old, held.held())
    assert [dst for dst, _, _ in ops.embeds] == [_id(n) for n in range(5)]
    assert (ops.keep_updates, ops.moves, ops.deletes, ops.delta) == ((), (), (), 0)
    held.apply(ops)
    assert held.points == _Collection.full_run(second).points


@pytest.mark.unit
def test_reconcile_legacy_point_with_the_target_text_hash_is_read_under_the_old_title() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")}, title="Poseidonis")
    held = _Collection.full_run(old, legacy=True)
    # As if a target with this very text and the old title had kept every point: they carry
    # the target's text hash, and their vectors are the old title's. Read under the target's title
    # they would be kept, with the wrong vectors; they are read under the old one, so nothing is.
    for point in held.points.values():
        point.payload["text_hash"] = target.text_hash
    ops = reconcile(_PAGE, target, old, held.held())
    assert (ops.keep_updates, ops.moves) == ((), ())
    assert [dst for dst, _, _ in ops.embeds] == [_id(n) for n in range(5)]
    assert all("Poseidonis" in text for _, text, _ in ops.embeds)


@pytest.mark.unit
def test_reconcile_kept_legacy_points_are_recognised_once_their_update_was_applied() -> None:
    old = _page()
    target = _page({**_SECTIONS, "Geography": _para("Geography, as revised")}, revision_id=72)
    held = _Collection.full_run(old, legacy=True)
    held.apply(reconcile(_PAGE, target, old, held.held()))
    # The window repeated after a crash that came after it was written: the kept points carry the
    # target's text hash and no embed hash, and still nothing is to be done, nor embedded again.
    assert reconcile(_PAGE, target, old, held.held()) == PageOps((), (), (), (), 0)


@pytest.mark.unit
def test_reconcile_next_month_derives_the_text_of_points_kept_by_the_last_one() -> None:
    october = _page()
    december = _page({**_SECTIONS, "Geography": _para("Geography, as revised")}, revision_id=72)
    january = _page(
        {**_SECTIONS, "Geography": _para("Geography, as revised"), "History": _para("History 2")},
        revision_id=73,
    )
    held = _Collection.full_run(october, legacy=True)
    held.apply(reconcile(_PAGE, december, october, held.held()))
    # December's catch-up left chunks 0, 1, 3 and 4 legacy, with December's text hash. January's
    # old article is December, so their text is derived from it, and only History is embedded.
    ops = reconcile(_PAGE, january, december, held.held())
    assert [dst for dst, _, _ in ops.embeds] == [_id(1)]
    assert (ops.moves, ops.deletes, ops.delta) == ((), (), 0)
    assert _kept(ops) == [_id(0), _id(2), _id(3), _id(4)]
    held.apply(ops)
    _assert_is_full_run(held, january)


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


# -- a window's payload updates -----------------------------------------------------------------


def _keeping(*groups: KeepGroup) -> PageOps:
    """The operations of a page that only keeps points."""
    return PageOps(groups, (), (), (), 0)


def _written(window: catchup._Window) -> list[tuple[dict[str, Any], list[int]]]:
    """What a window's payload updates write: each operation's keys and the points it names."""
    return [
        (operation.set_payload.payload, [int(point) for point in operation.set_payload.points])
        for operation in catchup._keep_operations(window)
    ]


@pytest.mark.unit
def test_window_pages_that_need_the_same_keys_written_share_one_operation() -> None:
    window = catchup._Window()
    flag = {"disambiguation": True}
    window.add(
        catchup._Entry(2, "disambiguation", 1, 2, True),
        _keeping(KeepGroup(dict(flag), (_id(0), _id(1)))),
    )
    window.add(
        catchup._Entry(3, "changed", 3, 4, True),
        _keeping(
            KeepGroup({"revision_id": 5, "text_hash": 3}, (30_000,)),
            KeepGroup(dict(flag), (30_001,)),
        ),
    )
    # Operations come in the order their keys first appeared, and a group's points in page order.
    assert _written(window) == [
        (flag, [_id(0), _id(1), 30_001]),
        ({"revision_id": 5, "text_hash": 3}, [30_000]),
    ]
    assert window.kept == 4  # points, not operations: what the state's `catchup_kept` counts


@pytest.mark.unit
def test_window_group_of_more_points_than_the_bound_is_split_into_operations_of_the_same_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catchup, "_KEEP_POINTS", 3)
    window = catchup._Window()
    window.add(
        catchup._Entry(2, "changed", 1, 2, False),
        _keeping(KeepGroup({"text_hash": 1}, tuple(range(20_000, 20_007)))),
    )
    assert _written(window) == [
        ({"text_hash": 1}, [20_000, 20_001, 20_002]),
        ({"text_hash": 1}, [20_003, 20_004, 20_005]),
        ({"text_hash": 1}, [20_006]),
    ]
    assert window.kept == 7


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
        #: Every set-payload operation that reached the client, in order: the keys it writes and
        #: the points it names (the ones it was asked for, before `silence` takes any out).
        self.payload_operations: list[tuple[dict[str, Any], list[int]]] = []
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
        """Apply payload updates, minus the points to silence (an operation may name many)."""
        with self._lock:
            self._enter("batch_update_points")
            operations = []
            for operation in kwargs.pop("update_operations"):
                point_ids = [int(point_id) for point_id in operation.set_payload.points]
                self.payload_operations.append((dict(operation.set_payload.payload), point_ids))
                self._record("batch_update_points", point_ids)
                applied = []
                for point_id in point_ids:
                    if point_id in self.silence and (
                        self.silence_limit is None or self.silenced < self.silence_limit
                    ):
                        self.silenced += 1
                    else:
                        applied.append(point_id)
                if applied:
                    operations.append(
                        models.SetPayloadOperation(
                            set_payload=models.SetPayload(
                                payload=operation.set_payload.payload, points=applied
                            )
                        )
                    )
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


#: Every page of either store (the ones `_new_articles()` does not list are unchanged, and the
#: audit looks at them).
_ALL_PAGES = frozenset(range(1, 25))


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
    legacy: bool = False,
) -> set[int]:
    """The collection equals what a full run over the new store writes into a fresh one.

    Ids, payloads (`embed_hash` included) and vectors, and the point count the state records.
    With `legacy` (the collection was seeded as the live one is, with no `embed_hash`) a point may
    still have none, as a kept point of the full run does; it is then compared without it. A
    point that has none must be one whose embedded text is what the full run's October gave the
    same id: a point that merely lost its hash, or was rewritten wrongly, cannot pass.

    Returns:
        The ids of the points without `embed_hash`, so a test can say which they are.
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
    want = _dump(reference, embed.collection_name(snapshot.tag))
    got = _dump(world.client, _COLLECTION)
    unhashed = {point_id for point_id, payload, _ in got if "embed_hash" not in payload}
    if legacy:
        assert unhashed <= _same_text_as_october(world, want)
        want = [
            (point_id, _without_embed_hash_key(payload) if point_id in unhashed else payload, vec)
            for point_id, payload, vec in want
        ]
    else:
        assert unhashed == set()
    _assert_same_points(got, want)
    state = _state(world)
    assert state["passages"] == len(want)
    assert state["applied_snapshot"] == snapshot.tag
    return unhashed


def _without_embed_hash_key(payload: dict[str, Any]) -> dict[str, Any]:
    """A payload without its `embed_hash`."""
    return {key: value for key, value in payload.items() if key != "embed_hash"}


def _same_text_as_october(
    world: _World, want: list[tuple[int, dict[str, Any], list[float]]]
) -> set[int]:
    """The ids whose passage is embedded from the very text the October store's passage had.

    `want` is what the full run writes. A point of a legacy collection keeps its October vector
    for as long as it has no `embed_hash`, so these are the only points that may still lack one.
    """
    october = _embed_hashes(world.old)
    return {
        point_id for point_id, payload, _ in want if october.get(point_id) == payload["embed_hash"]
    }


def _embed_hashes(articles: list[Article]) -> dict[int, int]:
    """The `embed_hash` of every passage of the articles, by point id: an oracle for what is kept.

    Independent of `reconcile`: what a passage is embedded from is a function of the article.
    """
    return {
        passage_point_id(article.page_id, chunk.index): embed_hash(article, chunk)
        for article in articles
        for chunk, _ in embeddable_passages(article)[0]
    }


def _unchanged_ids(old: list[Article], new: list[Article]) -> set[int]:
    """The ids whose passage is embedded from the very same text in both stores.

    A catch-up keeps these points where they are; reconcile takes no part in this answer.
    """
    before = _embed_hashes(old)
    after = _embed_hashes(new)
    return {point_id for point_id, digest in after.items() if before.get(point_id) == digest}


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
def test_catch_up_kept_legacy_points_are_reused_and_stay_without_embed_hash(tmp_path: Path) -> None:
    # As written before the field existed: no point carries embed_hash.
    world = _world(tmp_path, legacy=True)
    before = {point_id: vector for point_id, _, vector in _dump(world.client, _COLLECTION)}
    embedder = _Embedder()
    report = _run(world, embedder, window_pages=2)
    # Just as many embeddings as with hashes: the old text is known by the invariant, not by a
    # field, so shifted and untouched passages are reused.
    assert sorted(embedder.texts) == sorted(_texts_to_embed(world.old, world.new))
    assert report.kept == 10
    # What a full run writes, but for the hash of the points that were kept: exactly the points
    # whose passage has the same embedded text at the same id, listed pages' (2, 3, 5 and 8) and
    # unlisted pages' alike. Everything the catch-up wrote whole has it.
    unhashed = _assert_full_run(world, tmp_path, legacy=True)
    assert unhashed == _unchanged_ids(world.old, world.new)
    assert {point_id // PASSAGE_STRIDE for point_id in unhashed} >= {2, 3, 5, 8}
    # And a kept point still holds the vector it had: nothing was embedded or copied onto it.
    after = {point_id: vector for point_id, _, vector in _dump(world.client, _COLLECTION)}
    assert all(after[point_id] == before[point_id] for point_id in unhashed)


@pytest.mark.contract
@_SEEDS
def test_catch_up_writes_one_payload_operation_for_the_kept_points_of_a_page(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    report = _run(world, client=chaos, window_pages=256)
    assert report.kept == 10
    # Page 2 keeps three points, page 3 one, 5 three and 8 three: four operations, not ten.
    operations = chaos.payload_operations
    assert [sorted(point_ids) for _, point_ids in operations] == [
        [passage_point_id(2, n) for n in (0, 1, 3)],
        [passage_point_id(3, 0)],
        [passage_point_id(5, n) for n in range(3)],
        [passage_point_id(8, n) for n in range(3)],
    ]
    # Only the keys that differ, whichever way the collection was seeded: a kept point keeps its
    # `embed_hash` as it is, written or derived, so it is never among the keys.
    assert [set(keys) for keys, _ in operations] == [
        {"revision_id", "text_hash"},
        {"revision_id", "text_hash"},
        {"revision_id", "disambiguation"},
        {"revision_id", "text_hash"},
    ]
    assert chaos.calls["batch_update_points"] == 1
    _assert_full_run(world, tmp_path, legacy=legacy)


def _third_month_articles() -> list[Article]:
    """December with one more edit on two pages whose points December's catch-up kept.

    Page 2 rewrites its History, and page 5 (a disambiguation page since December) its Geography:
    what is kept of them is what December kept, which carries December's text hash and, in a
    legacy collection, no `embed_hash`.
    """
    pages = {article.page_id: article for article in _new_articles()}
    beta = _sections("Beta", "lead", "History", "Geography", "Economy")
    beta["Geography"] = _para("Beta Geography, revised")
    beta["History"] = _para("Beta History, rewritten in January")
    pages[2] = make_article(2, "Beta", beta, revision_id=23)
    epsilon = _sections("Epsilon", "lead", "History", "Geography")
    epsilon["Geography"] = _para("Epsilon Geography, rewritten in January")
    pages[5] = make_article(5, "Epsilon", epsilon, is_disambiguation=True, revision_id=53)
    return sorted(pages.values(), key=lambda article: article.page_id)


@pytest.mark.contract
def test_catch_up_next_month_still_keeps_the_legacy_points_the_last_one_kept(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, legacy=True)
    _run(world, window_pages=2)
    december = _dump(world.client, _COLLECTION)
    third = _third_month_articles()
    write_store(world.config, third, make_snapshot("2027-01-01"))
    embedder = _Embedder()
    report = _run(world, embedder, tag="20270101", window_pages=2)
    # December's kept points have December's text hash and no `embed_hash`; January's old article
    # is December's, so their text is known and only the two rewritten passages are embedded.
    assert report.listed == {**dict.fromkeys(_LISTED, 0), "changed": 2}
    assert sorted(embedder.texts) == sorted(_texts_to_embed(world.new, third))
    assert len(embedder.texts) == 2
    unhashed = _assert_full_run(world, tmp_path, new=third, date="2027-01-01", legacy=True)
    # Page 2's lead and Economy, and page 5's lead and History, kept twice, are legacy still, with
    # the vectors October gave them (page 2's Geography was embedded in December).
    kept = {passage_point_id(2, n) for n in (0, 3)} | {passage_point_id(5, n) for n in (0, 1)}
    assert kept <= unhashed
    january = _dump(world.client, _COLLECTION)
    assert all(
        vector == before
        for (point_id, _, vector), (_, _, before) in zip(january, december, strict=True)
        if point_id in kept
    )


@pytest.mark.contract
@pytest.mark.parametrize("step", ["set-payload", "checkpoint"])
def test_catch_up_resumed_after_keep_updates_reached_legacy_points_embeds_none_of_them_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    world = _world(tmp_path, legacy=True)
    chaos = _Chaos(world.client)
    with monkeypatch.context() as patched:
        if step == "checkpoint":
            _kill_before_state_write(patched, 2)  # the first window ([2, 3]) is written whole
        else:
            chaos.kill_after = ("batch_update_points", 1)  # and here its deletes are not
        with pytest.raises(_KilledError):
            _run(world, client=chaos, window_pages=2)
    assert _state(world)["catchup_last_page_id"] == -1
    # Page 2's kept points already carry the target's text hash and still no `embed_hash`.
    edited = passage_point_id(2, 2)
    kept = [payload for point_id, payload, _ in _page_points(world, 2) if point_id != edited]
    assert {payload["text_hash"] for payload in kept} == {world.new[1].text_hash}
    assert all("embed_hash" not in payload for payload in kept)
    embedder = _Embedder()
    _run(world, embedder, window_pages=2)
    # The first window is built again, from what Qdrant holds: its kept points are recognised by
    # the target's text hash, so nothing of pages 2 and 3 is embedded again, and everything later
    # is embedded as it would have been.
    later_old = [article for article in world.old if article.page_id >= 4]
    later_new = [article for article in world.new if article.page_id >= 4]
    assert sorted(embedder.texts) == sorted(_texts_to_embed(later_old, later_new))
    unhashed = _assert_full_run(world, tmp_path, legacy=True)
    assert unhashed == _unchanged_ids(world.old, world.new)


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
    _assert_full_run(world, tmp_path, new=new, legacy=legacy)


@pytest.mark.contract
def test_catch_up_windows_close_at_the_vector_cap_and_leave_unused_pages_for_the_next(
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
    # block's other pages were prepared with the first window's and wait for the next.
    assert sizes == [2, 6, 2]
    _assert_full_run(world, tmp_path)


def _spy_windows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Record `(pages, vectors)` of every window built: texts to embed plus moves."""
    windows: list[tuple[int, int]] = []
    real = catchup._Commits.add

    def spy(self: Any, window: Any) -> None:
        windows.append((window.pages, len(window.embed_ids) + len(window.moves)))
        real(self, window)

    monkeypatch.setattr(catchup._Commits, "add", spy)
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
def test_catch_up_pages_left_for_the_next_window_are_read_from_qdrant_once(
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
    # Blocks of three pages ([2, 3, 4], [5, 6, 8], [9, 10]) and windows that close at four vectors
    # (the cap of the test above), so a window ends inside a block: the pages it leaves are
    # prepared already, with the points read for them, and so are the added pages, which have none.
    _run(world, window_pages=100, window_vectors=4, scroll_pages=3)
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


# -- the engine: pages prepared by several builders ----------------------------------------------
#
# The pages of the list are prepared (articles, scroll, `reconcile`) by several threads, ahead of
# the window being built (`catchup._ReadAhead`), on a world of ninety-eight pages with about forty
# listed (`_wide_world`): enough blocks to keep four builders busy. What is qualified is that
# nothing the engine writes depends on how many there are: the windows, their operations, the
# texts embedded and the end state are those of one builder, and of a model that packs the pages
# one at a time; the commits stay in window order when a later block is ready first; the first
# failure in list order is the one raised, from a builder or from a commit, and either leaves no
# thread running and writes nothing after it; the pages prepared ahead never pass their bound and
# reach it, and the builders really run at the same time; a crash, a resume and a repair go as
# with one.


def _wide_old() -> list[Article]:
    """October with seventy-six more fillers than `_old_articles`: ninety-eight pages."""
    fillers = (
        make_article(page, f"Filler{page}", _sections(f"Filler{page}", "lead", "History"))
        for page in range(25, 101)
    )
    return [*_old_articles(), *fillers]


def _wide_new() -> list[Article]:
    """December: `_new_articles`' changes, and one more on a spread of the fillers (11 to 100).

    A filler is removed (page % 17 == 3), else has its History edited (% 7 == 0), else is renamed
    (% 11 == 1), else becomes a disambiguation page (% 13 == 2); the rest are as in October. That
    is about forty listed pages in all, under the valve's 40% of ninety-eight.
    """
    pages = {article.page_id: article for article in _new_articles()}
    pages.update({article.page_id: article for article in _wide_old() if article.page_id > 24})
    for page in range(11, 101):
        sections = _sections(f"Filler{page}", "lead", "History")
        revision = page * 10 + 2
        if page % 17 == 3:
            del pages[page]
        elif page % 7 == 0:
            edited = {**sections, "History": _para(f"Filler{page} History, revised")}
            pages[page] = make_article(page, f"Filler{page}", edited, revision_id=revision)
        elif page % 11 == 1:
            pages[page] = make_article(
                page, f"Filler{page} renamed", sections, revision_id=revision
            )
        elif page % 13 == 2:
            pages[page] = make_article(
                page, f"Filler{page}", sections, is_disambiguation=True, revision_id=revision
            )
    return sorted(pages.values(), key=lambda article: article.page_id)


def _wide_world(root: Path, *, legacy: bool = False) -> _World:
    """A world of `_wide_old` and `_wide_new`, seeded as the live collection is, or not."""
    return _world(root, old=_wide_old(), new=_wide_new(), legacy=legacy)


def _window_signature(window: catchup._Window) -> tuple[Any, ...]:
    """Everything a window is going to write, as the commits receive it: moves' vectors included."""
    return (
        window.last_page_id,
        window.pages,
        window.delta,
        list(window.keep_groups.items()),
        list(window.moves),
        list(window.embed_ids),
        list(window.embed_payloads),
        list(window.deletes),
    )


@dataclass
class _Built:
    """What a run built, as `_record_build` saw it."""

    #: Every window, in the order the commits received them (`_window_signature`).
    windows: list[tuple[Any, ...]] = field(default_factory=list)
    #: The texts of every window's embedding requests, in the same order.
    texts: list[list[str]] = field(default_factory=list)
    #: Each page's operations, as `reconcile` returned them, by page id.
    ops: dict[int, PageOps] = field(default_factory=dict)


def _record_build(patched: pytest.MonkeyPatch) -> _Built:
    """Record the windows, the texts and the pages' operations of the runs that follow."""
    built = _Built()
    real_add = catchup._Commits.add
    real_requests = catchup._start_requests
    real_reconcile = catchup.reconcile

    def add(self: Any, window: Any) -> None:
        built.windows.append(_window_signature(window))
        real_add(self, window)

    def requests(texts: Any, *args: Any) -> Any:
        built.texts.append(list(texts))
        return real_requests(texts, *args)

    def recording_reconcile(page_id: int, target: Any, old: Any, held: Any) -> PageOps:
        ops = real_reconcile(page_id, target, old, held)
        built.ops[page_id] = ops
        return ops

    patched.setattr(catchup._Commits, "add", add)
    patched.setattr(catchup, "_start_requests", requests)
    patched.setattr(catchup, "reconcile", recording_reconcile)
    return built


def _record_checkpoints(patched: pytest.MonkeyPatch) -> list[int]:
    """The checkpoints the apply writes, in the order they were written."""
    real = catchup._write_state
    checkpoints: list[int] = []

    def write(path: Path, state: Any) -> None:
        if state.catchup_phase == "apply" and state.catchup_last_page_id >= 0:
            checkpoints.append(state.catchup_last_page_id)
        real(path, state)

    patched.setattr(catchup, "_write_state", write)
    return checkpoints


def _serial_windows(
    ops: dict[int, PageOps], window_pages: int, window_vectors: int
) -> list[tuple[int, int]]:
    """`(last page, pages)` of the windows that packing the pages one at a time, in order, closes.

    A model, apart from the engine: a window closes after the page that brings it to
    `window_pages` pages or `window_vectors` vectors (embeds and moves), and the rest is left for
    the next.
    """
    windows: list[tuple[int, int]] = []
    pages: list[int] = []
    vectors = 0
    for page_id in sorted(ops):
        pages.append(page_id)
        vectors += len(ops[page_id].embeds) + len(ops[page_id].moves)
        if len(pages) == window_pages or vectors >= window_vectors:
            windows.append((pages[-1], len(pages)))
            pages, vectors = [], 0
    if pages:
        windows.append((pages[-1], len(pages)))
    return windows


def _run_recorded(
    root: Path, *, legacy: bool, **options: Any
) -> tuple[_World, CatchUpReport, _Built]:
    """A catch-up over a wide world with its windows and operations recorded."""
    world = _wide_world(root, legacy=legacy)
    with pytest.MonkeyPatch.context() as patched:
        built = _record_build(patched)
        report = _run(world, **options)
    return world, report, built


def _builders_left() -> list[str]:
    """The names of the builder threads that are still alive."""
    return [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith(catchup._BUILD_THREAD_PREFIX)
    ]


#: How the pages are cut into blocks and windows: the page cap, the vector cap, the block size.
_PACKINGS = pytest.mark.parametrize(
    ("window_pages", "window_vectors", "scroll_pages"),
    [(1, 1_000, 1), (3, 1_000, 2), (1_000, 4, 3), (5, 6, 7), (1_000, 1_000, 64)],
    ids=["a-page-a-window", "page-cap", "vector-cap-inside-a-block", "both-caps", "one-block"],
)


@pytest.mark.contract
@_SEEDS
@_PACKINGS
def test_catch_up_windows_are_the_same_with_one_builder_as_with_four(
    tmp_path: Path, legacy: bool, window_pages: int, window_vectors: int, scroll_pages: int
) -> None:
    options = {
        "window_pages": window_pages,
        "window_vectors": window_vectors,
        "scroll_pages": scroll_pages,
    }
    world_one, report_one, one = _run_recorded(
        tmp_path / "one", legacy=legacy, builders=1, **options
    )
    world_many, report_many, many = _run_recorded(
        tmp_path / "many", legacy=legacy, builders=4, **options
    )
    assert many.windows == one.windows
    assert many.texts == one.texts
    assert replace(report_many, seconds=0.0) == replace(report_one, seconds=0.0)
    # The same writes leave the same points...
    _assert_same_points(_dump(world_many.client, _COLLECTION), _dump(world_one.client, _COLLECTION))
    # ...which are a full run's, and the windows are what a model packing one page at a time cuts.
    _assert_full_run(world_many, tmp_path / "many", legacy=legacy)
    assert many.ops == one.ops
    assert len(many.ops) > 30
    assert [(window[0], window[1]) for window in many.windows] == _serial_windows(
        many.ops, window_pages, window_vectors
    )


def _slow_block(patched: pytest.MonkeyPatch, *, first_page: int, later: int) -> list[int]:
    """Make the block that starts at `first_page` finish only after `later` other blocks have.

    Returns the first page of each block, in the order the blocks finished (it fills as the run
    goes). The slow block's thread waits for the others, which need other threads to do it.
    """
    real = catchup._prepare_block
    finished: list[int] = []
    others_done = 0
    lock = threading.Lock()
    enough = threading.Event()

    def prepare(ctx: Any, entries: Any) -> Any:
        nonlocal others_done
        slow = entries[0].page_id == first_page
        if slow:
            assert enough.wait(timeout=30), "the blocks after the slow one were never prepared"
        try:
            return real(ctx, entries)
        finally:
            with lock:
                finished.append(entries[0].page_id)
                if not slow:
                    others_done += 1
                    if others_done >= later:
                        enough.set()

    patched.setattr(catchup, "_prepare_block", prepare)
    return finished


@pytest.mark.contract
@_SEEDS
def test_catch_up_commits_stay_in_window_order_though_a_later_block_is_ready_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    world = _wide_world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    built = _record_build(monkeypatch)
    checkpoints = _record_checkpoints(monkeypatch)
    # The first block (pages 2 and 3) is the last of the first four to be ready.
    finished = _slow_block(monkeypatch, first_page=2, later=3)
    _run(world, client=chaos, window_pages=2, scroll_pages=2, builders=4)
    assert finished.index(2) >= 3
    # Windows of two listed pages, whichever block was ready first: every write names the pages of
    # one window, and none comes after a write of a later one.
    window_of = {page: position // 2 for position, page in enumerate(sorted(built.ops))}
    order = [window_of[page] for _, pages in chaos.writes for page in sorted(pages)]
    assert order == sorted(order)
    assert len(set(order)) > 10
    # And the checkpoints are the windows' last pages, one after another.
    assert checkpoints == [window[0] for window in built.windows]
    assert checkpoints == sorted(checkpoints)
    _assert_full_run(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@_SEEDS
def test_catch_up_page_that_fails_to_prepare_stops_the_run_with_the_checkpoint_before_its_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    world = _wide_world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    options = {"window_pages": 2, "windows_queued": 1, "scroll_pages": 2, "builders": 4}
    real = catchup._reconcile_entry

    def reconcile_entry(ctx: Any, entry: Any, held: Any) -> Any:
        if entry.page_id == 28:  # an edited filler, in the eighth of the blocks of two pages
            msg = "page 28 is not as the change list recorded it"
            raise EmbedRefused(msg)
        return real(ctx, entry, held)

    with monkeypatch.context() as patched:
        built = _record_build(patched)
        patched.setattr(catchup, "_reconcile_entry", reconcile_entry)
        with pytest.raises(EmbedRefused, match=r"page 28 is not as the change list recorded it"):
            _run(world, client=chaos, **options)
    # One window is written whole before the next is built (`windows_queued` is 1), so the
    # windows before the failing page's are written and its own was never built: the pages before
    # it, two to a window, and the last of them that closes a window is the checkpoint.
    before = sorted(page for page in built.ops if page < 28)
    closed = before[: len(before) // 2 * 2]
    assert len(closed) >= 10
    pending = _state(world)
    assert (pending["catchup_phase"], pending["applied_snapshot"]) == ("apply", _OLD_TAG)
    assert pending["catchup_last_page_id"] == closed[-1]
    assert all(page <= closed[-1] for _, pages in chaos.writes for page in pages)
    assert _builders_left() == []
    _run(world, **options)
    _assert_full_run(world, tmp_path, legacy=legacy)


@pytest.mark.contract
def test_catch_up_the_first_failure_in_list_order_is_the_one_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _wide_world(tmp_path)
    real = catchup._reconcile_entry
    later_failed = threading.Event()

    def reconcile_entry(ctx: Any, entry: Any, held: Any) -> Any:
        if entry.page_id == 28:
            later_failed.set()
            msg = "page 28 is not as the change list recorded it"
            raise EmbedRefused(msg)
        if entry.page_id == 14:
            # The earlier page fails after the later one has, in another thread.
            assert later_failed.wait(timeout=30), "the later page was never prepared"
            msg = "page 14 is not as the change list recorded it"
            raise EmbedRefused(msg)
        return real(ctx, entry, held)

    monkeypatch.setattr(catchup, "_reconcile_entry", reconcile_entry)
    with pytest.raises(EmbedRefused, match=r"page 14 is not as the change list recorded it"):
        _run(world, window_pages=2, scroll_pages=2, builders=4)
    assert _builders_left() == []


class _FailsOnceABuilderIsBusy(_Chaos):
    """A client whose upserts wait until a builder thread is in the middle of a block."""

    def __init__(self, client: QdrantClient, busy: threading.Event) -> None:
        """Wrap `client`; `busy` is set by the test when a builder is in a block."""
        super().__init__(client)
        self._busy = busy

    def upsert(self, collection_name: str, points: list[Any], **kwargs: Any) -> Any:
        """Wait for a busy builder, then upsert as `_Chaos` does."""
        assert self._busy.wait(timeout=30), "no builder was ever busy"
        return super().upsert(collection_name, points, **kwargs)


@pytest.mark.contract
def test_catch_up_failed_commit_stops_the_builders_and_none_starts_a_block_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _wide_world(tmp_path)
    busy = threading.Event()
    release = threading.Event()
    started: list[int] = []
    real_prepare = catchup._prepare_block
    real_abort = catchup._Commits.abort

    def prepare(ctx: Any, entries: Any) -> Any:
        started.append(entries[0].page_id)
        if entries[0].page_id > 10:  # after the first four blocks: [2, 3], [4, 5], [6, 8], [9, 10]
            busy.set()
            assert release.wait(timeout=30), "the builders were never let go"
        return real_prepare(ctx, entries)

    async def abort(self: Any) -> None:
        # The run has failed and told the builders to stop; only now may the ones waiting go on.
        release.set()
        await real_abort(self)

    chaos = _FailsOnceABuilderIsBusy(world.client, busy)
    chaos.fail_at = ("upsert", 2)  # the second window's, with every thread of the pool taken
    monkeypatch.setattr(catchup, "_prepare_block", prepare)
    monkeypatch.setattr(catchup._Commits, "abort", abort)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2, windows_queued=1, scroll_pages=2, builders=4)
    assert _state(world)["catchup_last_page_id"] == 3
    assert chaos.calls["upsert"] == 2
    # Eight blocks are cut at the start, and as many more as the windows consumed: two. The first
    # four ran; those that went on to wait for the failure were let go, and the others, queued
    # behind them, were cancelled and never started.
    assert 5 <= len(started) <= 8
    assert _builders_left() == []


@pytest.mark.contract
def test_catch_up_builders_prepare_blocks_at_the_same_time_and_never_more_than_their_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _wide_world(tmp_path)
    builders = 3
    meeting = threading.Barrier(builders, timeout=30)
    real = catchup._prepare_block
    lock = threading.Lock()
    entered = active = peak = 0

    def prepare(ctx: Any, entries: Any) -> Any:
        nonlocal entered, active, peak
        with lock:
            entered += 1
            first = entered <= builders
            active += 1
            peak = max(peak, active)
        try:
            if first:
                # The first blocks wait for each other: a pool that ran them one at a time would
                # never get all three here, and the barrier would break.
                meeting.wait()
            return real(ctx, entries)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(catchup, "_prepare_block", prepare)
    _run(world, window_pages=2, scroll_pages=2, builders=builders)
    assert peak == builders
    assert _builders_left() == []
    _assert_full_run(world, tmp_path)


def _cancel_mid_apply(
    world: _World, patched: pytest.MonkeyPatch, *, twice: bool
) -> SimpleNamespace:
    """Cancel a catch-up while the loop waits for the first block, which a builder holds.

    The first block's thread waits for the test to let it go, and the test does so from the event
    loop, once the cancelled run is joining its builders: a run that stopped the loop to wait for
    the builder would never let the test get to it, and the thread would give up (`late`). With
    `twice`, the run is cancelled again while it aborts its commits, and must still join.

    Returns:
        `late`: blocks that gave up waiting for the loop; `closed_with`: the builders alive each
        time a store was closed; `joined`: runs of `_ReadAhead.join` that completed; `cancelled`:
        the run ended cancelled.
    """
    busy = threading.Event()
    release = threading.Event()
    joining = threading.Event()
    seen = SimpleNamespace(late=0, closed_with=[], joined=0, cancelled=False)
    real_prepare = catchup._prepare_block
    real_close = ArticleStore.close
    real_join = catchup._ReadAhead.join
    real_shutdown = ThreadPoolExecutor.shutdown

    def prepare(ctx: Any, entries: Any) -> Any:
        if entries[0].page_id == 2:
            busy.set()
            if not release.wait(timeout=30):
                seen.late += 1
        return real_prepare(ctx, entries)

    def close(self: Any) -> None:
        seen.closed_with.append(_builders_left())
        real_close(self)

    async def join(self: Any) -> None:
        await real_join(self)
        seen.joined += 1

    def shutdown(self: Any, wait: bool = True, *, cancel_futures: bool = False) -> None:
        if wait:
            joining.set()  # a pool is being joined: the builders are what the run waits for
        real_shutdown(self, wait=wait, cancel_futures=cancel_futures)

    patched.setattr(catchup, "_prepare_block", prepare)
    patched.setattr(ArticleStore, "close", close)
    patched.setattr(catchup._ReadAhead, "join", join)
    patched.setattr(ThreadPoolExecutor, "shutdown", shutdown)

    async def main() -> None:
        in_abort = asyncio.Event()
        never = asyncio.Event()

        async def abort(self: Any) -> None:
            in_abort.set()
            await never.wait()

        if twice:
            patched.setattr(catchup._Commits, "abort", abort)
        store = open_store_for_snapshot(world.config, _NEW_TAG)
        task = asyncio.create_task(
            run_catch_up(
                world.config,
                _Chaos(world.client),
                store,
                _Embedder(),
                window_pages=2,
                scroll_pages=2,
                builders=4,
                sleep=world.sleeps,
            )
        )
        assert await asyncio.to_thread(busy.wait, 30), "no builder was ever in the first block"
        joining.clear()  # the plan's scan of the stores joined a pool of its own
        task.cancel()
        if twice:
            await in_abort.wait()
            task.cancel()
        try:
            # Not before the run is joining its builders, which wait for this very loop to go on.
            assert await asyncio.to_thread(joining.wait, 30), "the run never joined its builders"
        finally:
            release.set()
        await asyncio.gather(task, return_exceptions=True)
        seen.cancelled = task.cancelled()
        store.close()

    asyncio.run(main())
    return seen


@pytest.mark.contract
@pytest.mark.parametrize("twice", [False, True], ids=["cancelled", "cancelled-again-in-the-abort"])
def test_catch_up_cancelled_run_joins_its_builders_before_its_stores_are_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, twice: bool
) -> None:
    world = _wide_world(tmp_path, legacy=True)
    with monkeypatch.context() as patched:
        seen = _cancel_mid_apply(world, patched, twice=twice)
    assert seen.cancelled
    # The loop was free while a builder was still in a scroll, and the builders were joined, even
    # when the abort itself was cancelled, before either store was closed.
    assert seen.late == 0
    assert seen.joined == 1
    assert _builders_left() == []
    assert len(seen.closed_with) >= 2  # the run's store of the old snapshot, and the test's own
    assert all(alive == [] for alive in seen.closed_with)
    # Nothing was written for the page that was held, and the next run goes on from the start.
    assert _state(world)["catchup_last_page_id"] == -1
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path, new=world.new, legacy=True)


@pytest.mark.contract
def test_catch_up_damaged_change_list_far_ahead_refuses_with_no_builder_left(
    tmp_path: Path,
) -> None:
    world = _wide_world(tmp_path, legacy=True)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 1)
    options = {"window_pages": 2, "scroll_pages": 2, "builders": 4}
    with pytest.raises(_KilledError):
        _run(world, client=chaos, **options)
    [path] = _lists(world)
    original = path.read_text(encoding="utf-8")
    lines = original.splitlines()
    # A line thirty pages in, with the builders reading the blocks before it: the list is met
    # ahead of the pages whose preparation is awaited, and is refused, the same either way.
    path.write_text("\n".join([*lines[:30], "not a line", *lines[31:]]) + "\n", encoding="utf-8")
    refused = _Chaos(world.client)
    with pytest.raises(EmbedRefused, match=r"is damaged; run `embed --full`"):
        _run(world, client=refused, **options)
    assert _builders_left() == []
    assert _state(world)["applied_snapshot"] == _OLD_TAG
    path.write_text(original, encoding="utf-8")
    _run(world, **options)
    _assert_full_run(world, tmp_path, legacy=True)


@pytest.mark.contract
def test_catch_up_pages_prepared_ahead_never_pass_their_bound_and_reach_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _wide_world(tmp_path)
    builders, scroll_pages = 2, 2
    # Four blocks cut and not yet taken, and the pages of the one taken that no window has packed.
    bound = (builders * catchup._BLOCKS_PER_BUILDER + 1) * scroll_pages
    instances: list[Any] = []
    prepared: list[int] = []
    real_init = catchup._ReadAhead.__init__
    real_add = catchup._Window.add

    def init(self: Any, ctx: Any, entries: Any) -> None:
        real_init(self, ctx, entries)
        instances.append(self)

    def add(self: Any, entry: Any, ops: Any) -> None:
        # The page being packed has just left the queue of ready ones.
        read_ahead = instances[-1]
        prepared.append(len(read_ahead._blocks) * scroll_pages + len(read_ahead._ready) + 1)
        real_add(self, entry, ops)

    monkeypatch.setattr(catchup._ReadAhead, "__init__", init)
    monkeypatch.setattr(catchup._Window, "add", add)
    _run(world, window_pages=3, scroll_pages=scroll_pages, builders=builders)
    assert len(prepared) > 30
    assert max(prepared) == bound == 10
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize(
    ("step", "nth"),
    [("upsert", 2), ("upsert", 5), ("batch_update_points", 3), ("delete", 1)],
    ids=["early-upsert", "late-upsert", "set-payload", "delete"],
)
def test_catch_up_killed_with_four_builders_and_resumed_equals_a_full_run(
    tmp_path: Path, legacy: bool, step: str, nth: int
) -> None:
    world = _wide_world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    chaos.kill_after = (step, nth)
    options = {"window_pages": 3, "scroll_pages": 2, "builders": 4}
    with pytest.raises(_KilledError):
        _run(world, client=chaos, **options)
    pending = _state(world)
    assert (pending["catchup_phase"], pending["applied_snapshot"]) == ("apply", _OLD_TAG)
    assert _builders_left() == []
    # From the checkpoint, the pages after it are prepared again and the window that was cut short
    # is written whole.
    report = _run(world, **options)
    assert report.mode == "catch_up"
    assert _lists(world) == []
    _assert_full_run(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@_SEEDS
def test_catch_up_repair_with_four_builders_prepares_the_pages_again_and_embeds_nothing_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    world = _wide_world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    # A passage of each of four pages, far apart in the list: their upserts are lost, and only a
    # look at the points, in verify, finds them. Verify reads the listed pages in blocks of
    # `window_pages`, here all of them in one, so the repair is one more run of the windows over
    # those four pages, a block of its own each, with the checkpoint left alone.
    lost = {passage_point_id(2, 2), passage_point_id(4, 1), passage_point_id(14, 1)}
    lost.add(passage_point_id(21, 1))
    chaos.lose = lost
    chaos.lose_limit = len(lost)
    runs: list[bool] = []
    real_run_windows = catchup._run_windows

    async def run_windows(ctx: Any, entries: Any, *, advance: bool) -> None:
        runs.append(advance)
        await real_run_windows(ctx, entries, advance=advance)

    monkeypatch.setattr(catchup, "_run_windows", run_windows)
    embedder = _Embedder()
    _run(
        world,
        embedder,
        client=chaos,
        window_pages=1_000,
        window_vectors=8,
        scroll_pages=1,
        builders=4,
    )
    assert chaos.lost == len(lost)
    assert runs == [True, False]  # the apply, and the repair that leaves the checkpoint alone
    # The four passages were embedded in the apply, and again in the repair; nothing else was.
    twice = [text for text, count in Counter(embedder.texts).items() if count == 2]
    assert len(twice) == len(lost)
    assert _builders_left() == []
    _assert_full_run(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@pytest.mark.parametrize("option", ["builders", "scroll_pages"])
def test_catch_up_a_number_of_builders_or_a_block_size_below_one_is_refused(
    tmp_path: Path, option: str
) -> None:
    world = _world(tmp_path)
    with pytest.raises(ValueError, match=r"must be positive"):
        _run(world, **{option: 0})
    assert _lists(world) == []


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
    _assert_full_run(world, tmp_path, legacy=legacy)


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
    _assert_full_run(world, tmp_path, legacy=legacy)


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
    _assert_full_run(world, tmp_path, legacy=True)
    # Next month page 4 changes one section; the catch-up December to January reuses the rest.
    january = _january_articles()
    write_store(world.config, january, make_snapshot("2027-01-01"))
    _run(world, tag="20270101", window_pages=2)
    _assert_full_run(world, tmp_path, new=january, date="2027-01-01", legacy=True)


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
    _assert_full_run(world, tmp_path, legacy=legacy)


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
    _assert_full_run(world, tmp_path, legacy=legacy)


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
    _assert_full_run(world, tmp_path, legacy=legacy)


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
    _assert_full_run(world, tmp_path, legacy=legacy)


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
@_SEEDS
def test_catch_up_lost_upsert_on_a_renamed_page_is_found_by_its_revision_and_repaired(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    # Page 4 is renamed: its text hash does not change, so only the new revision gives away a
    # point that kept its old title's vector.
    chaos.lose = {passage_point_id(4, 1)}
    embedder = _Embedder()
    _run(world, embedder, client=chaos, window_pages=2)
    assert chaos.lost == 1
    assert len(embedder.texts) == len(_texts_to_embed(world.old, world.new)) + 1
    _assert_full_run(world, tmp_path, legacy=legacy)


def _renamed_without_a_new_revision() -> list[Article]:
    """December, except that page 4's rename left its revision as it was (Wikipedia does not)."""
    revision = _old_articles()[3].revision_id
    return [
        replace(article, revision_id=revision) if article.page_id == 4 else article
        for article in _new_articles()
    ]


@pytest.mark.contract
def test_catch_up_lost_upsert_on_a_renamed_page_that_kept_its_revision_is_found_by_the_hash(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, new=_renamed_without_a_new_revision(), legacy=True)
    chaos = _Chaos(world.client)
    # Nothing but the missing `embed_hash` tells the point that kept its old title's vector from
    # a rewritten one: its text hash, revision and flag are the target's.
    chaos.lose = {passage_point_id(4, 1)}
    embedder = _Embedder()
    _run(world, embedder, client=chaos, window_pages=2)
    assert chaos.lost == 1
    assert len(embedder.texts) == len(_texts_to_embed(world.old, world.new)) + 1
    _assert_full_run(world, tmp_path, legacy=True)


def _delta_renamed_in_case(revision_id: int) -> tuple[list[Article], list[Article]]:
    """October, and a December that renames page 4 from `Delta` to `DELTA`, text as it was.

    One of its sections is headed `Delta`, so `compose_indexed_text` leaves the title out of that
    passage, under either title: its embedding text does not change with the rename.
    """
    sections = {
        "": _para("Delta lead"),
        "Delta": _para("Delta body"),
        "History": _para("Delta History"),
    }
    others = [article for article in _old_articles() if article.page_id != 4]
    old = [*others, make_article(4, "Delta", sections, revision_id=41)]
    new = [*others, make_article(4, "DELTA", sections, revision_id=revision_id)]
    return (
        sorted(old, key=lambda article: article.page_id),
        sorted(new, key=lambda article: article.page_id),
    )


@pytest.mark.contract
@_SEEDS
def test_catch_up_case_only_rename_of_a_page_with_a_section_named_for_it_finishes(
    tmp_path: Path, legacy: bool
) -> None:
    old, new = _delta_renamed_in_case(42)
    world = _world(tmp_path, old=old, new=new, legacy=legacy)
    report = _run(world)
    # The titled section's point is kept and the two that carry the title are embedded again. On
    # a legacy collection the kept point was written without a hash, and verify wants one on every
    # point of a renamed page, so it is given one.
    assert report.listed == {**dict.fromkeys(_LISTED, 0), "renamed": 1}
    assert (report.embedded, report.kept) == (2, 1)
    page = {point_id: payload for point_id, payload, _ in _page_points(world, 4)}
    assert all("embed_hash" in payload for payload in page.values())
    assert page[passage_point_id(4, 1)]["revision_id"] == 42
    unhashed = _assert_full_run(world, tmp_path, legacy=legacy)
    assert all(point_id // PASSAGE_STRIDE != 4 for point_id in unhashed)


@pytest.mark.contract
def test_catch_up_lost_hash_update_on_a_case_renamed_page_without_a_new_revision_is_repaired(
    tmp_path: Path,
) -> None:
    old, new = _delta_renamed_in_case(41)
    world = _world(tmp_path, old=old, new=new, legacy=True)
    chaos = _Chaos(world.client)
    # The rename left the revision as it was, so the kept point's update is only its hash, and
    # nothing but that missing hash tells a point that lost it from one that was right.
    chaos.silence = {passage_point_id(4, 1)}
    _run(world, client=chaos)
    assert chaos.silenced == 1
    unhashed = _assert_full_run(world, tmp_path, legacy=True)
    assert all(point_id // PASSAGE_STRIDE != 4 for point_id in unhashed)


@pytest.mark.contract
@_SEEDS
def test_catch_up_lost_payload_update_on_a_flag_only_page_is_found_and_repaired(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    # Page 5 becomes a disambiguation page: nothing but the flag and the revision change. One
    # operation names its three points; the one that is lost is a point of it, not the operation.
    chaos.silence = {passage_point_id(5, 2)}
    _run(world, client=chaos, window_pages=2)
    assert chaos.silenced == 1
    _assert_full_run(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@_SEEDS
def test_catch_up_lost_payload_update_on_a_changed_page_is_found_and_repaired(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    chaos = _Chaos(world.client)
    # Page 2's Economy point keeps the old text hash and revision: a kept point that was not
    # updated, among three that were, in one operation.
    chaos.silence = {passage_point_id(2, 3)}
    embedder = _Embedder()
    _run(world, embedder, client=chaos, window_pages=2)
    assert chaos.silenced == 1
    # The repair only writes the keys again; it embeds nothing the first pass did not.
    assert sorted(embedder.texts) == sorted(_texts_to_embed(world.old, world.new))
    _assert_full_run(world, tmp_path, legacy=legacy)


# What verify (`_residue`) accepts and what it finds, on a collection a catch-up just finished, with
# nothing but payloads read. A kept legacy point has no `embed_hash`, and must not be a finding.


def _entry(world: _World, page_id: int, kind: str) -> catchup._Entry:
    """The change-list entry the plan writes for a page of the new store."""
    article = next(article for article in world.new if article.page_id == page_id)
    return catchup._Entry(
        page_id, kind, article.text_hash, article.revision_id, article.is_disambiguation
    )


def _findings(world: _World, *entries: catchup._Entry) -> list[int]:
    """The pages verify's payload read finds wrong among these entries."""
    ctx = SimpleNamespace(client=world.client, name=_COLLECTION)
    return [entry.page_id for entry in catchup._residue(ctx, entries)]  # type: ignore[arg-type]


@pytest.mark.contract
def test_verify_accepts_the_legacy_points_a_catch_up_kept(tmp_path: Path) -> None:
    world = _world(tmp_path, legacy=True)
    _run(world, window_pages=2)
    assert any("embed_hash" not in payload for _, payload, _ in _page_points(world, 2))
    entries = [
        _entry(world, 2, "changed"),
        _entry(world, 3, "changed"),
        _entry(world, 5, "disambiguation"),
        _entry(world, 8, "changed"),
    ]
    assert _findings(world, *entries) == []


@pytest.mark.contract
@pytest.mark.parametrize(
    ("page", "kind", "chunk", "stale"),
    [
        (2, "changed", 0, {"text_hash": 12345}),
        (2, "changed", 0, {"revision_id": 1}),
        (5, "disambiguation", 1, {"disambiguation": False}),
        (5, "disambiguation", 1, {"revision_id": 1}),
    ],
    ids=["old-text-hash", "old-revision", "old-flag", "old-flag-page-revision"],
)
def test_verify_finds_a_legacy_point_that_lost_its_keep_update(
    tmp_path: Path, page: int, kind: str, chunk: int, stale: dict[str, Any]
) -> None:
    world = _world(tmp_path, legacy=True)
    _run(world, window_pages=2)
    # The point as it was before its update, as a power cut would leave it; it has no hash either.
    world.client.set_payload(_COLLECTION, payload=stale, points=[passage_point_id(page, chunk)])
    assert _findings(world, _entry(world, page, kind)) == [page]


@pytest.mark.contract
def test_verify_finds_a_legacy_point_that_was_to_be_overwritten_on_a_changed_page(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, legacy=True)
    october = _page_points(world, 2)
    _run(world, window_pages=2)
    # Page 2's edited passage was embedded again; its upsert is lost, and the legacy point of
    # October (the old text hash, no embed hash) is what is left.
    _power_cut(world, [point for point in october if point[0] == passage_point_id(2, 2)])
    assert _findings(world, _entry(world, 2, "changed")) == [2]


@pytest.mark.contract
def test_verify_finds_a_legacy_point_on_a_renamed_page_though_all_else_is_the_targets(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path, new=_renamed_without_a_new_revision(), legacy=True)
    october = _page_points(world, 4)
    _run(world, window_pages=2)
    _power_cut(world, [point for point in october if point[0] == passage_point_id(4, 1)])
    [(_, payload, _)] = [
        point for point in _page_points(world, 4) if point[0] == passage_point_id(4, 1)
    ]
    # A rename does not touch the text hash, and here not the revision: the point is the
    # target's in everything verify reads but the hash a rewritten point of a renamed page has.
    article = next(article for article in world.new if article.page_id == 4)
    assert payload["text_hash"] == article.text_hash
    assert payload["revision_id"] == article.revision_id
    assert "embed_hash" not in payload
    assert _findings(world, _entry(world, 4, "renamed")) == [4]
    # The same point on a page that was not renamed is no finding: a kept legacy point is such.
    assert _findings(world, _entry(world, 4, "changed")) == []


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
    _assert_full_run(world, tmp_path, new=second, date="2027-01-01", legacy=legacy)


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
    # ...and the second target, which is October's text for it, puts October's points back (the
    # one passage it had to write again gains an `embed_hash`, which October's did not have).
    _assert_same_points(
        _without_embed_hash(_page_points(world, 2)), _without_embed_hash(october)
    )
    _assert_full_run(
        world, tmp_path, new=_second_target(drop_kappa=False), date="2027-01-01", legacy=legacy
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
        _assert_full_run(world, tmp_path, new=second, date="2027-01-01", legacy=legacy)
    else:
        # The keyword index went back to the first target: its catch-up resumes, and the stray goes.
        _run(world, window_pages=2)
        _assert_full_run(world, tmp_path, legacy=legacy)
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
    _assert_full_run(world, tmp_path, new=second, date="2027-01-01", legacy=legacy)


@pytest.mark.contract
@_SEEDS
def test_catch_up_back_to_the_applied_snapshot_while_pending_restores_it(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    # A point of a legacy collection that was kept for December and is embedded again for October
    # (its December text hash is not October's, so nothing says what its vector is) gains an
    # `embed_hash` that October's did not have, so a legacy October is compared without it; a
    # hashed one is compared whole.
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
    # The way out is the repair, looked at first and then run, and the full run behind it.
    assert "embed --repair --dry-run" in str(refused.value)
    assert "then `embed --repair` to fix it" in str(refused.value)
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


# -- after the run: nothing to wait for ----------------------------------------------------------


@pytest.mark.unit
def test_catchup_module_no_longer_has_a_wait_for_green() -> None:
    # Readiness is serving's decision (`serving._unindexed_points`), not a wait inside the embed
    # unit; a wait that held the build lock and the memory borrowed for Qdrant is what D17 removed.
    assert not hasattr(catchup, "wait_for_green")
    assert "wait_for_green" not in catchup.__all__
    assert not [name for name in vars(catchup) if name.startswith("GREEN_")]


# -- the repair: what a page's operations say ----------------------------------------------------


@pytest.mark.unit
def test_reconcile_passages_counts_the_targets_passages_and_is_zero_for_a_removed_page() -> None:
    for article in (*_old_articles(), *_new_articles()):
        assert reconcile(article.page_id, article, None, []).passages == len(
            embeddable_passages(article)[0]
        )
    assert reconcile(_PAGE, None, _page(), _Collection.full_run(_page()).held()).passages == 0


@pytest.mark.unit
def test_reconcile_passages_is_not_part_of_what_two_page_operations_are_compared_by() -> None:
    assert PageOps((), (), (), (), 0, 5) == PageOps((), (), (), (), 0, 7)


@pytest.mark.unit
def test_reconcile_the_same_article_as_target_and_old_has_a_delta_of_zero() -> None:
    article = _page()
    held = _Collection.full_run(article).held()
    ops = reconcile(_PAGE, article, article, held)
    assert (ops.delta, ops.passages, ops.needs_work) == (0, 5, False)


@pytest.mark.unit
@pytest.mark.parametrize(
    "ops",
    [
        PageOps((KeepGroup({"revision_id": 2}, (1,)),), (), (), (), 0),
        PageOps((), ((1, 2, {}),), (), (), 0),
        PageOps((), (), ((2, "text", {}),), (), 0),
        PageOps((), (), (), (3,), 0),
    ],
    ids=["keep", "move", "embed", "delete"],
)
def test_page_operations_with_any_write_need_work(ops: PageOps) -> None:
    assert ops.needs_work is True


@pytest.mark.unit
def test_page_operations_without_a_write_need_no_work() -> None:
    assert PageOps((), (), (), (), 3, 5).needs_work is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("store_articles", "state_articles", "refused"),
    [
        (1000, 1000, False),
        (1010, 1000, False),  # exactly the tolerance: one percent
        (990, 1000, False),
        (1011, 1000, True),
        (989, 1000, True),
        (0, 1000, True),
        (5, 0, False),  # a state that never recorded its size has nothing to compare with
        (0, 0, True),  # but an empty store is never a store to sweep against
    ],
)
def test_repair_store_size_is_checked_against_the_articles_the_run_completed_over(
    store_articles: int, state_articles: int, refused: bool
) -> None:
    store: Any = SimpleNamespace(count=lambda: store_articles)
    state: Any = SimpleNamespace(applied_snapshot=_OLD_TAG, articles=state_articles)
    if refused:
        with pytest.raises(EmbedRefused, match=r"article store of snapshot 20261001"):
            catchup._check_store(_COLLECTION, store, state)
    else:
        catchup._check_store(_COLLECTION, store, state)


# -- the repair: the sweep over a collection that a full run just wrote --------------------------

#: The October world: pages 1 to 8 and 11 to 24 (22 articles) and 54 passages. The collection a
#: full run writes is what a repair must leave, however it was damaged.
_OCTOBER_PAGES = 22
_OCTOBER_PASSAGES = 54

#: Damage that happened to the live collection or could: the vectors and ids a sweep must find.
_BAD_COPY = {"text_hash": 12345, "embed_hash": 99}


def _repair(
    world: _World,
    embedder: _Embedder | None = None,
    *,
    client: Any = None,
    dry_run: bool = False,
    sleeps: _Sleeps | None = None,
    **options: Any,
) -> RepairReport:
    """Run the repair as the `embed --repair` command would, over October's store.

    The client is wrapped in a `_Chaos` that does nothing unless told to; the settling wait is
    recorded in `sleeps` (the world's, by default) and takes no time.
    """
    return asyncio.run(
        run_repair(
            world.config,
            client or _Chaos(world.client),
            None if dry_run else (embedder or _Embedder()),
            dry_run=dry_run,
            sleep=sleeps or world.sleeps,
            **options,
        )
    )


def _assert_october(world: _World, tmp_path: Path, *, legacy: bool = False) -> set[int]:
    """The collection equals a full run over October's store: what a repair must leave."""
    return _assert_full_run(world, tmp_path, new=world.old, date="2026-10-01", legacy=legacy)


def _plant(
    world: _World, point_id: int, *, hashed: bool = True, bare: bool = False, **payload: Any
) -> None:
    """Write a point as damage leaves one: a made-up payload, and a vector no text made.

    `payload` goes over the made-up one. With `hashed` False it has no `embed_hash`, as the live
    collection's points have not. With `bare` it has no payload at all, as the points Qdrant
    1.12.4 gave back on 2026-12-04 are believed to have (the payload row is deleted durably, the
    deletion mark is not).
    """
    fields: dict[str, Any] = {
        "page_id": point_id // PASSAGE_STRIDE,
        "revision_id": 1,
        "chunk": point_id % PASSAGE_STRIDE,
        "section": "",
        "disambiguation": False,
        "text_hash": 1,
        "embed_hash": 2,
    }
    fields.update(payload)
    if not hashed:
        del fields["embed_hash"]
    if bare:
        fields = {}
    world.client.upsert(
        _COLLECTION,
        points=[models.PointStruct(id=point_id, vector=[1.0, 2.0, 3.0, 4.0], payload=fields)],
        wait=True,
    )


def _lose(world: _World, *point_ids: int) -> None:
    """Delete points, as a lost write does."""
    world.client.delete(_COLLECTION, points_selector=models.PointIdsList(points=list(point_ids)))


def _passage_text(world: _World, page_id: int, chunk: int) -> str:
    """The text a full run over October's store embeds for one passage."""
    article = next(article for article in world.old if article.page_id == page_id)
    return next(text for piece, text in embeddable_passages(article)[0] if piece.index == chunk)


def _damage(world: _World, *, legacy: bool) -> list[str]:
    """Every kind of damage a sweep must find, spread over the pages so that windows hold it.

    A point that came back on page 1; a stale copy on page 2 and a missing point on page 3 (each
    needs a vector); a stale payload on page 5; the points of page 9, which the store lacks, and
    of pages 40 and above, which are above its last; one more that came back on page 16.

    Returns:
        The texts a repair must embed: the stale copy's and the missing point's.
    """
    hashed = not legacy
    _plant(world, passage_point_id(1, 8), hashed=hashed)
    _plant(world, passage_point_id(2, 2), hashed=hashed, **_BAD_COPY)
    _lose(world, passage_point_id(3, 1))
    world.client.set_payload(
        _COLLECTION, payload={"revision_id": 1}, points=[passage_point_id(5, 0)]
    )
    _plant(world, passage_point_id(9, 0), hashed=hashed)
    _plant(world, passage_point_id(16, 6), hashed=hashed)
    _plant(world, passage_point_id(40, 0), hashed=hashed)
    return [_passage_text(world, 2, 2), _passage_text(world, 3, 1)]


@pytest.mark.contract
@_SEEDS
def test_repair_clean_collection_writes_nothing_and_embeds_nothing(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    before, state = _dump(world.client, _COLLECTION), _state(world)
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2, scroll_pages=3)
    assert chaos.writes == []
    assert embedder.requests == []
    assert (report.pages, report.fixed) == (_OCTOBER_PAGES, 0)
    assert (report.embedded, report.moved, report.kept, report.deleted) == (0, 0, 0, 0)
    assert (report.passages, report.expected, report.dry_run) == (54, 54, False)
    # A legacy point is kept as it is: no write gives it an `embed_hash` (D16).
    _assert_same_points(_dump(world.client, _COLLECTION), before)
    # The state is as it was: the repair's fields are back to their defaults, the count recorded.
    assert _state(world) == state
    assert _state(world)["repair_phase"] == ""
    assert world.sleeps.seconds == [60.0]


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize("scroll_pages", [1, 4, 512])
def test_repair_points_that_came_back_on_a_listed_page_are_deleted(
    tmp_path: Path, legacy: bool, scroll_pages: int
) -> None:
    world = _world(tmp_path, legacy=legacy)
    # Page 2 holds chunks 0 to 3 and page 11 chunks 0 and 1: ids a later month deleted.
    for point_id in (passage_point_id(2, 7), passage_point_id(2, 9), passage_point_id(11, 5)):
        _plant(world, point_id, hashed=not legacy)
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2, scroll_pages=scroll_pages)
    assert (report.fixed, report.deleted) == (2, 3)
    assert (report.embedded, report.moved, report.kept) == (0, 0, 0)
    assert {method for method, _ in chaos.writes} == {"delete"}
    assert frozenset().union(*(pages for _, pages in chaos.writes)) == {2, 11}
    assert embedder.requests == []
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@pytest.mark.parametrize("scroll_pages", [1, 3, 512])
def test_repair_points_of_a_page_the_store_lacks_are_deleted_wherever_the_page_is(
    tmp_path: Path, scroll_pages: int
) -> None:
    world = _world(tmp_path)
    # Page 0 is before the store's first page, 9 between 8 and 11, 40 and 41 above its last (24).
    orphans = [
        passage_point_id(0, 1),
        passage_point_id(9, 0),
        passage_point_id(9, 1),
        passage_point_id(40, 0),
        passage_point_id(41, 3),
    ]
    for point_id in orphans:
        _plant(world, point_id)
    report = _repair(world, window_pages=2, scroll_pages=scroll_pages)
    assert (report.deleted, report.fixed) == (5, 4)  # four pages, none of them the store's
    assert report.pages == _OCTOBER_PAGES + 4
    _assert_october(world, tmp_path)


@pytest.mark.contract
@_SEEDS
def test_repair_stale_copy_is_embedded_again_and_nothing_else_is_written(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    # Another text's vector under a hash and text hash that are not this passage's: what the
    # point held before a month's edit, brought back.
    _plant(world, passage_point_id(2, 2), hashed=not legacy, **_BAD_COPY)
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2)
    assert (report.embedded, report.moved, report.kept, report.deleted, report.fixed) == (
        1,
        0,
        0,
        0,
        1,
    )
    assert embedder.texts == [_passage_text(world, 2, 2)]
    assert chaos.writes == [("upsert", frozenset({2}))]
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@_SEEDS
def test_repair_stale_payload_is_written_over_the_point_it_belongs_to_and_the_vector_is_kept(
    tmp_path: Path, legacy: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    point_id = passage_point_id(2, 1)
    world.client.set_payload(
        _COLLECTION, payload={"revision_id": 1, "disambiguation": True}, points=[point_id]
    )
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2)
    assert (report.kept, report.embedded, report.moved, report.deleted, report.fixed) == (
        1,
        0,
        0,
        0,
        1,
    )
    [(keys, ids)] = chaos.payload_operations
    assert (set(keys), ids) == ({"revision_id", "disambiguation"}, [point_id])
    assert chaos.calls["upsert"] == 0
    assert embedder.requests == []
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@_SEEDS
def test_repair_missing_point_of_a_listed_page_is_embedded(tmp_path: Path, legacy: bool) -> None:
    world = _world(tmp_path, legacy=legacy)
    _lose(world, passage_point_id(8, 1))
    embedder = _Embedder()
    report = _repair(world, embedder, window_pages=2)
    assert (report.embedded, report.passages) == (1, _OCTOBER_PASSAGES)
    assert embedder.texts == [_passage_text(world, 8, 1)]
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
def test_repair_a_vector_on_the_wrong_id_is_moved_before_the_id_it_sits_on_is_overwritten(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    low, high = passage_point_id(2, 1), passage_point_id(2, 2)
    [source] = world.client.retrieve(_COLLECTION, ids=[high], with_payload=True, with_vectors=True)
    # The passage that belongs on (2, 2) sits on (2, 1), a stale copy of an earlier layout of the
    # page, and (2, 2) is gone. The passage that belongs on (2, 1) is embedded over the copy, so
    # the copy's vector has to be read first.
    world.client.upsert(
        _COLLECTION,
        points=[
            models.PointStruct(id=low, vector=source.vector, payload={**source.payload, "chunk": 1})
        ],
        wait=True,
    )
    _lose(world, high)
    embedder = _Embedder()
    report = _repair(world, embedder, window_pages=2)
    assert (report.embedded, report.moved) == (1, 1)
    assert embedder.texts == [_passage_text(world, 2, 1)]
    _assert_october(world, tmp_path)


@pytest.mark.contract
@_SEEDS
def test_repair_run_again_after_it_finished_writes_nothing(tmp_path: Path, legacy: bool) -> None:
    world = _world(tmp_path, legacy=legacy)
    _damage(world, legacy=legacy)
    _repair(world, window_pages=2, scroll_pages=3)
    state = _state_bytes(world)
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2, scroll_pages=3)
    assert (chaos.writes, embedder.requests) == ([], [])
    assert report.fixed == 0
    assert _state_bytes(world) == state
    _assert_october(world, tmp_path, legacy=legacy)


# -- the repair: a dry run -----------------------------------------------------------------------


@pytest.mark.contract
def test_repair_dry_run_writes_nothing_and_reports_what_a_repair_would_do(tmp_path: Path) -> None:
    world = _world(tmp_path)
    _damage(world, legacy=False)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    chaos = _Chaos(world.client)
    report = _repair(world, dry_run=True, client=chaos, window_pages=2, scroll_pages=3)
    assert chaos.writes == []
    assert report.dry_run is True
    # The pages that disagree: 1, 16, 9 and 40 (points to delete), 2 and 3 (a vector), 5 (payload).
    assert report.fixed == 7
    assert (report.embedded, report.moved, report.kept, report.deleted) == (2, 0, 1, 4)
    assert report.pages == _OCTOBER_PAGES + 2  # the store's, and pages 9 and 40, which it lacks
    # The collection as it is now (54, four planted, one lost: the planted copy is not new), and
    # what the store says it should hold.
    assert (report.passages, report.expected) == (_OCTOBER_PASSAGES + 3, _OCTOBER_PASSAGES)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_repair_dry_run_of_a_clean_collection_finds_nothing(tmp_path: Path) -> None:
    world = _world(tmp_path)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    report = _repair(world, dry_run=True, window_pages=2)
    assert (report.fixed, report.embedded, report.kept, report.deleted) == (0, 0, 0, 0)
    assert (report.passages, report.expected) == (54, 54)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_repair_dry_run_embeds_nothing_and_reads_moves_without_writing_them(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    low, high = passage_point_id(2, 1), passage_point_id(2, 2)
    [source] = world.client.retrieve(_COLLECTION, ids=[high], with_payload=True, with_vectors=True)
    world.client.upsert(
        _COLLECTION,
        points=[
            models.PointStruct(id=low, vector=source.vector, payload={**source.payload, "chunk": 1})
        ],
        wait=True,
    )
    _lose(world, high)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    report = _repair(world, dry_run=True)
    assert (report.embedded, report.moved) == (1, 1)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_repair_dry_run_of_a_pending_repair_reports_the_whole_collection_and_writes_nothing(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    _damage(world, legacy=False)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("delete", 1)
    with pytest.raises(_KilledError):
        _repair(world, client=chaos, window_pages=2, scroll_pages=3)
    assert _state(world)["repair_phase"] == "sweep"
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    report = _repair(world, dry_run=True, window_pages=2, scroll_pages=3)
    # The first window (pages 1 and 2) was written but for its checkpoint, so two pages are mended
    # already and the five others are found: the dry run starts over from the first page.
    assert (report.dry_run, report.fixed, report.deleted, report.embedded) == (True, 5, 3, 1)
    _nothing_written(world, state, points)


# -- the repair: refusals, and what a refusal leaves ---------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize("dry_run", [False, True])
def test_repair_refuses_while_a_catch_up_is_pending_and_writes_nothing(
    tmp_path: Path, dry_run: bool
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("upsert", 1)
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    lists = [path.read_bytes() for path in _lists(world)]
    embedder = _Embedder()
    with pytest.raises(
        EmbedRefused, match=rf"a catch-up of {_COLLECTION} to snapshot {_NEW_TAG} is pending"
    ) as refused:
        _repair(world, embedder, dry_run=dry_run)
    assert "embed --full" in str(refused.value)
    assert embedder.requests == []
    assert _state_bytes(world) == state
    assert [path.read_bytes() for path in _lists(world)] == lists
    _assert_same_points(_dump(world.client, _COLLECTION), points)


@pytest.mark.contract
def test_repair_pending_blocks_the_catch_up_and_choose_mode_until_it_is_finished(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    _damage(world, legacy=False)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("delete", 1)
    with pytest.raises(_KilledError):
        _repair(world, client=chaos, window_pages=2, scroll_pages=3)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    embedder = _Embedder()
    with pytest.raises(EmbedRefused, match=r"a repair of .* is pending") as refused:
        _run(world, embedder, window_pages=2)
    assert "embed --repair" in str(refused.value)
    # Even where nothing else is due: the collection is not what its state says.
    with pytest.raises(EmbedRefused, match=r"a repair of .* is pending"):
        _choose(world, tag=_OLD_TAG)
    with pytest.raises(EmbedRefused, match=r"a repair of .* is pending"):
        _run(world, embedder, dry_run=True)
    assert embedder.requests == []
    assert _state_bytes(world) == state
    _assert_same_points(_dump(world.client, _COLLECTION), points)
    _repair(world, window_pages=2, scroll_pages=3)
    assert _choose(world) == "catch_up"
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_repair_makes_the_catch_up_base_check_pass_again(tmp_path: Path) -> None:
    world = _world(tmp_path)
    # Qdrant gave back two points on restart: 56 held, and the state says 54.
    _plant(world, passage_point_id(2, 7))
    _plant(world, passage_point_id(40, 0))
    with pytest.raises(EmbedRefused, match=r"holds 56 points but its state says 54"):
        _run(world, window_pages=2)
    report = _repair(world, window_pages=2)
    assert (report.deleted, report.passages) == (2, 54)
    assert _state(world)["passages"] == 54
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_repair_records_the_count_the_store_gives_when_it_is_the_state_that_was_wrong(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    path = world.config.data_dir / "state" / f"index_semantic_{_OLD_TAG}.json"
    state = _state(world)
    state["passages"] = 60
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(EmbedRefused, match=r"holds 54 points but its state says 60"):
        _run(world)
    chaos = _Chaos(world.client)
    _repair(world, client=chaos)
    assert chaos.writes == []
    assert _state(world)["passages"] == 54
    _run(world, window_pages=2)
    _assert_full_run(world, tmp_path)


@pytest.mark.contract
def test_repair_refuses_a_store_of_another_size_than_the_run_completed_over(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    path = world.config.data_dir / "state" / f"index_semantic_{_OLD_TAG}.json"
    state = _state(world)
    state["articles"] = 100
    path.write_text(json.dumps(state), encoding="utf-8")
    _plant(world, passage_point_id(40, 0))
    written, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    with pytest.raises(EmbedRefused, match=r"has 22 articles, but .* was completed over 100"):
        _repair(world)
    # The sweep would have deleted every page this store lacks: nothing was written.
    assert _state_bytes(world) == written
    _assert_same_points(_dump(world.client, _COLLECTION), points)


@pytest.mark.contract
def test_repair_of_the_store_of_the_applied_snapshot_gone_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    store_path(world.config.data_dir, make_snapshot("2026-10-01")).unlink()
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    with pytest.raises(EmbedRefused, match=r"article store of snapshot 20261001"):
        _repair(world)
    _nothing_written(world, state, points)


@pytest.mark.contract
def test_repair_without_a_semantic_collection_refuses(tmp_path: Path) -> None:
    world = _world(tmp_path)
    with pytest.raises(EmbedRefused, match=r"no semantic collection to bring forward"):
        asyncio.run(run_repair(world.config, memory_client(), _Embedder()))


@pytest.mark.contract
def test_repair_without_an_embedder_refuses_unless_it_is_a_dry_run(tmp_path: Path) -> None:
    world = _world(tmp_path)
    with pytest.raises(ValueError, match="needs an embedder"):
        asyncio.run(run_repair(world.config, world.client, None))


@pytest.mark.contract
@pytest.mark.parametrize("option", ["builders", "scroll_pages"])
def test_repair_a_number_of_builders_or_a_block_size_below_one_is_refused(
    tmp_path: Path, option: str
) -> None:
    world = _world(tmp_path)
    with pytest.raises(ValueError, match="must be positive"):
        _repair(world, **{option: 0})


@pytest.mark.contract
def test_repair_trip_refuses_and_a_rerun_refuses_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    monkeypatch.setattr(catchup, "_REPAIR_TRIP_POINTS", 2)
    # Page 2 has three points that came back, one more than the trip allows; page 20 has one more.
    for point_id in (passage_point_id(2, 7), passage_point_id(2, 8), passage_point_id(2, 9)):
        _plant(world, point_id)
    _plant(world, passage_point_id(20, 5))
    with pytest.raises(EmbedRefused, match=r"deleted 3 points, more than the 2 that") as refused:
        _repair(world, window_pages=2)
    assert "embed --full" in str(refused.value)
    state = _state(world)
    assert (state["repair_phase"], state["repair_deleted"], state["repair_last_page_id"]) == (
        "sweep",
        3,
        2,
    )
    # The counters are in the state, so the next start refuses before it builds a window.
    again, chaos = _Embedder(), _Chaos(world.client)
    with pytest.raises(EmbedRefused, match=r"deleted 3 points, more than the 2 that"):
        _repair(world, again, client=chaos, window_pages=2)
    assert (again.requests, chaos.writes) == ([], [])
    assert _state(world)["repair_last_page_id"] == 2


@pytest.mark.contract
def test_repair_tail_over_the_trip_refuses_before_deleting_any_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    monkeypatch.setattr(catchup, "_REPAIR_TRIP_POINTS", 2)
    # Six points above the store's last page, three more than the trip allows.
    tail = [passage_point_id(40 + n, 0) for n in range(6)]
    for point_id in tail:
        _plant(world, point_id)
    with pytest.raises(
        EmbedRefused, match=r"about to delete 6 more above the store's last page, more than the 2"
    ) as refused:
        _repair(world, window_pages=2)
    assert "embed --full" in str(refused.value)
    # A delete that is counted afterwards is a delete that was made: none of it was.
    assert len(world.client.retrieve(_COLLECTION, ids=tail)) == len(tail)
    state = _state(world)
    assert (state["repair_phase"], state["repair_deleted"]) == ("sweep", 0)
    # A rerun finds the same tail and refuses again without touching it.
    again, chaos = _Embedder(), _Chaos(world.client)
    with pytest.raises(EmbedRefused, match=r"about to delete 6 more"):
        _repair(world, again, client=chaos, window_pages=2)
    assert (again.requests, chaos.writes) == ([], [])
    assert len(world.client.retrieve(_COLLECTION, ids=tail)) == len(tail)


@pytest.mark.contract
def test_repair_tail_within_the_trip_is_deleted_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    monkeypatch.setattr(catchup, "_REPAIR_TRIP_POINTS", 6)
    tail = [passage_point_id(40 + n, 0) for n in range(6)]
    for point_id in tail:
        _plant(world, point_id)
    report = _repair(world, window_pages=2)
    assert report.deleted == 6
    assert world.client.retrieve(_COLLECTION, ids=tail) == []
    _assert_october(world, tmp_path)


# -- the repair: the Qdrant version it writes into -----------------------------------------------
#
# Qdrant 1.12.4 loses a delete or a write applied while a segment is optimized (fixed in 1.12.5;
# D18 chooses 1.12.6 and says to upgrade before repairing). The real in-memory client reports its
# own library's version (1.12.2), so the fixture reports 1.12.6 and these tests change what it says.


class _Versioned:
    """A client that reports another server version and passes everything else through."""

    def __init__(self, client: QdrantClient, version: str) -> None:
        """Wrap `client`, answering `info` with `version`."""
        self._client = client
        self._version = version

    def info(self) -> models.VersionInfo:
        """What a server's root answers with."""
        return models.VersionInfo(title="qdrant - vector search engine", version=self._version)

    def __getattr__(self, name: str) -> Any:
        """Pass anything else to the wrapped client."""
        return getattr(self._client, name)


def _on_version(
    world: _World, engine: str, version: str, embedder: _Embedder | None = None, **options: Any
) -> _Chaos:
    """Run the `engine` ("repair" or "catch-up") over `world` on a Qdrant of `version`.

    Returns:
        The wrapper that saw the run, for what it was asked to write.
    """
    chaos = _Chaos(_Versioned(world.client, version))
    if engine == "repair":
        _repair(world, embedder, client=chaos, **options)
    else:
        _run(world, embedder, client=chaos, **options)
    return chaos


@pytest.mark.contract
@pytest.mark.parametrize("engine", ["repair", "catch-up"])
@pytest.mark.parametrize("version", ["1.12.4", "1.12.0", "1.11.12", "0.11.0"])
def test_a_write_run_on_a_qdrant_older_than_the_fix_refuses_and_writes_nothing(
    tmp_path: Path, engine: str, version: str
) -> None:
    world = _world(tmp_path)
    if engine == "repair":
        _damage(world, legacy=False)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    embedder = _Embedder()
    with pytest.raises(
        EmbedRefused,
        match=rf"a {engine} would write into a Qdrant that cannot keep it: "
        rf"Qdrant is '{re.escape(version)}', older than 1\.12\.5",
    ) as refused:
        _on_version(world, engine, version, embedder)
    assert "D18" in str(refused.value)
    assert "Upgrade Qdrant" in str(refused.value)
    assert embedder.requests == []
    _nothing_written(world, state, points)


@pytest.mark.contract
@pytest.mark.parametrize("engine", ["repair", "catch-up"])
@pytest.mark.parametrize("version", ["", "latest", "v1.12.6", "1.12"])
def test_a_write_run_on_a_version_it_cannot_read_refuses_and_writes_nothing(
    tmp_path: Path, engine: str, version: str
) -> None:
    world = _world(tmp_path)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    embedder = _Embedder()
    with pytest.raises(EmbedRefused, match=r"which is not major\.minor\.patch") as refused:
        _on_version(world, engine, version, embedder)
    assert f"version {version!r}" in str(refused.value)
    assert embedder.requests == []
    _nothing_written(world, state, points)


@pytest.mark.contract
@pytest.mark.parametrize("engine", ["repair", "catch-up"])
@pytest.mark.parametrize("version", ["1.12.5", "1.12.6", "1.12.10", "1.13.0"])
def test_a_write_run_on_a_qdrant_with_the_fix_goes_ahead(
    tmp_path: Path, engine: str, version: str
) -> None:
    world = _world(tmp_path)
    if engine == "repair":
        _damage(world, legacy=False)
    chaos = _on_version(world, engine, version)
    assert chaos.writes != []
    if engine == "repair":
        _assert_october(world, tmp_path)
    else:
        _assert_full_run(world, tmp_path)


@pytest.mark.contract
@pytest.mark.parametrize("engine", ["repair", "catch-up"])
def test_a_dry_run_on_a_qdrant_older_than_the_fix_warns_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    world = _world(tmp_path)
    if engine == "repair":
        _damage(world, legacy=False)
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    with caplog.at_level(logging.WARNING):
        chaos = _on_version(world, engine, "1.12.4", dry_run=True)
    assert chaos.writes == []
    _nothing_written(world, state, points)
    warned = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "older than 1.12.5" in record.getMessage()
    ]
    assert len(warned) == 1
    assert "this dry run writes nothing, a real run would refuse" in warned[0]


# -- the repair: the count, the settling wait ----------------------------------------------------


@pytest.mark.contract
def test_repair_waits_once_before_recording_and_the_state_is_not_done_while_it_waits(
    tmp_path: Path,
) -> None:
    seen: list[dict[str, Any]] = []
    world = _world(tmp_path)
    world.sleeps = _Sleeps(lambda: seen.append(_state(world)))
    _damage(world, legacy=False)
    _repair(world, window_pages=2, scroll_pages=3)
    assert world.sleeps.seconds == [catchup._SETTLE_SECONDS] == [60.0]
    # While it waited the repair was not recorded: pending, with the count the store gives.
    assert [(state["repair_phase"], state["repair_expected"]) for state in seen] == [("sweep", 54)]
    assert _state(world)["repair_phase"] == ""


@pytest.mark.contract
def test_repair_a_lost_new_point_is_found_by_the_count_and_swept_once_more(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)
    missing = passage_point_id(3, 1)
    _lose(world, missing)
    chaos = _Chaos(world.client)
    chaos.lose = {missing}  # the one upsert that restores it is dropped
    embedder = _Embedder()
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        report = _repair(world, embedder, client=chaos, window_pages=2)
    assert "53 points where 54 are expected after a sweep; sweeping again" in caplog.text
    assert embedder.texts == [_passage_text(world, 3, 1)] * 2  # once lost, once written
    assert (report.passages, world.sleeps.seconds) == (54, [60.0])
    _assert_october(world, tmp_path)


@pytest.mark.contract
def test_repair_count_still_wrong_after_the_second_sweep_refuses_and_stays_pending(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    missing = passage_point_id(3, 1)
    _lose(world, missing)
    chaos = _Chaos(world.client)
    chaos.lose = {missing}
    chaos.lose_limit = None
    with pytest.raises(
        EmbedRefused,
        match=r"holds 53 points after the repair swept every page twice, where the store of "
        r"snapshot 20261001 gives 54",
    ) as refused:
        _repair(world, client=chaos, window_pages=2)
    assert "embed --repair --dry-run" in str(refused.value)
    assert world.sleeps.seconds == []
    assert _state(world)["repair_phase"] == "sweep"
    # A later run, with the write working, sweeps once more and records the count.
    _repair(world, window_pages=2)
    assert _state(world)["repair_phase"] == ""
    _assert_october(world, tmp_path)


@pytest.mark.contract
def test_repair_count_that_moved_during_the_wait_sends_the_run_back_through_the_sweep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = _world(tmp_path)

    def lose_a_point_once() -> None:
        # The first wait: Qdrant restarts and one point, written a moment ago and not yet
        # flushed, is gone. Only the count shows it (a brand-new id has nothing to compare with).
        if len(world.sleeps.seconds) == 1:
            _lose(world, passage_point_id(3, 1))

    world.sleeps = _Sleeps(lose_a_point_once)
    embedder = _Embedder()
    with caplog.at_level(logging.INFO, logger="wiki_mirror.catchup"):
        _repair(world, embedder, window_pages=2)
    assert "after the wait where 54 were counted before it; sweeping again" in caplog.text
    assert embedder.texts == [_passage_text(world, 3, 1)]
    assert world.sleeps.seconds == [60.0, 60.0]
    _assert_october(world, tmp_path)


@pytest.mark.contract
def test_repair_count_that_moves_during_two_waits_refuses_and_stays_pending(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    world.sleeps = _Sleeps(lambda: _lose(world, passage_point_id(3, 1)))
    with pytest.raises(
        EmbedRefused, match=r"held 54 points when the repair had swept it and 53 after waiting"
    ):
        _repair(world, window_pages=2)
    assert world.sleeps.seconds == [60.0, 60.0]
    assert _state(world)["repair_phase"] == "sweep"


# -- the repair: killed and resumed --------------------------------------------------------------


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize(
    "kill",
    [
        ("upsert", 1),
        ("upsert", 2),
        ("batch_update_points", 1),
        ("delete", 1),
        ("delete", 2),
        ("delete", 3),
        ("delete", 4),  # the last: the points above the store's last page
        ("count", 1),
    ],
)
def test_repair_killed_after_a_write_and_resumed_equals_a_full_run(
    tmp_path: Path, legacy: bool, kill: tuple[str, int]
) -> None:
    world = _world(tmp_path, legacy=legacy)
    wanted = _damage(world, legacy=legacy)
    chaos = _Chaos(world.client)
    chaos.kill_after = kill
    first = _Embedder()
    with pytest.raises(_KilledError):
        _repair(world, first, client=chaos, window_pages=2, scroll_pages=3)
    assert _state(world)["repair_phase"] == "sweep"
    second = _Embedder()
    _repair(world, second, window_pages=2, scroll_pages=3)
    # A window written and not checkpointed is found written: it embeds nothing the first run did
    # not, and never a text that was not damaged.
    assert set(second.texts) <= set(wanted)
    assert len(second.texts) <= len(wanted)
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@pytest.mark.parametrize("writer", [_kill_before_state_write, _kill_after_state_write])
@pytest.mark.parametrize("nth", [1, 2, 4, 9, 13, 14, 15])
def test_repair_killed_at_a_checkpoint_and_resumed_equals_a_full_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: Any, nth: int
) -> None:
    world = _world(tmp_path)
    wanted = _damage(world, legacy=False)
    with monkeypatch.context() as patched:
        writer(patched, nth)
        with pytest.raises(_KilledError):
            _repair(world, window_pages=2, scroll_pages=3)
    second = _Embedder()
    _repair(world, second, window_pages=2, scroll_pages=3)
    assert set(second.texts) <= set(wanted)
    _assert_october(world, tmp_path)


@pytest.mark.contract
@pytest.mark.parametrize("writer", [_kill_before_state_write, _kill_after_state_write])
@pytest.mark.parametrize("nth", [1, 2, 3, 9, 10, 11, 12, 13, 24])
@pytest.mark.parametrize("scroll_pages", [1, 5])
def test_repair_of_orphan_pages_killed_at_a_checkpoint_and_resumed_equals_a_full_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    writer: Any,
    nth: int,
    scroll_pages: int,
) -> None:
    world = _world(tmp_path)
    wanted = _damage(world, legacy=False)
    # More points of pages the store lacks, with no payload: below its first page, between pages 8
    # and 11 (where the checkpoints of one-page windows fall on and between them), and on page 10.
    for point_id in (passage_point_id(0, 3), passage_point_id(10, 0), passage_point_id(10, 4)):
        _plant(world, point_id, bare=True)
    with monkeypatch.context() as patched:
        writer(patched, nth)
        # A kill that falls past the last write of the state does not fire: the run completes.
        with contextlib.suppress(_KilledError):
            _repair(world, window_pages=1, scroll_pages=scroll_pages)
    second = _Embedder()
    _repair(world, second, window_pages=1, scroll_pages=scroll_pages)
    assert set(second.texts) <= set(wanted)
    _assert_october(world, tmp_path)
    assert _state(world)["repair_phase"] == ""


@pytest.mark.contract
@pytest.mark.parametrize("builders", [1, 4])
def test_repair_windows_are_the_same_with_one_builder_as_with_four(
    tmp_path: Path, builders: int
) -> None:
    world = _world(tmp_path)
    _damage(world, legacy=False)
    chaos = _Chaos(world.client)
    report = _repair(world, client=chaos, window_pages=2, scroll_pages=3, builders=builders)
    assert (report.embedded, report.kept, report.deleted, report.fixed) == (2, 1, 4, 7)
    # One write call a kind of write a window: the windows are cut by pages, whichever thread
    # prepared them.
    assert chaos.writes == [
        ("upsert", frozenset({2})),
        ("delete", frozenset({1})),
        ("upsert", frozenset({3})),
        ("batch_update_points", frozenset({5})),
        ("delete", frozenset({9})),
        ("delete", frozenset({16})),
        ("delete", frozenset({40})),
    ]
    assert _builders_left() == []
    _assert_october(world, tmp_path)


# -- the repair: what is logged ------------------------------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize("dry_run", [False, True])
def test_repair_logs_counts_never_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, dry_run: bool
) -> None:
    world = _world(tmp_path)
    _damage(world, legacy=False)
    with caplog.at_level(logging.DEBUG):
        _repair(world, dry_run=dry_run, progress_seconds=0.0, window_pages=2, scroll_pages=3)
    logged = [record.getMessage() for record in caplog.records]
    assert any("repair" in line and "pages" in line and "deleted" in line for line in logged)
    forbidden = [article.title for article in world.old] + ["committee", "covered here"]
    for line in logged:
        assert not [secret for secret in forbidden if secret in line], line


# -- the repair: points found by id, whatever their payload says ---------------------------------
#
# Qdrant 1.12.4 gave deleted points back with no payload (its row is deleted durably) and with their
# old vector, listed still under their old page in the payload index (2026-12-04). A filter on the
# payload finds some such points and misses the others, so the sweep reads by id, takes the page
# from the id, and treats a payload it cannot read as a point of unknown text.


class _Scrolled:
    """A client whose scroll answers a fixed list of ids a request at a time, and logs requests."""

    def __init__(self, ids: list[Any], *, per_request: int = 2) -> None:
        """Answer these ids (any type), `per_request` at a time, with no payload."""
        self._ids = ids
        self._per_request = per_request
        #: The `offset` of every request, in order.
        self.offsets: list[Any] = []

    def scroll(self, **kwargs: Any) -> tuple[list[Any], Any]:
        """The next records from the offset on, and the offset after them (None at the end)."""
        offset = kwargs["offset"]
        self.offsets.append(offset)
        start = next(
            (
                position
                for position, point_id in enumerate(self._ids)
                if offset is None
                or point_id == offset
                or (isinstance(point_id, int) and isinstance(offset, int) and point_id >= offset)
            ),
            len(self._ids),
        )
        chunk = self._ids[start : start + self._per_request]
        after = start + self._per_request
        return (
            [SimpleNamespace(id=point_id, payload=None) for point_id in chunk],
            self._ids[after] if after < len(self._ids) else None,
        )


@pytest.mark.contract
def test_scroll_ids_finds_points_by_id_whatever_their_payload_says(tmp_path: Path) -> None:
    world = _world(tmp_path)
    page2 = [passage_point_id(2, chunk) for chunk in range(4)]
    page3 = [passage_point_id(3, chunk) for chunk in range(4)]
    world.client.clear_payload(_COLLECTION, points_selector=models.PointIdsList(points=page2))
    world.client.set_payload(_COLLECTION, payload={"page_id": 99}, points=page3)
    found = catchup._scroll_ids(world.client, _COLLECTION, 2, 3, True)
    assert {page: [point_id for point_id, _ in points] for page, points in found.items()} == {
        2: page2,
        3: page3,
    }
    assert [payload for _, payload in found[2]] == [{}] * 4
    # The page is the id's: a filter on the payload's finds neither of the two pages.
    assert catchup._scroll_pages(world.client, _COLLECTION, [2, 3], True) == {}


@pytest.mark.contract
@pytest.mark.parametrize(
    ("first", "last", "pages"),
    [
        (0, 1, [1]),
        (3, 5, [3, 4, 5]),
        (8, 11, [8, 11]),
        (9, 10, []),
        (23, None, [23, 24]),
        (25, None, []),
    ],
    ids=["from-zero", "inside", "across-a-gap", "inside-a-gap", "to-the-end", "past-the-end"],
)
@pytest.mark.parametrize("per_request", [1000, 3])
def test_scroll_ids_reads_exactly_the_pages_of_the_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: int,
    last: int | None,
    pages: list[int],
    per_request: int,
) -> None:
    world = _world(tmp_path)
    monkeypatch.setattr(catchup, "_SCROLL_POINTS", per_request)
    found = catchup._scroll_ids(world.client, _COLLECTION, first, last, False)
    assert list(found) == pages
    assert [payload for points in found.values() for _, payload in points] == [{}] * sum(
        len(points) for points in found.values()
    )


@pytest.mark.unit
def test_scroll_ids_stops_at_the_first_request_that_crosses_the_last_id() -> None:
    ids = [passage_point_id(page, chunk) for page in range(1, 6) for chunk in range(2)]
    client = _Scrolled(ids, per_request=3)
    found = catchup._scroll_ids(client, "c", 1, 2, False)  # type: ignore[arg-type]
    assert list(found) == [1, 2]
    # Ids 10000, 10001, 20000 | 20001, 30000 (past the range: the last request) and no more.
    assert client.offsets == [passage_point_id(1, 0), passage_point_id(2, 1)]


@pytest.mark.unit
def test_scroll_ids_a_point_id_that_is_not_a_number_refuses() -> None:
    client = _Scrolled([passage_point_id(1, 0), "7f4b8a62-0b1c-4a52-9d64-2f1d3d7a1c11"])
    with pytest.raises(EmbedRefused, match="id that is not a number"):
        catchup._scroll_ids(client, "c", 1, None, False)  # type: ignore[arg-type]


@pytest.mark.unit
def test_scroll_ids_points_that_come_back_out_of_order_refuse() -> None:
    client = _Scrolled([passage_point_id(2, 0), passage_point_id(1, 0)])
    with pytest.raises(EmbedRefused, match="did not come back in id order"):
        catchup._scroll_ids(client, "c", 1, None, False)  # type: ignore[arg-type]


@pytest.mark.unit
def test_held_points_lenient_reads_an_empty_payload_as_a_point_of_unknown_text() -> None:
    point_id = passage_point_id(2, 3)
    [held] = catchup._held_points(2, [(point_id, {})], lenient=True)
    assert held == HeldPoint(point_id, 3, None, None, 0, "", False)


@pytest.mark.unit
@pytest.mark.parametrize(
    "damage",
    [
        {"text_hash": None},
        {"text_hash": "not a number"},
        {"chunk": None},
        {"page_id": 9},
        {"page_id": None},
    ],
    ids=["no-text-hash", "text-hash-not-a-number", "no-chunk", "another-page", "no-page"],
)
def test_held_points_lenient_reads_a_payload_that_is_not_the_points_own_as_unknown(
    damage: dict[str, Any],
) -> None:
    payload = {
        "page_id": 2,
        "revision_id": 71,
        "chunk": 3,
        "section": "History",
        "disambiguation": False,
        "text_hash": 5,
        "embed_hash": 6,
    }
    point_id = passage_point_id(2, 3)
    assert catchup._held_points(2, [(point_id, payload)], lenient=True)[0].text_hash == 5
    [held] = catchup._held_points(2, [(point_id, {**payload, **damage})], lenient=True)
    assert (held.text_hash, held.embed_hash) == (None, None)


@pytest.mark.unit
def test_held_points_not_lenient_still_refuses_a_payload_it_cannot_read() -> None:
    with pytest.raises(EmbedRefused, match="page 2 has a payload this catch-up cannot read"):
        catchup._held_points(2, [(passage_point_id(2, 0), {})])


def _unknown(chunk: int) -> HeldPoint:
    """A held point of page `_PAGE` whose payload could not be read."""
    return HeldPoint(_id(chunk), chunk, None, None, 0, "", False)


@pytest.mark.unit
def test_reconcile_a_point_of_unknown_text_on_a_passage_id_is_embedded_over_not_kept() -> None:
    article = _page()
    held = [point for point in _Collection.full_run(article).held() if point.point_id != _id(2)]
    ops = reconcile(_PAGE, article, article, [*held, _unknown(2)])
    assert [(point_id, payload["chunk"]) for point_id, _, payload in ops.embeds] == [(_id(2), 2)]
    assert (ops.keep_updates, ops.moves, ops.deletes) == ((), (), ())


@pytest.mark.unit
def test_reconcile_a_point_of_unknown_text_on_an_id_that_is_no_passage_is_deleted() -> None:
    article = _page()
    held = _Collection.full_run(article).held()
    ops = reconcile(_PAGE, article, article, [*held, _unknown(7), _unknown(9)])
    assert ops.deletes == (_id(7), _id(9))
    assert (ops.keep_updates, ops.moves, ops.embeds) == ((), (), ())


@pytest.mark.unit
def test_reconcile_a_point_of_unknown_text_is_never_the_source_of_a_move() -> None:
    article = _page()
    held = _Collection.full_run(article).held()
    # What is held for chunk 2's text sits on id 1 now, with no payload to say so: it is not
    # taken for a source, so chunk 2 (gone from its own id) is embedded, not moved.
    kept = [point for point in held if point.point_id not in (_id(1), _id(2))]
    ops = reconcile(_PAGE, article, article, [*kept, _unknown(1)])
    assert sorted(point_id for point_id, _, _ in ops.embeds) == [_id(1), _id(2)]
    assert ops.moves == ()


@pytest.mark.unit
def test_reconcile_a_point_of_unknown_text_on_a_page_the_store_lacks_is_deleted() -> None:
    ops = reconcile(_PAGE, None, None, [_unknown(0), _unknown(5)])
    assert ops.deletes == (_id(0), _id(5))


@pytest.mark.contract
@pytest.mark.parametrize("damage", ["empty", "only-page-id", "foreign-page"])
@_SEEDS
def test_repair_points_of_ids_that_are_no_passage_are_deleted_whatever_their_payload_says(
    tmp_path: Path, legacy: bool, damage: str
) -> None:
    world = _world(tmp_path, legacy=legacy)
    # A listed page's extra id, one on a page the store lacks (9, between 8 and 11) and one
    # above its last page (40): as many ways of coming back as the payload has.
    extras = [passage_point_id(2, 7), passage_point_id(9, 0), passage_point_id(40, 0)]
    for point_id in extras:
        if damage == "empty":
            _plant(world, point_id, bare=True)
        elif damage == "only-page-id":
            _plant(world, point_id, bare=True)
            world.client.set_payload(
                _COLLECTION, payload={"page_id": point_id // PASSAGE_STRIDE}, points=[point_id]
            )
        else:
            _plant(world, point_id, hashed=not legacy, page_id=777)
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2, scroll_pages=3)
    assert (report.deleted, report.fixed, report.embedded, report.kept) == (3, 3, 0, 0)
    assert {method for method, _ in chaos.writes} == {"delete"}
    assert embedder.requests == []
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
@_SEEDS
@pytest.mark.parametrize("old_vector", [True, False], ids=["old-vector", "right-vector"])
def test_repair_a_point_on_a_passage_id_with_no_payload_is_overwritten_with_the_right_vector(
    tmp_path: Path, legacy: bool, old_vector: bool
) -> None:
    world = _world(tmp_path, legacy=legacy)
    point_id = passage_point_id(2, 2)
    if old_vector:
        # What the 2,367 are: the vector the point had before the month's edit, no payload.
        _plant(world, point_id, bare=True)
    else:
        # Whether its vector is the right one cannot be known without it, and nothing is assumed.
        world.client.clear_payload(
            _COLLECTION, points_selector=models.PointIdsList(points=[point_id])
        )
    chaos, embedder = _Chaos(world.client), _Embedder()
    report = _repair(world, embedder, client=chaos, window_pages=2)
    assert (report.embedded, report.moved, report.kept, report.deleted, report.fixed) == (
        1,
        0,
        0,
        0,
        1,
    )
    assert embedder.texts == [_passage_text(world, 2, 2)]
    assert chaos.writes == [("upsert", frozenset({2}))]
    _assert_october(world, tmp_path, legacy=legacy)


@pytest.mark.contract
def test_repair_a_point_that_names_another_page_than_its_id_is_overwritten_not_kept(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    point_id = passage_point_id(2, 1)
    world.client.set_payload(_COLLECTION, payload={"page_id": 9}, points=[point_id])
    embedder = _Embedder()
    report = _repair(world, embedder, window_pages=2)
    assert (report.embedded, report.kept) == (1, 0)
    assert embedder.texts == [_passage_text(world, 2, 1)]
    _assert_october(world, tmp_path)


@pytest.mark.contract
def test_repair_a_point_with_no_payload_is_never_the_source_of_a_move(tmp_path: Path) -> None:
    world = _world(tmp_path)
    low, high = passage_point_id(2, 1), passage_point_id(2, 2)
    [source] = world.client.retrieve(_COLLECTION, ids=[high], with_payload=True, with_vectors=True)
    # Chunk 2's vector is on id (2, 1) and says nothing about itself, and (2, 2) is gone: there
    # is no source, so both are embedded, which is what the empty payload leaves a repair able to
    # prove (with the payload it would be a move, `..._is_moved_before_...`).
    world.client.upsert(
        _COLLECTION,
        points=[models.PointStruct(id=low, vector=source.vector, payload={})],
        wait=True,
    )
    _lose(world, high)
    embedder = _Embedder()
    report = _repair(world, embedder, window_pages=2)
    assert (report.embedded, report.moved) == (2, 0)
    _assert_october(world, tmp_path)


@pytest.mark.contract
def test_repair_writes_a_pages_upserts_before_its_deletes_and_never_both_for_one_id(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    # Page 2: an unreadable point on a passage id (overwritten) and one that came back with no
    # payload on an id that is none (deleted): two different ids, one upsert and one delete.
    _plant(world, passage_point_id(2, 1), bare=True)
    _plant(world, passage_point_id(2, 8), bare=True)
    chaos = _Chaos(world.client)
    _repair(world, client=chaos, window_pages=2)
    assert chaos.writes == [("upsert", frozenset({2})), ("delete", frozenset({2}))]
    _assert_october(world, tmp_path)


@pytest.mark.contract
def test_repair_dry_run_finds_the_points_with_no_payload_and_writes_nothing(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    _plant(world, passage_point_id(2, 1), bare=True)  # a passage id: overwritten
    _plant(world, passage_point_id(2, 8), bare=True)  # no passage id: deleted
    _plant(world, passage_point_id(9, 0), bare=True)  # a page the store lacks
    state, points = _state_bytes(world), _dump(world.client, _COLLECTION)
    chaos = _Chaos(world.client)
    report = _repair(world, dry_run=True, client=chaos, window_pages=2, scroll_pages=3)
    assert chaos.writes == []
    # Two pages: page 2 (one overwritten, one deleted) and page 9, which the store lacks.
    assert (report.fixed, report.embedded, report.deleted) == (2, 1, 2)
    assert (report.passages, report.expected) == (_OCTOBER_PASSAGES + 2, _OCTOBER_PASSAGES)
    _nothing_written(world, state, points)


@pytest.mark.contract
@pytest.mark.parametrize("scroll_pages", [1, 4, 512])
def test_repair_reads_every_point_once_over_blocks_of_any_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scroll_pages: int
) -> None:
    world = _world(tmp_path)
    monkeypatch.setattr(catchup, "_SCROLL_POINTS", 5)  # several requests a block
    seen: list[int] = []
    real = catchup._scroll_ids

    def recording(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        seen.extend(point_id for points in found.values() for point_id, _ in points)
        return found

    monkeypatch.setattr(catchup, "_scroll_ids", recording)
    report = _repair(world, window_pages=2, scroll_pages=scroll_pages)
    # Every point of the collection was in some block, once: the blocks cut the id space.
    assert sorted(seen) == sorted(point_id for point_id, _, _ in _dump(world.client, _COLLECTION))
    assert (report.fixed, report.passages) == (0, _OCTOBER_PASSAGES)


# -- the published progress -----------------------------------------------------------------------


def _seconds() -> Callable[[], float]:
    """A clock that has moved a second at every look, from any thread."""
    ticks = itertools.count()
    return lambda: float(next(ticks))


def _spy_progress(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> list[SemanticProgress | None]:
    """What the progress file holds after each publish of the runs to come."""
    seen: list[SemanticProgress | None] = []
    real = ProgressPublisher.publish

    def publish(self: ProgressPublisher, done: int, total: int, eta: float | None) -> None:
        real(self, done, total, eta)
        seen.append(read_progress(data_dir))

    monkeypatch.setattr(ProgressPublisher, "publish", publish)
    return seen


def _refuse_progress_writes(patched: pytest.MonkeyPatch) -> list[str]:
    """Make every write of the progress file fail, as on a full disk; return the tries."""
    tries: list[str] = []
    real = Path.write_text

    def write_text(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name.startswith(PROGRESS_FILE_NAME):
            tries.append(self.name)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, *args, **kwargs)

    patched.setattr(Path, "write_text", write_text)
    return tries


def _assert_phase(records: list[SemanticProgress], activity: str, total: int) -> None:
    """One phase's records: from nothing done to all of it, with a time left once it moves."""
    assert {(r.collection, r.activity, r.unit, r.total) for r in records} == {
        (_COLLECTION, activity, "pages", total)
    }
    done = [r.done for r in records]
    assert done == sorted(done)
    assert (done[0], done[-1]) == (0, total)
    assert records[0].eta_seconds is None
    assert all(r.eta_seconds is not None and r.eta_seconds >= 0 for r in records[1:])


@pytest.mark.contract
def test_catch_up_publishes_apply_then_verify_and_leaves_no_file_when_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    seen = _spy_progress(monkeypatch, world.config.data_dir)
    _run(world, window_pages=2, progress_seconds=0.0, clock=_seconds())
    records = [record for record in seen if record is not None]
    assert len(records) == len(seen)
    phases = [list(group) for _, group in itertools.groupby(records, lambda r: r.activity)]
    assert [phase[0].activity for phase in phases] == ["catch-up-apply", "catch-up-verify"]
    for phase in phases:
        _assert_phase(phase, phase[0].activity, sum(_LISTED.values()))
    assert not progress_file(world.config.data_dir).exists()


def _spy_clear(monkeypatch: pytest.MonkeyPatch, read: Callable[[], Any]) -> list[Any]:
    """What `read` returns at the moment of each removal of the progress file to come."""
    seen: list[Any] = []
    real = ProgressPublisher.clear

    def clear(self: ProgressPublisher) -> None:
        seen.append(read())
        real(self)

    monkeypatch.setattr(ProgressPublisher, "clear", clear)
    return seen


@pytest.mark.contract
def test_catch_up_clears_the_progress_only_once_completion_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)  # its full run clears too, so it is not watched
    pending = _spy_clear(monkeypatch, lambda: _state(world)["catchup_target"])
    _run(world)
    assert pending == [""]


@pytest.mark.contract
def test_repair_clears_the_progress_only_once_completion_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    pending = _spy_clear(monkeypatch, lambda: _state(world)["repair_phase"])
    _repair(world)
    assert pending == [""]


@pytest.mark.contract
def test_catch_up_killed_in_apply_leaves_its_last_record_and_the_resumed_run_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    with monkeypatch.context() as patched:
        _kill_before_state_write(patched, 3)  # the plan's, window 1's, then window 2's
        with pytest.raises(_KilledError):
            _run(world, window_pages=2, progress_seconds=0.0, clock=_seconds())
    left = read_progress(world.config.data_dir)
    assert left is not None
    assert (left.activity, left.done, left.total) == ("catch-up-apply", 2, sum(_LISTED.values()))

    seen = _spy_progress(monkeypatch, world.config.data_dir)
    _run(world, window_pages=2, progress_seconds=0.0, clock=_seconds())
    assert seen[0] is not None
    assert (seen[0].activity, seen[0].done) == ("catch-up-apply", 2)
    assert not progress_file(world.config.data_dir).exists()


@pytest.mark.contract
def test_catch_up_killed_in_verify_leaves_the_verify_record_and_the_resumed_run_clears_it(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    chaos = _Chaos(world.client)
    chaos.kill_after = ("count", 2)  # the plan's base count is the first; verify's is the second
    with pytest.raises(_KilledError):
        _run(world, client=chaos, window_pages=2, progress_seconds=0.0, clock=_seconds())
    left = read_progress(world.config.data_dir)
    assert left is not None
    assert (left.activity, left.done) == ("catch-up-verify", sum(_LISTED.values()))

    _run(world, window_pages=2)
    assert not progress_file(world.config.data_dir).exists()


@pytest.mark.contract
def test_catch_up_progress_that_cannot_be_written_changes_nothing_about_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    whole = _world(tmp_path / "a")
    plain = _run(whole, window_pages=2, progress_seconds=0.0, clock=_seconds())
    faulty = _world(tmp_path / "b")
    tries = _refuse_progress_writes(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="wiki_mirror.progress"):
        report = _run(faulty, window_pages=2, progress_seconds=0.0, clock=_seconds())
    assert len(tries) > 2
    assert replace(report, seconds=0.0) == replace(plain, seconds=0.0)
    assert _state(faulty) == _state(whole)
    assert _dump(faulty.client, _COLLECTION) == _dump(whole.client, _COLLECTION)
    # One for the apply's publisher, one for the verify's: never one per line.
    assert [r.name for r in caplog.records].count("wiki_mirror.progress") == 2


@pytest.mark.contract
def test_catch_up_dry_run_publishes_no_progress_and_keeps_the_record_it_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    # What a killed run would have left.
    publisher = ProgressPublisher(world.config.data_dir, _COLLECTION, "catch-up-apply", "pages")
    publisher.publish(2, 8, 30.0)
    written = progress_file(world.config.data_dir).read_bytes()
    seen = _spy_progress(monkeypatch, world.config.data_dir)
    _run(world, dry_run=True, progress_seconds=0.0, clock=_seconds())
    assert seen == []
    assert progress_file(world.config.data_dir).read_bytes() == written


@pytest.mark.contract
def test_repair_publishes_its_progress_and_leaves_no_file_when_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    seen = _spy_progress(monkeypatch, world.config.data_dir)
    _repair(world, window_pages=2, scroll_pages=3, progress_seconds=0.0, clock=_seconds())
    records = [record for record in seen if record is not None]
    assert len(records) == len(seen)
    _assert_phase(records, "repair", len(world.old))
    assert not progress_file(world.config.data_dir).exists()


@pytest.mark.contract
def test_repair_killed_leaves_its_record_a_dry_run_keeps_it_and_the_resumed_repair_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    with monkeypatch.context() as patched:
        _kill_before_state_write(patched, 3)  # "sweeping", window 1's, then window 2's
        with pytest.raises(_KilledError):
            _repair(world, window_pages=2, scroll_pages=3, progress_seconds=0.0, clock=_seconds())
    left = read_progress(world.config.data_dir)
    assert left is not None
    assert (left.activity, left.done, left.total) == ("repair", 2, len(world.old))

    written = progress_file(world.config.data_dir).read_bytes()
    _repair(world, dry_run=True, window_pages=2, progress_seconds=0.0, clock=_seconds())
    assert progress_file(world.config.data_dir).read_bytes() == written

    _repair(world, window_pages=2, scroll_pages=3)
    assert not progress_file(world.config.data_dir).exists()


@pytest.mark.contract
def test_repair_dry_run_publishes_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    seen = _spy_progress(monkeypatch, world.config.data_dir)
    _repair(world, dry_run=True, window_pages=2, progress_seconds=0.0, clock=_seconds())
    assert seen == []
    assert not progress_file(world.config.data_dir).exists()


@pytest.mark.contract
def test_repair_progress_that_cannot_be_written_changes_nothing_about_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    options: dict[str, Any] = {"window_pages": 2, "scroll_pages": 3, "progress_seconds": 0.0}
    whole, faulty = _world(tmp_path / "a"), _world(tmp_path / "b")
    _damage(whole, legacy=False)
    _damage(faulty, legacy=False)
    plain = _repair(whole, clock=_seconds(), **options)
    with monkeypatch.context() as patched:
        tries = _refuse_progress_writes(patched)
        report = _repair(faulty, clock=_seconds(), **options)
    assert len(tries) > 1
    assert replace(report, seconds=0.0) == replace(plain, seconds=0.0)
    assert _state(faulty) == _state(whole)
    assert _dump(faulty.client, _COLLECTION) == _dump(whole.client, _COLLECTION)
