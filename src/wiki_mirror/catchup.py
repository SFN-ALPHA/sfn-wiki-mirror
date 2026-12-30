"""The semantic catch-up: bring the semantic collection to a newer month in place, reusing vectors.

`run_catch_up` takes the collection the alias `wikipedia_semantic` points at, which reflects the
snapshot A (its state's `applied_snapshot`), to the snapshot T the keyword index serves, and
embeds only text that is really new; `choose_mode` says whether a run should be that, a full run
(`embed.run_embed`) or nothing. The `embed` command (`__main__`) calls both, with the article
store of T (`embed.open_source_store`); `run_repair` is the same engine for a collection whose
point count no longer matches its state (last section). At the core is `reconcile`, a pure
function: given one page's article in the new store, the same page in the store the vectors
reflect, and the points the collection holds for the page, it says which points to keep, move,
embed and delete. The engine around it does the I/O in four phases, each resumable from the state
file (`state/index_semantic_<born>.json`, the `catchup_*` fields of `embed._EmbedState`):

1. **Plan.** Two sequential streams, the signatures of A's store and T's store, are merged in
   page-id order into a change list (`state/catchup_<born>_<A>_<T>.list`, one line per page that
   needs work), after the safety valve, the disk floor and the base point count have passed.
   Nothing is written before then. A target that changes while a catch-up is pending is planned
   again, and its list is united with every page of the old one.
2. **Apply.** Windows of consecutive listed pages are built and their texts sent for embedding
   while earlier windows are written, strictly in window order: upsert, payload updates, deletes,
   then the checkpoint. Building is two steps: the pages are prepared (articles from both
   stores, the points Qdrant holds, `reconcile`) in blocks, by several threads at once and ahead
   of the window being assembled, and a window then takes the prepared pages in list order and
   reads the vectors of its moves (`_ReadAhead`). So the next windows are built while the
   previous one is written. A payload update writes only the keys that differ, and the points
   that need the same ones are one operation (see the next section).
3. **Verify.** Qdrant is asked what it holds for every listed page (payloads only: a lost write
   leaves a point with the old text hash, revision or flag, and on a renamed page one with no
   `embed_hash`; `_residue` says why that is enough), for a sample of unlisted pages, and
   for the exact point count. A block of pages that disagrees is reconciled again at once and read
   again; a second disagreement refuses. A count that is off with every page right (a lost upsert
   of a brand-new point id, which no payload read can find) applies the whole list once more, and
   a second wrong count refuses. Verify has no checkpoint (see below), and when it is clean the
   catch-up waits `_SETTLE_SECONDS` and counts again before it finishes.
4. **Finish.** The state moves to `applied_snapshot` T and the catch-up fields are cleared.

The apply, the verify and the repair also publish how far they are in `state/semantic_progress.json`
(module `progress`), an advisory file for health that no run reads and a finished run removes.

Non-obvious constraints of the engine:

* **Verify always starts from the first listed page, and `applied_snapshot` moves only after a
  settling wait.** A write acknowledged with `wait=True` can be lost in a power cut until Qdrant
  and the file system flush it (the premise of `embed._verified_checkpoint`). A verify that
  remembered how far it had read would, after such a cut, resume past pages whose confirmed
  writes were lost, and the catch-up would be recorded done over them; for a renamed page that
  leaves vectors made under the old title beside the new text's hash, which the next catch-up
  would trust as sources (the `reconcile` invariant). So a crash in verify costs one more pass,
  and the final recount happens after the flush interval has passed.

* **The diff reads the two stores, never Qdrant, and never page by page.** A merged signature
  pass is a few minutes of sequential reads; per-page lookups or a join of the stores were
  measured at 1.67 TB of disk reads on the reference box. Qdrant is read per listed page only,
  through the `page_id` payload index, so what the collection really holds decides every write.
* **The collection is never recreated, updated or re-aliased.** The alias already points at it
  and keeps its born name (`wikipedia_semantic_<born>`); an HNSW parameter change would rebuild
  every segment. The only writes are upsert, set-payload and delete on points of listed pages.
* **Everything is resumable and idempotent.** The checkpoint moves only after a window's last
  write returned, every write is idempotent (point ids and contents are functions of the text),
  and `reconcile` works from what is held, so a window repeated after a crash costs reads and, at
  most, a few embeddings that were already done.
* **A kept point is written by the keys that differ, and the points that need the same keys are
  one operation.** A page whose text changed leaves most passages kept (vector right, payload
  stale), and a kept point differs from the new payload only by page-level keys (`text_hash`,
  `revision_id`, `disambiguation`), the same on every point of the page. Qdrant applies the
  operations of a request one after another at about a millisecond each, whatever their size
  (1.12.4, 5M points: 256 one-point operations 242 ms, one operation on the same 256 points
  5 ms), so the number of operations is the cost, and the catch-up used one per kept point: on
  the reference box (2026-12-03) kept points were 76% of the points written and 80% of Qdrant's
  write time. A kept point's update is therefore the keys whose stored value differs from the
  new payload (`set_payload` merges, so the rest stays), and the points of a window with the same
  update are one `SetPayloadOperation` of at most `_KEEP_POINTS` points (`KeepGroup`,
  `_Window.add`, `_keep_operations`). The counters still count points, not operations.
* **A kept point written by a full run before `embed_hash` existed stays without it, unless its
  page was renamed.** The hash is a per-point value, so storing it would make every update its own
  operation, which is the cost above. Such a point keeps deriving its hash (the invariant below),
  which stays true after its update, so a finished catch-up leaves exactly the points a full run
  over the new store would write, except that a kept point written by an earlier full run keeps
  deriving its `embed_hash` instead of storing it. Moves and embeds write the whole payload,
  `embed_hash` included. The exception is a page whose title differs from the old store's: there
  the update of a kept legacy point carries its `embed_hash` too (one operation a point, on pages
  that are rare), so that every point of a renamed page carries the hash by construction, which
  is what verify requires of one (`_residue`).
* **The valve counts pages that need real work**: text changed, renamed, added or removed, not
  payload-only changes (a disambiguation flip). A systematic change (parser, sanitizer, title
  rule) touches nearly every page and shows as changed or renamed; a truncated target store shows
  as removed pages, and applying it would delete half the collection.
* **Pages are prepared by several threads, and the windows are still the serial ones.** What a
  page needs is a function of the two stores and of the points Qdrant holds for that page, and
  only its own window's commit changes those, so preparing pages ahead and in parallel changes
  when each page's operations are computed, not what they are. A window takes them one at a
  time in list order and closes at the same two caps as ever, so the windows, their operations
  and so the checkpoints are exactly what one thread building one window at a time would make
  (`_ReadAhead` says why reading several windows ahead is safe).
* **Memory is bounded** (the embed unit has `MemoryMax=2G`): the list is streamed, a window holds
  at most about `_WINDOW_VECTORS` (1,024) vectors (texts to embed plus moves, a few pages over),
  and `windows_queued` windows exist at once: 4 x 1,024 vectors of 1,024 floats held as Python
  lists (about 32 KB each) is about 130 MB. Pages prepared ahead hold texts and payloads but no
  vectors, and there are at most `(2 * builders + 1) * _SCROLL_PAGES` (576) of them.
* **A revision-only change is not listed.** A page whose text, title and disambiguation flag are
  unchanged needs no vector or payload work for search; its points keep the old `revision_id`,
  which no search path reads (the revision shown comes from the article store).
* **Logs and errors carry counts and page ids**, never a title or text (titles are content).
* **A finished catch-up leaves Qdrant busy, and the run does not wait for it.** The rewritten
  segments keep Qdrant's anonymous memory near 16-17 GB until its optimizer has indexed and
  vacuumed them (1 h 53 min to index on 2026-11-29; hours of vacuuming on 2026-12-04, the
  collection `yellow` throughout). Qdrant's 28G cap outside a build absorbs that
  (`wiki-mirror-qdrant.service`), and serving pairs the semantic index as soon as no significant
  unindexed segment is left (`serving._unindexed_points`), so nothing needs the run to stay up.

Non-obvious constraints of `reconcile`:

* **Reuse is keyed on the exact embedded text, not on chunk numbers.** A vector is a function of
  `embed.passage_embedding_text` (title, heading and passage). A heading-aware cut renumbers every
  later chunk when one chunk is inserted, and inside a long section an edit shifts the overlapping
  spans after it, so the chunk number says little about the vector. A new passage therefore takes
  the vector of any point of its page that was embedded from the same text, under any point id.
  A rename changes the title in the text of every passage but one kind, so nothing matches and
  every other passage is embedded. The exception is a passage whose heading is the title ignoring
  case ("Delta" renamed "DELTA", with a section "Delta"): `text.indexed_text.compose_indexed_text`
  leaves the title out there, so the text is the same under both titles and the point is kept
  like any other. A disambiguation-only change leaves every text alone, so only payloads change.
* **The invariant that makes a held point's text known.** A point whose payload has no
  `embed_hash` is a legacy point: the full run wrote it before the field existed, and no catch-up
  ever changes its vector or gives it the hash (a keep update writes payload keys only; an
  overwrite writes a point that carries the hash). It holds chunk `chunk` of the `old` article
  (the store of the collection's `applied_snapshot`), under `old`'s title, and its `text_hash` is
  `old`'s or, once a keep update of the pending catch-up reached it, the target's: a point is kept
  only when its embedded text is the new passage's, so the same vector is right for the new text.
  `_made_from` accepts those two `text_hash` values and derives the text from `old` either way.
  When the catch-up finishes, `applied_snapshot` becomes the target and the invariant holds for
  its store: a legacy point of a listed page was kept (so it carries the target's `text_hash`, and
  the target's chunk is what it was made from), and a legacy point of an unlisted page is of a
  page whose text, title and flag are the same in both stores. A point that carries `embed_hash`
  names its own text, whatever its `text_hash` says. A point that fits neither (a legacy point
  with a foreign `text_hash`) is not a source: nothing about its vector is known, so it is never
  copied. That includes one kept for a target that was superseded when its page changed again,
  or when the target went back to the applied snapshot: it is embedded again (a cost, bounded by
  the pages already applied, and never a wrong vector).
* **What Qdrant holds decides every write.** `reconcile` works from the points really held, not
  from a diff of the stores, so it is correct for a page in any intermediate state: untouched,
  partly applied, fully applied, or reverted to the old text after the target moved on.
* **A page that was partly applied is safe to reconcile again.** A point already overwritten
  carries `embed_hash`, so it is either already right (no operation) or a valid source under its
  true text; a legacy point that was kept already carries the target's `text_hash`, so it is
  recognised as made from that text and, with its payload already right, needs nothing. A point
  whose old content was lost to an overwrite stops being a source, and whatever needed it is
  embedded again: that costs a few embeddings and never puts a wrong vector on a point. Every
  operation is idempotent for the same reason: the destination is a point id, the content is a
  function of the text, and a repeat writes the same bytes.
* **`delta` comes from text, never from what is held.** It is the same on every call for the same
  `(target, old)`, however far the page was applied before, so the engine's running point-count
  total survives a crash and a resume. Point ids are not contiguous (a passage with no text is
  skipped, and chunks past `records.PASSAGE_STRIDE` are dropped), so deletes are the held ids
  that are not new ids, never a count.

The repair (`run_repair`, `embed --repair`) is the same engine pointed at one store instead of
two, for a collection whose point count no longer matches its state. Qdrant 1.12.4 changed the
semantic collection across a graceful restart on 2026-12-04: one segment lost 6,138 deletion
marks (deleted points came back) and, at load, 2,367 points of the newest segment were marked
deleted, so the exact count was 3,771 above the 41,848,746 the catch-up had verified, and the
next month's catch-up would refuse at its base count (`_checked_base`), leaving a full run
(three days) as the only way out. Non-obvious constraints of the repair:

* **It assumes nothing about where the damage is, or what the damaged points say.** The cause
  (Qdrant 1.12.4: a delete applied while a segment is being optimized is never flushed, and a
  later restart gives the point back, with its old vector and, because the payload row is deleted
  durably, an empty payload, yet its entry in the `page_id` payload index) can hit any page ever
  written to. So the sweep visits every page of the store of `applied_snapshot`, in page-id
  order, and every point of the collection once (`_sweep_entries`, `_prepare_sweep_block`): a
  block is `_SWEEP_PAGES` consecutive store pages and every point whose id lies from just after
  the previous store page's passages to its own last one, an unfiltered scroll in id order
  (`_scroll_ids`). It is not a filter on `page_id`, which is a payload read that finds some of the
  damaged points and misses others, and the page of a point is its id's, never its payload's. The
  points of a page the store has no article for ("orphans": a removed page that came back) are
  in some block's range, and are deleted with the pages' extra ids; the ones above the store's
  last page are the tail (`_scan_tail`, deleted by `_delete_tail` once the trip has passed
  them). Nothing is skipped, and a block's last request reads at most `_SCROLL_POINTS` points
  past the range.
* **A point it cannot read is a point of unknown text.** An empty payload, one without the fields a
  full run writes, or one that names another page than the id does (`_held_points`, `lenient`):
  `HeldPoint.text_hash` is None, and `reconcile` neither keeps it nor takes a vector from it. On
  an id that is no passage of the page it is deleted, on one that is it is overwritten (embedded
  again, or moved from a point of the same page that is provably right), and the catch-up, which
  has no such points to read, still refuses on one.
* **`reconcile` with `old` and `target` the same article.** The collection is to hold exactly
  what the store it reflects says, so a point is kept only if its vector is provably made from
  the passage's text (`_made_from`, so legacy points, which carry no `embed_hash`, are kept under
  the D16 rules while their `text_hash` is the article's), and any other point on a new id is
  overwritten: embedded again, or moved from a point of the same page that is provably made from
  the text. A stale copy that came back (an old payload, maybe an old vector) is exactly such a
  point, and is never a source. A held id that is not a new id is deleted.
* **Checkpointed like the apply, with a count from text.** The state gains `repair_*` fields:
  the phase (`sweep`), the checkpoint, and the expected count, the sum of
  `PageOps.passages` over the pages done, which is a function of the store alone and so the same
  on a repeat. A window writes upserts, payload updates and deletes, then moves the checkpoint,
  and every write is idempotent, so a kill anywhere repeats at most a window. A pending repair
  blocks a catch-up (`_resolve`): the collection is neither the one the state describes nor
  done.
* **It ends on the exact count.** After the sweep the exact count must equal the expected one;
  then, as the catch-up does (`_SETTLE_SECONDS`), the repair waits for the writes to reach the
  disk and counts again before it records the new `passages`. A count that is wrong sweeps once
  more, from the first page, and a second wrong count refuses. Beyond the count the sweep is not
  read back; `embed --repair --dry-run` after a repair is that check, and reports no page.
* **Its cost is the interpreter, not Qdrant.** The read half is the catch-up's verify (918,564
  pages in about 5 minutes on 2026-12-04, about 15,000 points a second for a filtered payload
  read), and the unfiltered scroll by id reads the 41.9M points plus the overshoot (about 49M),
  so about an hour of Qdrant's time, spread over the builders; chunking and hashing every article
  in Python is about a millisecond a page (the 1.04 ms of `_BUILDERS`' probe, for a 34 KB
  article), about two hours for the store, paced by the interpreter lock whatever the number of
  threads. Estimates, not a measurement of the whole store: the dry run's own duration is that.
  The writes are the damaged points only.
* **A runaway repair stops, and a wrong store is not swept.** A store whose article count is not
  the state's (`_REPAIR_STORE_TOLERANCE`) is refused before anything is read, and more than
  `_REPAIR_TRIP_POINTS` embeddings or deletions means the store is not the one the vectors were
  made from or is a truncated one, which is a full run, not a repair (`_check_repair_trip`),
  checked for the tail before the first point of it is deleted.
* **It will not write into a Qdrant that loses deletes.** Before anything is written, a run on a
  server older than 1.12.5 refuses (`_require_fixed_qdrant`, docs/DECISIONS.md D18: upgrade
  before repairing), and so does a catch-up: they would be written into the same hole. A dry run
  only warns.

See docs/DESIGN.md section 12.6 and docs/ROADMAP.md, "The semantic catch-up".
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import json
import logging
import math
import os
import random
import re
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from functools import partial
from operator import itemgetter
from pathlib import Path
from typing import IO, Any, Final, Literal, NamedTuple

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException

from wiki_mirror.build import ensure_free_space
from wiki_mirror.config import MirrorConfig
from wiki_mirror.embed import (
    _COUNT_TIMEOUT_SECONDS,
    _OWN_COLLECTION,
    _PROGRESS_SECONDS,
    _UPSERT_POINTS,
    _WINDOWS_QUEUED,
    SEGMENT_DISK_FACTOR,
    SEMANTIC_MAX_SEGMENT_KB,
    SEMANTIC_OPTIMIZATION_THREADS,
    TEXT_FORM,
    Embedder,
    EmbedError,
    EmbedRefused,
    _alias_target,
    _duration,
    _EmbedState,
    _fsync_directory,
    _read_state,
    _refuse_unless_same_vectors,
    _start_requests,
    _write_state,
    checked_vectors,
    collection_name,
    embed_hash,
    embeddable_passages,
    semantic_payload,
    semantic_state_file,
)
from wiki_mirror.index import _UPSERT_ATTEMPTS, _UPSERT_RETRY_SECONDS, chunker_fingerprint
from wiki_mirror.progress import ProgressPublisher
from wiki_mirror.records import (
    PASSAGE_STRIDE,
    Article,
    ArticleSource,
    passage_point_id,
    split_point_id,
)
from wiki_mirror.store import ArticleSignature, ArticleStore, StoreError
from wiki_mirror.text.sanitize import Chunk

__all__ = [
    "CatchUpReport",
    "HeldPoint",
    "KeepGroup",
    "Mode",
    "PageOps",
    "RepairReport",
    "choose_mode",
    "reconcile",
    "run_catch_up",
    "run_repair",
]

logger = logging.getLogger("wiki_mirror.catchup")

#: What `choose_mode` decides: embed everything into a new collection, bring the existing one
#: forward, or leave it be.
Mode = Literal["full", "catch_up", "nothing"]

#: The most that may be added, removed, renamed or changed in text, as a share of the old store's
#: articles, before a catch-up refuses to plan (`_plan`). Measured on the reference box
#: (2026-11-29, M0): 12.25% of the articles changed their text between the October and November
#: snapshots, and October to December is expected at 20% to 25%. A parser, sanitizer or title
#: change touches nearly every article, and a truncated target store shows as mass removal;
#: 40% sits between the two with room either side. No override: past it, the remedy is a full run.
_VALVE_FRACTION: Final = 0.40

#: The embed trip (`_check_trip`): once the passages written so far (`catchup_embedded` +
#: `catchup_moved` + `catchup_kept`, persisted in the state, so a rerun after a trip refuses at
#: once) reach `_TRIP_AFTER_PASSAGES`, refuse if more than `_TRIP_FRACTION` of them needed an
#: embedding. 180,000 is about 20,000 changed pages at M5's 8.9 new passages a changed page
#: (2026-11-29, 30,235 sampled pages, October to November: 32,343 passages on 3,633 changed
#: pages), enough for the ratio to settle. M5 measured 20.3% embedded; 60% is three times that.
#: It catches a change that alters most chunks without changing most pages' text hashes much,
#: which the valve cannot see before any text is cut. The counters also hold the passages of
#: added and renamed pages (every one an embedding); those cluster late in page-id order (new
#: pages have the highest ids) and are a small share (M0: 19,602 added and 1,863 renamed pages
#: against 888,717 changed in text).
_TRIP_AFTER_PASSAGES: Final = 180_000
_TRIP_FRACTION: Final = 0.60

#: How long to wait, after verify is clean and the count right, before the catch-up is recorded
#: as done, so that what verify read is on disk and not only acknowledged. Qdrant flushes its
#: segments every `flush_interval_sec` (default 5 s) and ZFS commits a transaction group every
#: `zfs_txg_timeout` (default 5 s); 60 s is those two with a wide margin. A write acknowledged
#: with `wait=True` can be lost in a power cut until then (the premise of
#: `embed._verified_checkpoint`), and a catch-up that moved `applied_snapshot` over a lost
#: write would carry the loss into every later month. The count is taken again after the wait.
_SETTLE_SECONDS: Final = 60.0

#: Unlisted pages whose points are checked in verify (`_audit_residue`). A sample of this size
#: finds damage on one page in a thousand with high odds and costs a few seconds.
_AUDIT_PAGES: Final = 1_000

#: Most listed pages in one window (the commit unit). A window closes sooner once it holds
#: `_WINDOW_VECTORS` vectors: most changed pages need only a few embeddings, so the full run's 64
#: articles would starve the embedder. Measured on 2026-11-29, an average listed page needed about
#: 2.2 vectors (1,719,115 embedded + 294,610 moved over 918,564 listed pages), so a window closes
#: by vectors at about 460 pages; 1,024 pages is above that, so the vector cap is what usually
#: closes one. (It was 256 with a cap of 32 vectors: ~65,000 windows at ~0.2 s each paced the
#: 3.5 h apply, which used ~0.5 CPU core.)
_WINDOW_PAGES: Final = 1_024

#: A window closes once it holds this many vectors: texts to embed plus vectors read for moves,
#: both held in memory until committed. The 2026-12-01 load test showed the embedding server
#: takes 20 requests at once (5 bge-m3 copies x 4 slots, ~45-50k tokens/s). With the default
#: `embedding_batch` of 8 a 1,024-vector window is 128 requests, so the 4 queued windows keep the
#: semaphore full. Memory:
#: 4 windows x 1,024 vectors of 1,024 floats as Python lists (~32 KB each) is ~130 MB, under the
#: embed unit's `MemoryMax=2G`.
_WINDOW_VECTORS: Final = 1_024

#: Listed pages in a block: the unit one builder thread prepares (`_prepare_block`), whose held
#: points one scroll reads. A window takes pages from the front of the prepared ones and leaves
#: the rest for the next, so the size is no part of what a window holds; it trades the number of
#: scrolls (713 ms each on the reference box, 2026-12-03) against how much is prepared ahead.
_SCROLL_PAGES: Final = 64

#: Builder threads that prepare blocks of pages at once (`_ReadAhead`). Measured on the reference
#: box (2026-12-03, before the keep updates cut the write stage), building took 45 s of every
#: minute, 28 s of it waiting on Qdrant's scrolls (about 40 a minute at 713 ms) and the rest on
#: the store reads, `reconcile` and the moves' retrieve. Qdrant serves reads in parallel and the
#: box, which had no CPU limit that week, was about 85% idle. `reconcile` is pure Python and
#: threads share one interpreter lock: a local probe (2026-12-03, 1,500 articles of 34 KB, warm
#: cache) took 1.04 ms a page on one thread and 1.20 ms on four, so threads overlap the waits and
#: add no CPU. With about 17 s of every 45 that is computing, 45 / 17 = 3 threads keep the
#: interpreter busy; the fourth covers a scroll that is slower than average. More would add
#: memory, not speed.
_BUILDERS: Final = 4

#: Blocks cut and not yet taken by a window, per builder thread: a thread that has finished a
#: block starts the next while the assembler is still on an earlier one. This bounds the pages
#: prepared ahead: `(builders * _BLOCKS_PER_BUILDER + 1) * _SCROLL_PAGES`, 576 pages.
_BLOCKS_PER_BUILDER: Final = 2

#: Name prefix of the builder threads, so a test (or a thread dump) can tell them from the rest.
_BUILD_THREAD_PREFIX: Final = "catchup-build"

#: Points per scroll request. A payload is some 150 bytes, so a request stays a few hundred KB.
_SCROLL_POINTS: Final = 1_000

#: Points per retrieve request: a vector is about 10 KB as JSON, as in `embed._UPSERT_POINTS`.
_RETRIEVE_POINTS: Final = 128

#: Payload operations per `batch_update_points` request, and point ids per delete request.
_PAYLOAD_OPERATIONS: Final = 256
_DELETE_POINTS: Final = 1_000

#: Most points one set-payload operation names. Qdrant's cost is per operation, not per point
#: (module docstring), so the bound is not for speed: it keeps one operation's id list, about
#: 10 KB at 1,024 ids, and so a request of `_PAYLOAD_OPERATIONS` of them, a few MB at worst, from
#: growing with a page of thousands of kept passages (`records.PASSAGE_STRIDE` allows 10,000).
_KEEP_POINTS: Final = 1_024

#: Bytes in the "KB" of Qdrant's `max_segment_size` (1024), and in the "GB" of
#: `build.ensure_free_space` (1024 cubed), as in `maintain._REBUILD_ROOM_GB`.
_QDRANT_KB_BYTES: Final = 1024
_GB_BYTES: Final = 1024**3

#: Free disk, in GB beyond the floor, that a catch-up needs: every rewritten point moves into an
#: appendable segment, and the worst transient is the optimizer vacuuming
#: `SEMANTIC_OPTIMIZATION_THREADS` segments at once, each writing a new segment of up to the cap
#: (`SEGMENT_DISK_FACTOR` times it on disk) before it deletes the old ones. Derived like
#: `maintain._REBUILD_ROOM_GB`, so it follows the cap: about 24.2 GB, 25 rounded up.
_ROOM_GB: Final = math.ceil(
    SEMANTIC_OPTIMIZATION_THREADS
    * SEMANTIC_MAX_SEGMENT_KB
    * _QDRANT_KB_BYTES
    * SEGMENT_DISK_FACTOR
    / _GB_BYTES
)

#: The kinds a change-list line carries. `added`, `removed` and `changed` (text) and `renamed`
#: (title only) and `disambiguation` (flag only) are what the two stores differ by; `recheck` is a
#: page that only the old list of a superseded target named (`_plan`).
_KINDS: Final = ("added", "removed", "changed", "renamed", "disambiguation", "recheck")

#: Kinds that need an embedding or a deletion, counted by the valve. A disambiguation flip only
#: rewrites payloads.
_VALVE_KINDS: Final = ("added", "removed", "changed", "renamed")

#: The phases a pending catch-up's state can be in (`embed._EmbedState.catchup_phase`).
_PHASES: Final = ("apply", "verify")

#: The phase of a pending repair (`embed._EmbedState.repair_phase`): the one sweep over every page.
_SWEEP: Final = "sweep"

#: Store pages in a block of the repair's sweep: the unit a builder prepares, whose range of
#: point ids one scroll reads (`_prepare_sweep_block`). The catch-up's verify read 918,564 listed
#: pages in about 5 minutes on 2026-12-04 in blocks of `_WINDOW_PAGES` (1,024). A block of 512 is
#: about 2,950 points (5.76 a page over the store, 41.85M over 7.27M pages) and four requests of
#: `_SCROLL_POINTS`, of which the last reads about 500 points too many: some 17% over the whole
#: sweep, which a larger block would shrink and a smaller one grow. The pages prepared ahead,
#: `(2 * builders + 1) * 512` (4,608), hold payloads and few operations, since most pages need
#: none.
_SWEEP_PAGES: Final = 512

#: Points a repair may embed, and points it may delete, before it refuses (`_check_repair_trip`),
#: each counted over the whole repair. The damage this was built for was 8,505 points (6,138
#: deletion marks lost and 2,367 points marked deleted, 2026-12-04); 500,000 is sixty times that
#: and about 1% of the collection, some 40 minutes of the embedding server at the rate of the
#: 2026-12-03 catch-up (1.64M passages embedded in about 2 hours). More embeds mean the store is
#: not the one the vectors were made from (every passage then needs a vector), and more deletes
#: that it is a truncated one (every page it lacks is deleted), which is the full run's job. The
#: catch-up's safety valve guards the same two (`_VALVE_FRACTION`). No override.
_REPAIR_TRIP_POINTS: Final = 500_000

#: How far the applied store's article count may be from the one the state recorded when its
#: run completed, as a share of it, before a repair refuses to start: the state's `articles` is
#: the store's count (`_finish`; the full run's own, within the rounding of a step back,
#: `embed._verified_checkpoint`), so a store that differs by more is not the one the vectors
#: reflect, and sweeping it would delete every page it lacks.
_REPAIR_STORE_TOLERANCE: Final = 0.01

#: The first Qdrant release that keeps a delete or a write applied while a segment is being
#: optimized (PRs 5573 and 5585, release 1.12.5; docs/DECISIONS.md D18 chooses 1.12.6, the first
#: hop of the upgrade path). Before it, such a mark carried the segment's own version and was never
#: flushed, so a restart gave the point back with its old vector and an empty payload: a repair or
#: a catch-up run on 1.12.4 writes into the same hole it is meant to close. Compared as a tuple.
_QDRANT_FIXED_VERSION: Final = (1, 12, 5)

#: The prefix and suffix of a change list's file name, `catchup_<born>_<A>_<T>.list`.
_LIST_PREFIX: Final = "catchup_"
_LIST_SUFFIX: Final = ".list"

#: Pages compared between looks at the clock while planning, so the loop does not call it per page.
_PLAN_CLOCK_EVERY: Final = 10_000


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
    #: The payload's `text_hash`: the article text version the passage was cut from. None for a
    #: point whose payload could not be read at all (empty, or not what a full run writes: the
    #: repair meets such points, `_held_points`): what its vector was made from is then unknown,
    #: so it is never kept and never a source (`_made_from`).
    text_hash: int | None
    #: The payload's `embed_hash` (`embed.embed_hash`), or None for a point written before the
    #: field existed, whose embedded text is then inferred (module docstring).
    embed_hash: int | None
    revision_id: int
    #: The payload's `section` (the heading path).
    section: str
    disambiguation: bool


class KeepGroup(NamedTuple):
    """Kept points that need the same payload keys written: one set-payload operation does them.

    A kept point's vector is right and its payload is not; only the keys whose stored value
    differs are named (`set_payload` merges, so the rest stays), and `embed_hash` for a legacy
    point only on a page whose title changed (module docstring).
    """

    #: The keys to write and their new values, the same for every point of the group.
    payload: dict[str, Any]
    #: The points to write them to, ascending.
    point_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PageOps:
    """What one page needs written to bring the collection to the target, and no more.

    Every tuple is in ascending destination point id order (a group of `keep_updates` by its first
    point), so a page's operations are the same on every call and a window's batches are
    reproducible. Nothing here holds a vector: moves name the source point whose vector is to be
    read, and embeds name the text to be sent for one.
    """

    #: The points whose vector is right and whose payload is not, grouped by the keys they need:
    #: a page whose text changed usually has one group (`text_hash`, `revision_id`), a
    #: disambiguation flip one (`revision_id`, `disambiguation`). No vector is read or written.
    keep_updates: tuple[KeepGroup, ...]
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
    #: `|passages(target)|`: how many points the page holds once applied, 0 for a removed page. A
    #: repair's expected count is the sum of these over the store. Not an operation, so not part of
    #: what two `PageOps` are compared by.
    passages: int = field(default=0, compare=False)

    @property
    def needs_work(self) -> bool:
        """Whether the page needs any write: a payload update, an upsert or a delete."""
        return bool(self.keep_updates or self.moves or self.embeds or self.deletes)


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

    * `d` is held and was made from the text `e(n)`: a keep update of the keys whose stored value
      differs from the new payload, and no operation at all when none does (what makes a resume
      cheap and idempotent). A point with no `embed_hash` is compared without that key and is not
      given it: it stays legacy, and `_made_from` goes on deriving its text. The exception is a
      page whose title differs from `old`'s (a passage whose text a rename leaves alone is kept,
      for instance one whose heading is the title in another case): its legacy points are
      given the `embed_hash` with their update, which `_residue` requires of a renamed page.
      The kept points that need the same keys are one `KeepGroup`.
    * else some held point (the source) was made from the text `e(n)`: a move, the destination
      taking the source's vector. Two held points made from one text are equally good sources; the
      lowest id is taken so the result does not depend on the order of `held`.
    * else an embed.

    Moves and embeds write the whole payload, `embed_hash` included, over whatever the destination
    held. Held ids that are not new ids are deleted. A removed page (`target` None) deletes every
    held point and does nothing else.

    The text a held point was made from is its `embed_hash` when it has one; otherwise, when
    `old` exists, the point carries `old`'s or `target`'s `text_hash` and `chunk` is one of `old`'s
    passages, it is `embed.embed_hash(old, that chunk)` (the invariant in the module docstring);
    otherwise it is unknown, and the point is neither kept nor used as a source. A point of unknown
    text sitting on a new id is simply overwritten.

    Why running this again after a partly applied page is safe: see the module docstring. In
    short, an overwritten point names its new text through `embed_hash`, a legacy point that was
    kept carries the target's `text_hash` and so is still recognised, and a point whose old
    content was overwritten is no longer a source, so a vector is never copied from a point that
    no longer holds the text it is believed to.

    Args:
        page_id: The page. Every held point is for this page (a scroll filtered on `page_id`).
        target: The page in the store the collection is being brought to; None if it was removed.
        old: The page in the store of the collection's `applied_snapshot`; None if it did not exist
            there (added since). The very object given as `target` for a repair, whose collection
            is to hold what the store it reflects says: the page is then cut once.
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
    if old is None:
        old_passages: list[tuple[Chunk, str]] = []
    elif old is target:
        # A repair: the same article is both, and cutting it is the work of the whole sweep.
        old_passages = new_passages
    else:
        old_passages = embeddable_passages(old)[0]
    delta = len(new_passages) - len(old_passages)

    held_by_id = {point.point_id: point for point in held}
    if target is None:
        return PageOps((), (), (), tuple(sorted(held_by_id)), delta)

    old_chunks = {chunk.index: chunk for chunk, _ in old_passages}
    # A rename leaves a passage's text alone where the title is not part of it (a heading equal to
    # the title, ignoring case), so such a point is kept; it is then given its `embed_hash`, so
    # that every point of a renamed page carries one (`_residue` requires it).
    renamed = old is not None and old.title != target.title
    # The text each held point was made from, where it is known.
    made_from: dict[int, int] = {}
    # Embedded-text hash -> the lowest id of a held point made from it.
    sources: dict[int, int] = {}
    for point_id in sorted(held_by_id):
        known = _made_from(held_by_id[point_id], old, old_chunks, target.text_hash)
        if known is not None:
            made_from[point_id] = known
            sources.setdefault(known, point_id)

    # The keys a keep update writes -> the points that need exactly those.
    keeps: dict[_GroupKey, list[int]] = {}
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
            if update := _keep_update(
                page_id, held_by_id[destination], payload, store_hash=renamed
            ):
                keeps.setdefault(_group_key(update), []).append(destination)
        elif wanted in sources:
            moves.append((sources[wanted], destination, payload))
        else:
            embeds.append((destination, text, payload))

    deletes = tuple(sorted(point_id for point_id in held_by_id if point_id not in new_ids))
    keep_updates = tuple(KeepGroup(dict(key), tuple(ids)) for key, ids in keeps.items())
    return PageOps(keep_updates, tuple(moves), tuple(embeds), deletes, delta, len(new_passages))


def _made_from(
    point: HeldPoint, old: Article | None, old_chunks: dict[int, Chunk], target_hash: int
) -> int | None:
    """The `embed_hash` of the text a held point's vector was made from, or None if unknown.

    Args:
        point: The held point.
        old: The page in the store of the collection's `applied_snapshot`, or None.
        old_chunks: The chunks of `old`'s passages (`embed.embeddable_passages`) by chunk number.
        target_hash: The `text_hash` of the page in the target store.

    Returns:
        The point's own `embed_hash` when it has one. Otherwise, by the invariant in the module
        docstring, the hash of chunk `point.chunk` of `old` when the point carries `old`'s
        `text_hash` (the full run's point, untouched) or `target_hash` (a legacy point that a keep
        update of this catch-up reached: its vector is still the one made from `old`'s chunk,
        which was the new passage's text when it was kept). This is what lets a window repeated
        after a crash, a repair, or the whole list applied again recognise the points it already
        kept, instead of embedding them again. None for anything else: such a point's vector is
        never trusted.
    """
    if point.embed_hash is not None:
        return point.embed_hash
    if old is None or point.text_hash not in (old.text_hash, target_hash):
        return None
    chunk = old_chunks.get(point.chunk)
    return None if chunk is None else embed_hash(old, chunk)


def _stored_payload(page_id: int, point: HeldPoint) -> dict[str, Any]:
    """The payload a held point has, rebuilt from its fields, to compare with a new payload.

    Same keys as `embed.semantic_payload`, except that a legacy point has no `embed_hash` key.
    `_keep_update` is what decides, key by key, which of them a kept point needs written.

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


#: What identifies a keep update's keys, so that equal ones can be grouped: the payload's items,
#: sorted by key.
type _GroupKey = tuple[tuple[str, Any], ...]


def _group_key(update: Mapping[str, Any]) -> _GroupKey:
    """The hashable identity of a keep update's keys and values, independent of their order."""
    return tuple(sorted(update.items()))


def _keep_update(
    page_id: int, point: HeldPoint, payload: dict[str, Any], *, store_hash: bool = False
) -> dict[str, Any]:
    """The keys of a kept point's payload that must be written to make it the new payload.

    A key is written when the stored value differs from the new one. `embed_hash` is left out for a
    legacy point unless `store_hash`: it stays legacy, and goes on deriving its hash from the
    invariant in the module docstring, so that a page's points differ from their new payloads in
    the same keys and can be written by one operation. For a point that carries it, `embed_hash`
    equals the new one (the point was kept because it does), so it is never among the keys either.

    Args:
        page_id: The page every held point belongs to.
        point: The held point, made from the text of the new passage whose payload this is.
        payload: The new payload (`embed.semantic_payload`), the full one.
        store_hash: Write `embed_hash` to a legacy point too: the page's title changed, and every
            point of a renamed page is to carry one (`reconcile`).

    Returns:
        The keys to write and their new values; empty when the point needs no operation. Never
        carries a key the point's stored payload already has with that value.
    """
    stored = _stored_payload(page_id, point)
    return {
        key: value
        for key, value in payload.items()
        if (key != "embed_hash" or store_hash) and stored.get(key) != value
    }


# -- choosing the mode ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Resolved:
    """The semantic collection a catch-up works on, and the state file that describes it."""

    #: The concrete collection the alias `wikipedia_semantic` points at.
    name: str
    #: Its born tag: the `<born>` of `name`, which also names its state file.
    born: str
    state: _EmbedState
    state_path: Path


def choose_mode(
    config: MirrorConfig, client: QdrantClient, target_store: ArticleSource, *, full: bool
) -> Mode:
    """Decide whether the semantic index needs a full run, a catch-up, or nothing.

    The first row that applies wins:

    1. `full` (the operator's `--full`): `"full"`.
    2. `wikipedia_semantic_<T>` exists with an incomplete state: `"full"`, which resumes that
       explicit full run.
    3. The alias `wikipedia_semantic` is not set: `"full"`, the first run.
    4. The alias's collection has no readable, complete state: refuse.
    5. Its vectors were made with other settings than the configuration's: refuse.
    6. A repair of it is pending (started and not finished; `embed --repair` is the way out):
       refuse, because the collection is not what its state says until the repair finishes.
    7. Its `applied_snapshot` is later than T (the keyword index was rolled back): refuse.
    8. It reflects T and no catch-up is pending: `"nothing"`.
    9. The article store of its `applied_snapshot` does not open: refuse.
    10. Otherwise `"catch_up"`.

    Args:
        config: Service settings (`data_dir`, `snapshot_identifier`, the embedding settings).
        client: A Qdrant client for the loopback server.
        target_store: The store of T, the snapshot the keyword index serves.
        full: The operator asked for a full run.

    Returns:
        What to run.

    Raises:
        EmbedRefused: Rows 4, 5, 6, 7 and 9. The message names the way out, usually `embed --full`.
    """
    tag = target_store.snapshot.tag
    if full:
        return "full"
    if client.collection_exists(collection_name(tag)):
        own = _read_state(semantic_state_file(config.data_dir, tag), tag)
        if own is not None and not own.complete:
            return "full"
    if _alias_target(client) is None:
        return "full"
    state = _resolve(config, client, tag).state
    if state.applied_snapshot == tag and not state.catchup_target:
        return "nothing"
    _open_old_store(config, state.applied_snapshot).close()
    return "catch_up"


def _resolve(config: MirrorConfig, client: QdrantClient, tag: str) -> _Resolved:
    """The collection the alias points at and its state, if a catch-up to `tag` may use them.

    The rows 4 to 7 of `choose_mode`, shared with `run_catch_up` so a catch-up started without
    `choose_mode` is held to the same conditions. A pending repair is row 6, between the settings
    row and the rollback row: the collection is not what its state describes until the repair
    finishes.

    Raises:
        EmbedRefused: There is no alias, the collection is not one this stage created, its state
            is unreadable or not complete, its settings differ from the configuration's, a repair
            of it is pending, or it reflects a snapshot later than `tag`.
    """
    resolved = _resolve_collection(config, client)
    state = resolved.state
    if state.repair_phase:
        msg = (
            f"a repair of {resolved.name} is pending (it was started and not finished), and the "
            "collection is not what its state says until it is; run `embed --repair` to finish it"
        )
        raise EmbedRefused(msg)
    # Snapshot tags are `YYYYMMDD`, which compare as dates do.
    if state.applied_snapshot > tag:
        msg = (
            f"{resolved.name} reflects snapshot {state.applied_snapshot}, later than the {tag} "
            "the keyword index serves (it was rolled back); run `embed --full` to rebuild from it"
        )
        raise EmbedRefused(msg)
    return resolved


def _resolve_collection(config: MirrorConfig, client: QdrantClient) -> _Resolved:
    """The collection the alias points at and its state, if anything may be done to them.

    The rows 4 and 5 of `choose_mode`, which a repair needs as much as a catch-up: the collection
    is one this stage created, its run is complete, and its vectors were made with the settings
    the configuration has now.

    Raises:
        EmbedRefused: There is no alias, the collection is not one this stage created, its state
            is unreadable or not complete, or its settings differ from the configuration's.
    """
    name = _alias_target(client)
    if name is None:
        msg = (
            "there is no semantic collection to bring forward (the alias is not set); "
            "run `embed --full`"
        )
        raise EmbedRefused(msg)
    found = _OWN_COLLECTION.fullmatch(name)
    state = None
    state_path = semantic_state_file(config.data_dir, found[1] if found else "")
    if found is not None:
        state = _read_state(state_path, found[1])
    if state is None or not state.complete or not state.applied_snapshot:
        msg = (
            f"{name} has no readable, complete state ({state_path.name}), so what its vectors "
            "reflect is unknown; run `embed --full`"
        )
        raise EmbedRefused(msg)
    wanted = _EmbedState(
        born=state.born,
        last_page_id=-1,
        articles=0,
        passages=0,
        over_stride=0,
        empty=0,
        complete=False,
        chunker=chunker_fingerprint(),
        model=config.embedding_model,
        dimensions=config.embedding_dimensions,
        text_form=TEXT_FORM,
    )
    try:
        _refuse_unless_same_vectors(state, wanted, name, state_path)
    except EmbedError as exc:
        msg = f"{exc}; `embed --full` builds a new collection with the current settings"
        raise EmbedRefused(msg) from exc
    return _Resolved(name, state.born, state, state_path)


def _open_old_store(config: MirrorConfig, applied: str) -> ArticleStore:
    """Open the article store of the snapshot the collection reflects.

    The catch-up reads the old text from it, to tell which held point was made from which
    passage (`reconcile`) and what changed. It is required: with no weaker fallback, a missing
    store means a full run.

    Args:
        config: Service settings.
        applied: The collection's `applied_snapshot`.

    Returns:
        The store, read-only; the caller closes it.

    Raises:
        EmbedRefused: No complete store of that snapshot is under `data_dir`.
    """
    # Imported here, not at the top, as in `embed.open_source_store`: `serving` follows the
    # semantic alias and so imports `embed`.
    from wiki_mirror.serving import open_store_for_snapshot

    try:
        return open_store_for_snapshot(config, applied)
    except StoreError as exc:
        msg = (
            f"the article store of snapshot {applied}, which the semantic collection reflects, "
            f"cannot be opened ({exc}); a catch-up needs it to tell what changed, so run "
            "`embed --full`"
        )
        raise EmbedRefused(msg) from exc


# -- the report -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class CatchUpReport:
    """What a catch-up did, or on a dry run would do: counts only, nothing about any page."""

    #: `"catch_up"`, or `"nothing"` when the collection already reflects the target.
    mode: Mode
    #: The snapshot tag the collection is brought to.
    target: str
    #: The snapshot tag the collection reflected when the run began.
    applied: str
    #: Listed pages by kind (`_KINDS`); empty when nothing was planned.
    listed: dict[str, int]
    #: Vectors embedded, vectors moved to another point id, points kept under their id with a new
    #: payload, and points deleted. Cumulative over every run of this catch-up, as the state holds.
    embedded: int
    moved: int
    kept: int
    deleted: int
    #: The exact number of points in the collection: at the end of the run, or before it on a
    #: dry run.
    passages: int
    #: Seconds this run took, by the injected clock.
    seconds: float
    #: Nothing was written.
    dry_run: bool


def _report(
    state: _EmbedState,
    target: str,
    applied: str,
    listed: dict[str, int],
    passages: int,
    seconds: float,
    *,
    dry_run: bool,
) -> CatchUpReport:
    """A report of a catch-up that planned or ran, with the counters the state holds."""
    return CatchUpReport(
        mode="catch_up",
        target=target,
        applied=applied,
        listed=dict(listed),
        embedded=state.catchup_embedded,
        moved=state.catchup_moved,
        kept=state.catchup_kept,
        deleted=state.catchup_deleted,
        passages=passages,
        seconds=seconds,
        dry_run=dry_run,
    )


# -- the change list ------------------------------------------------------------------------------


class _Entry(NamedTuple):
    """One line of the change list: a page that needs work."""

    page_id: int
    #: One of `_KINDS`.
    kind: str
    #: The page's `text_hash`, `revision_id` and disambiguation flag in the target store; None
    #: when the page is not in it. The payload of every point of a listed page ends up with
    #: exactly these (`index.passage_payload`), so verify can judge a page from its points'
    #: payloads without reading either store, a renamed or flag-only page included (its
    #: `text_hash` does not change, but its revision and flag do, or its embed hash does).
    target_hash: int | None
    target_revision: int | None
    target_disambiguation: bool | None
    #: The repair's sweep only (`_sweep_entries`): the page id of the store page before this one,
    #: or the checkpoint it resumed after, so that the block this page opens reads every point
    #: from just after it, those of pages the store does not have included. -1 in a change list.
    after: int = -1


@dataclass(frozen=True)
class _ListHeader:
    """The first line of a change list: which catch-up it belongs to and how big it is."""

    #: The snapshot tag the collection reflected when the list was planned (A).
    applied: str
    #: The snapshot tag it is brought to (T).
    target: str
    #: Listed pages by kind.
    counts: dict[str, int]
    #: The unlisted pages verify audits, ascending (`_AUDIT_PAGES`, chosen by the plan).
    audit: tuple[int, ...]

    @property
    def total(self) -> int:
        """The number of listed pages."""
        return sum(self.counts.values())

    def as_json(self) -> str:
        """The header line, without its newline."""
        return json.dumps(
            {
                "applied": self.applied,
                "target": self.target,
                "counts": self.counts,
                "audit": list(self.audit),
            }
        )


def _list_path(data_dir: Path, born: str, applied: str, target: str) -> Path:
    """Where the change list of the catch-up `applied` to `target` of collection `born` lives."""
    return data_dir / "state" / f"{_LIST_PREFIX}{born}_{applied}_{target}{_LIST_SUFFIX}"


def _read_header(path: Path, applied: str, target: str) -> _ListHeader:
    """Read a change list's header and check it belongs to the catch-up `applied` to `target`.

    Raises:
        EmbedRefused: The file is missing or unreadable, or names another catch-up. A pending
            catch-up cannot go on without its list: which pages hold new text is not recorded
            anywhere else.
    """
    try:
        with path.open("r", encoding="utf-8") as lines:
            raw = json.loads(lines.readline())
        header = _ListHeader(
            applied=str(raw["applied"]),
            target=str(raw["target"]),
            counts={str(kind): int(count) for kind, count in raw["counts"].items()},
            audit=tuple(int(page_id) for page_id in raw["audit"]),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        msg = (
            f"the change list {path.name} of the pending catch-up is missing or unreadable, and "
            "without it the pages already rewritten cannot be found; run `embed --full`"
        )
        raise EmbedRefused(msg) from exc
    if header.applied != applied or header.target != target:
        msg = f"the change list {path.name} is for another catch-up; run `embed --full`"
        raise EmbedRefused(msg)
    return header


def _iter_list(path: Path, after: int = -1) -> Generator[_Entry]:
    """Stream the listed pages with a page id above `after`, in ascending order.

    Never holds more than a line: the list has about a million lines on the real corpus and the
    embed unit's memory is capped. The caller closes the generator (`contextlib.closing`) when it
    stops early.

    Raises:
        EmbedRefused: A line cannot be read or the ids do not ascend: the file is damaged.
    """
    previous = -1
    with path.open("r", encoding="utf-8") as lines:
        next(lines, None)  # the header
        for line in lines:
            try:
                page, kind, digest, revision, flag = line.split()
                page_id = int(page)
                if kind not in _KINDS or page_id <= previous or flag not in ("0", "1", "-"):
                    # One handler below for every way a line can be wrong.
                    raise ValueError(kind)
                previous = page_id
                if page_id <= after:
                    continue
                entry = _Entry(
                    page_id,
                    kind,
                    None if digest == "-" else int(digest),
                    None if revision == "-" else int(revision),
                    None if flag == "-" else flag == "1",
                )
            except ValueError as exc:
                msg = f"the change list {path.name} is damaged; run `embed --full`"
                raise EmbedRefused(msg) from exc
            yield entry


def _count_through(path: Path, last_page_id: int) -> int:
    """How many listed pages have a page id at or below `last_page_id` (progress after a resume)."""
    count = 0
    with contextlib.closing(_iter_list(path)) as entries:
        for entry in entries:
            if entry.page_id > last_page_id:
                break
            count += 1
    return count


def _publish_list(path: Path, header: _ListHeader, body: Path, scratch: Path) -> None:
    """Write the change list atomically and durably.

    The header then the body's lines, the file fsynced, renamed into place, and the directory
    fsynced so the rename itself survives a power cut: the state names this list next, and a
    state that outlived a list that did not would leave a pending catch-up nobody can resume.

    Args:
        path: The list's final name.
        header: Its first line.
        body: The entries, written while the plan ran (the header's counts and audit sample are
            known only at its end).
        scratch: Where the file is assembled before the rename.
    """
    with scratch.open("w", encoding="utf-8") as out, body.open("r", encoding="utf-8") as lines:
        out.write(header.as_json() + "\n")
        shutil.copyfileobj(lines, out)
        out.flush()
        os.fsync(out.fileno())
    scratch.replace(path)
    _fsync_directory(path.parent)


# -- the plan -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    """What the merge of the two stores found."""

    counts: dict[str, int]
    #: The unlisted pages chosen for the audit, in no particular order.
    audit: list[int]
    #: The articles in the old store.
    old_total: int


def _classify(
    old: ArticleSignature | None, new: ArticleSignature | None, *, rechecked: bool
) -> str | None:
    """The kind of work a page needs, or None if it needs none.

    Args:
        old: The page's signature in the store of the snapshot the collection reflects.
        new: Its signature in the target store.
        rechecked: The page is in the list of a superseded target (`_plan`).

    Returns:
        One of `_KINDS`; None for a page the two stores agree on in text, title and flag. That
        includes a page whose revision id alone differs (module docstring).
    """
    if old is None and new is None:
        return "recheck"
    if old is None:
        return "added"
    if new is None:
        return "removed"
    if old.text_hash != new.text_hash:
        return "changed"
    if old.title != new.title:
        return "renamed"
    if old.is_disambiguation != new.is_disambiguation:
        return "disambiguation"
    return "recheck" if rechecked else None


def _merged(
    old_store: ArticleStore, target_store: ArticleStore, listed: Iterator[int]
) -> Iterator[tuple[int, ArticleSignature | None, ArticleSignature | None, bool]]:
    """Merge the two stores' signatures and a list of page ids, by page id, one page at a time.

    Three ascending streams read once each, sequentially: the measured way to diff the stores
    (module docstring). Nothing is held but the heads of the streams.

    Args:
        old_store: The store of the snapshot the collection reflects.
        target_store: The target store.
        listed: Ascending page ids of a superseded catch-up's list.

    Yields:
        `(page id, old signature or None, new signature or None, in the listed ids)`.
    """
    streams: tuple[Iterator[tuple[int, str, ArticleSignature | None]], ...] = (
        ((sig.page_id, "old", sig) for sig in old_store.iter_signatures()),
        ((sig.page_id, "new", sig) for sig in target_store.iter_signatures()),
        ((page_id, "listed", None) for page_id in listed),
    )
    merged = heapq.merge(*streams, key=itemgetter(0))
    for page_id, group in itertools.groupby(merged, key=itemgetter(0)):
        old = new = None
        rechecked = False
        for _, source, signature in group:
            if source == "old":
                old = signature
            elif source == "new":
                new = signature
            else:
                rechecked = True
        yield page_id, old, new, rechecked


def _plan(
    old_store: ArticleStore,
    target_store: ArticleStore,
    tag: str,
    old_list: Path | None,
    body: Path | None,
    clock: Callable[[], float],
    progress_seconds: float,
) -> _Plan:
    """Compare the two stores and write the pages that need work to `body`, one line each.

    A page is listed when its text changed, it was renamed, added, removed or flipped
    disambiguation, or it is in `old_list` (the list of the target this one supersedes) without
    being in the diff: Qdrant may hold the old target's text for it, so it is rechecked
    (kind `recheck`). The unlisted pages present in both stores feed a reservoir sample of
    `_AUDIT_PAGES`, seeded by the target's tag so a re-plan of the same stores audits the same
    pages. Runs in a thread; it is minutes of sequential reads.

    Args:
        old_store: The store of the snapshot the collection reflects.
        target_store: The target store.
        tag: The target's snapshot tag (the sample's seed).
        old_list: The superseded list, or None.
        body: Where to write the entries; None writes nothing (a dry run).
        clock: Monotonic seconds, for progress lines.
        progress_seconds: Seconds between progress lines.

    Returns:
        The counts, the audit sample and the old store's article count.

    Raises:
        EmbedRefused: `old_list` is damaged.
    """
    counts = dict.fromkeys(_KINDS, 0)
    sample: list[int] = []
    unlisted = old_total = compared = 0
    rng = random.Random(tag)  # noqa: S311 - a reproducible audit sample, not a secret
    listed_ids = (
        (entry.page_id for entry in _iter_list(old_list)) if old_list is not None else iter(())
    )
    last_look = clock()
    sink: AbstractContextManager[IO[str] | None] = (
        body.open("w", encoding="utf-8") if body is not None else contextlib.nullcontext()
    )
    with sink as out:
        for page_id, old, new, rechecked in _merged(old_store, target_store, listed_ids):
            compared += 1
            if old is not None:
                old_total += 1
            if compared % _PLAN_CLOCK_EVERY == 0 and clock() - last_look >= progress_seconds:
                last_look = clock()
                logger.info("catch-up plan: %d pages compared", compared)
            kind = _classify(old, new, rechecked=rechecked)
            if kind is None:
                # Present in both stores and the same: a candidate for the audit. Algorithm R:
                # the n-th candidate replaces a random sample member with probability k/n.
                unlisted += 1
                if len(sample) < _AUDIT_PAGES:
                    sample.append(page_id)
                elif (slot := rng.randrange(unlisted)) < _AUDIT_PAGES:
                    sample[slot] = page_id
                continue
            counts[kind] += 1
            if out is not None:
                target = (
                    "- - -"
                    if new is None
                    else f"{new.text_hash} {new.revision_id} {int(new.is_disambiguation)}"
                )
                out.write(f"{page_id} {kind} {target}\n")
    return _Plan(counts, sample, old_total)


def _check_valve(plan: _Plan, applied: str, tag: str) -> None:
    """Refuse a plan that needs real work on more than `_VALVE_FRACTION` of the old articles.

    Counts the kinds in `_VALVE_KINDS`: pages whose text changed, that were renamed (every
    passage embeds the title), added or removed. A disambiguation flip is payload-only and not
    counted; neither is a `recheck`, which exists only because an earlier target touched the page.

    Raises:
        EmbedRefused: Over the valve. Nothing has been written; the message holds counts.
    """
    needing = sum(plan.counts[kind] for kind in _VALVE_KINDS)
    if needing > _VALVE_FRACTION * max(plan.old_total, 1):
        msg = (
            f"{needing} of the {plan.old_total} articles of snapshot {applied} were changed in "
            f"text, renamed, added or removed by snapshot {tag}, more than the "
            f"{_VALVE_FRACTION:.0%} a month's edits explain; a change this large usually means "
            "the parser or the store changed, not Wikipedia, so nothing was written. Run "
            "`embed --full`"
        )
        raise EmbedRefused(msg)


def _exact_count(client: QdrantClient, name: str) -> int:
    """The exact number of points in the collection (26 s on 41 million points)."""
    result = _retried(
        partial(client.count, collection_name=name, exact=True, timeout=_COUNT_TIMEOUT_SECONDS),
        "count",
    )
    return int(result.count)


def _checked_base(client: QdrantClient, name: str, state: _EmbedState) -> int:
    """The collection's exact point count, which must equal what the state says it holds.

    Raises:
        EmbedRefused: It does not: the index was damaged after its run completed (a lost write,
            a point deleted by hand, deleted points that came back when Qdrant restarted), and
            a catch-up built on it would carry the damage forward (docs/DESIGN.md section 12.7,
            "the audit fails"). The message names both numbers and the way out: the repair
            (`run_repair`) brings the collection back to what its state says in hours, a full run
            in days.
    """
    count = _exact_count(client, name)
    if count != state.passages:
        msg = (
            f"{name} holds {count} points but its state says {state.passages}; the collection "
            "was changed or damaged since its run completed, so it cannot be brought forward. "
            "Run `embed --repair --dry-run` to see what is wrong, then `embed --repair` to "
            "fix it, or `embed --full`"
        )
        raise EmbedRefused(msg)
    return count


def _require_fixed_qdrant(client: QdrantClient, what: str, *, dry_run: bool) -> None:
    """Refuse to write to a Qdrant older than `_QDRANT_FIXED_VERSION`, whose deletes can be lost.

    Reads the server's version (`client.info()`). A write run on 1.12.4 is the case D18 forbids:
    its deletes and updates applied during an optimization are not flushed, so the damage the run
    repairs is made again at the next restart ("upgrade before repairing", docs/DECISIONS.md
    D18). A version this cannot read is refused too: the guard exists for a server nobody has
    vouched for. A dry run writes nothing, so it goes ahead and only warns, since its report is
    the way to see the damage before the upgrade.

    Args:
        client: A Qdrant client.
        what: The run, for the message: "repair" or "catch-up".
        dry_run: The run writes nothing; warn instead of refusing.

    Raises:
        EmbedRefused: The version is below `_QDRANT_FIXED_VERSION`, or is not `major.minor.patch`.
    """
    version = str(_retried(client.info, "version").version)
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    fixed = ".".join(str(part) for part in _QDRANT_FIXED_VERSION)
    if match is not None and tuple(int(part) for part in match.groups()) >= _QDRANT_FIXED_VERSION:
        return
    reason = (
        f"Qdrant is {version!r}, older than {fixed}, which loses deletes and updates applied "
        "while a segment is optimized (docs/DECISIONS.md D18)"
        if match is not None
        else f"Qdrant reports the version {version!r}, which is not major.minor.patch, so it "
        f"cannot be told to be {fixed} or newer (docs/DECISIONS.md D18)"
    )
    if dry_run:
        logger.warning("%s: %s; this dry run writes nothing, a real run would refuse", what, reason)
        return
    msg = f"a {what} would write into a Qdrant that cannot keep it: {reason}. Upgrade Qdrant first"
    raise EmbedRefused(msg)


async def _plan_and_write(
    config: MirrorConfig,
    client: QdrantClient,
    resolved: _Resolved,
    target_store: ArticleStore,
    old_store: ArticleStore,
    tuning: _Tuning,
    list_path: Path,
    *,
    dry_run: bool,
) -> tuple[_ListHeader, _EmbedState]:
    """Plan the catch-up and, unless `dry_run`, write its change list and then its state.

    The disk floor and the base count come first: they are cheap and the plan is not. The plan
    writes its lines to a scratch file; the valve is checked at its end, so a refused plan leaves
    nothing behind. The list is renamed into place before the state names it, so a crash between
    the two leaves a list nobody points at, which the next plan overwrites. When a catch-up to
    another target is pending, the plan is a re-plan (module docstring): the base count is the one
    recorded before anything was written, since the collection now holds partly applied text, and
    the superseded list is deleted once the new state is in place.

    Returns:
        The header of the list, and the state to carry on from (the new pending state, or the old
        one on a dry run).

    Raises:
        EmbedRefused: The valve, a base count that is not the state's, or a superseded list that
            is missing.
        BuildError: The disk is below the floor and the room the rewritten segments need.
    """
    state = resolved.state
    applied, tag = state.applied_snapshot, target_store.snapshot.tag
    ensure_free_space(
        config.data_dir,
        config.min_free_disk_gb,
        f"the catch-up of {resolved.name}",
        room_gb=_ROOM_GB,
    )
    old_list: Path | None = None
    if state.catchup_target:
        old_list = _list_path(config.data_dir, resolved.born, applied, state.catchup_target)
        _read_header(old_list, applied, state.catchup_target)
        if state.catchup_base < 0:
            msg = f"{resolved.name} has a catch-up pending but no base count; run `embed --full`"
            raise EmbedRefused(msg)
        base = state.catchup_base
        logger.info(
            "catch-up %s: the target moved from %s to %s before the catch-up finished; planning "
            "again, keeping every page of the earlier list",
            resolved.name,
            state.catchup_target,
            tag,
        )
    else:
        base = await asyncio.to_thread(_checked_base, client, resolved.name, state)
    body = list_path.with_name(list_path.name + ".body")
    scratch = list_path.with_name(list_path.name + ".tmp")
    try:
        plan = await asyncio.to_thread(
            _plan,
            old_store,
            target_store,
            tag,
            old_list,
            None if dry_run else body,
            tuning.clock,
            tuning.progress_seconds,
        )
        logger.info(
            "catch-up %s: %s -> %s lists %s",
            resolved.name,
            applied,
            tag,
            ", ".join(f"{count} {kind}" for kind, count in plan.counts.items()),
        )
        _check_valve(plan, applied, tag)
        header = _ListHeader(applied, tag, plan.counts, tuple(sorted(plan.audit)))
        if dry_run:
            return header, state
        _publish_list(list_path, header, body, scratch)
    finally:
        body.unlink(missing_ok=True)
        scratch.unlink(missing_ok=True)
    planned = replace(
        state,
        catchup_target=tag,
        catchup_phase="apply",
        catchup_last_page_id=-1,
        catchup_base=base,
        catchup_expected=base,
        catchup_embedded=0,
        catchup_moved=0,
        catchup_kept=0,
        catchup_deleted=0,
    )
    _write_state(resolved.state_path, planned)
    if old_list is not None:
        old_list.unlink(missing_ok=True)
    return header, planned


# -- Qdrant calls ---------------------------------------------------------------------------------


def _retried[T](call: Callable[[], T], what: str) -> T:
    """Call a Qdrant operation, trying again when it fails in transport.

    The way `index._upsert` does it, for every operation of the catch-up: they are all idempotent
    (reads, and writes whose point ids and contents are functions of the text), and only a
    transport failure (`ResponseHandlingException`: Qdrant unreachable, or blocked past the
    client's timeout while its optimizer holds the segments) is retried. A refusal
    (`UnexpectedResponse`) is a real error and propagates at once. The last try is not guarded.

    Args:
        call: The operation, with its arguments bound.
        what: Its name, for the log line.

    Raises:
        ResponseHandlingException: Every try failed in transport. The checkpoint is intact.
    """
    for attempt in range(1, _UPSERT_ATTEMPTS):
        try:
            return call()
        except ResponseHandlingException:
            logger.warning(
                "catch-up: %s try %d of %d failed in transport; retrying in %.0f s",
                what,
                attempt,
                _UPSERT_ATTEMPTS,
                _UPSERT_RETRY_SECONDS,
            )
            time.sleep(_UPSERT_RETRY_SECONDS)
    return call()


def _scroll_pages(
    client: QdrantClient, name: str, page_ids: Sequence[int], fields: bool | list[str]
) -> dict[int, list[tuple[int, dict[str, Any]]]]:
    """The points the collection holds for some pages, by page: a filtered scroll, no vectors.

    A filter on the `page_id` payload index, so only these pages' points are read.

    Args:
        client: A Qdrant client.
        name: The collection.
        page_ids: The pages.
        fields: The payload keys to read (`page_id` among them), or True for the whole payload.

    Returns:
        `page_id -> [(point id, payload)]`; a page with no points is absent.

    Raises:
        EmbedRefused: A point has no readable `page_id`.
    """
    condition = models.Filter(
        must=[models.FieldCondition(key="page_id", match=models.MatchAny(any=list(page_ids)))]
    )
    found: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    offset: models.ExtendedPointId | None = None
    while True:
        points, offset = _retried(
            partial(
                client.scroll,
                collection_name=name,
                scroll_filter=condition,
                limit=_SCROLL_POINTS,
                offset=offset,
                with_payload=fields,
                with_vectors=False,
            ),
            "scroll",
        )
        for record in points:
            payload = dict(record.payload or {})
            try:
                page_id = int(payload["page_id"])
            except (KeyError, TypeError, ValueError) as exc:
                msg = "a point of the semantic collection has no page id; run `embed --full`"
                raise EmbedRefused(msg) from exc
            found.setdefault(page_id, []).append((int(record.id), payload))
        if offset is None:
            return found


def _scroll_ids(
    client: QdrantClient,
    name: str,
    first_page: int,
    last_page: int | None,
    fields: bool | list[str],
) -> dict[int, list[tuple[int, dict[str, Any]]]]:
    """The points the collection holds for the pages `first_page` to `last_page`, found by id.

    The repair's read (`_prepare_sweep_block`): an unfiltered scroll in point-id order, which is
    what Qdrant returns without an `order_by`, from the first id of `first_page` and stopped at the
    first id past the last of `last_page` (the request that crosses it reads up to
    `_SCROLL_POINTS` points more than the range holds, about 17% over the whole sweep). A point's
    page is its id's (`records.split_point_id`), never its payload's, and nothing is asked of the
    payload index: Qdrant 1.12.4 gave deleted points back on a restart with an empty payload but
    with their entry in that index (2026-12-04), so a filter on `page_id` finds some of the
    damaged points and not others, where an id range finds every one. No vectors.

    Args:
        client: A Qdrant client.
        name: The collection.
        first_page: The lowest page id read.
        last_page: The highest page id read, or None for no upper bound (the sweep's tail).
        fields: The payload keys to read, or True for the whole payload, or False for none. A
            payload may come back empty whatever is asked (a point that lost it).

    Returns:
        `page_id -> [(point id, payload)]`, ascending by id; a page with no points is absent.

    Raises:
        EmbedRefused: A point id is not a whole number, or the points do not come back in
            ascending id order: the page of a point could not be known, or the stop would be
            wrong. Neither is a collection this stage made.
    """
    first_id = passage_point_id(first_page, 0)
    last_id = None if last_page is None else passage_point_id(last_page, PASSAGE_STRIDE - 1)
    found: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    offset: models.ExtendedPointId | None = first_id
    previous = first_id - 1
    while True:
        points, offset = _retried(
            partial(
                client.scroll,
                collection_name=name,
                limit=_SCROLL_POINTS,
                offset=offset,
                with_payload=fields,
                with_vectors=False,
            ),
            "scroll",
        )
        for record in points:
            try:
                point_id = int(record.id)
            except (TypeError, ValueError) as exc:
                msg = "a point of the semantic collection has an id that is not a number"
                raise EmbedRefused(msg) from exc
            if point_id <= previous:
                msg = "the semantic collection's points did not come back in id order"
                raise EmbedRefused(msg)
            previous = point_id
            if last_id is not None and point_id > last_id:
                return found
            page_id, _ = split_point_id(point_id)
            found.setdefault(page_id, []).append((point_id, dict(record.payload or {})))
        if offset is None:
            return found


def _held_points(
    page_id: int, points: Sequence[tuple[int, dict[str, Any]]], *, lenient: bool = False
) -> list[HeldPoint]:
    """The points a full scroll returned for a page, as `reconcile` takes them.

    Args:
        page_id: The page.
        points: `(point id, payload)` of every point held for it.
        lenient: A point whose payload cannot be read becomes a point of unknown text
            (`HeldPoint.text_hash` None) instead of a refusal: the repair is for exactly the points
            that came back with an empty payload, or with one that is not this page's, and
            `reconcile` deletes such a point where its id is not a passage and overwrites it where
            it is.

    Raises:
        EmbedRefused: Not `lenient`, and a payload lacks a field the full run always writes: the
            collection is not what this catch-up was built for.
    """
    held: list[HeldPoint] = []
    for point_id, payload in points:
        try:
            # Where the page is the id's and not the payload's (the repair), a payload that says
            # another page is not this point's own, and is as unreadable as an empty one.
            if lenient and int(payload["page_id"]) != page_id:
                raise ValueError(page_id)
            held.append(
                HeldPoint(
                    point_id=point_id,
                    chunk=int(payload["chunk"]),
                    text_hash=int(payload["text_hash"]),
                    embed_hash=(
                        int(payload["embed_hash"])
                        if payload.get("embed_hash") is not None
                        else None
                    ),
                    revision_id=int(payload["revision_id"]),
                    section=str(payload["section"]),
                    disambiguation=bool(payload["disambiguation"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            if not lenient:
                msg = (
                    f"a point of page {page_id} has a payload this catch-up cannot read; "
                    "run `embed --full`"
                )
                raise EmbedRefused(msg) from exc
            held.append(
                HeldPoint(
                    point_id=point_id,
                    chunk=split_point_id(point_id)[1],
                    text_hash=None,
                    embed_hash=None,
                    revision_id=0,
                    section="",
                    disambiguation=False,
                )
            )
    return held


# -- windows --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tuning:
    """The knobs of one run that tests turn: window sizes, the clock, the waiting and the log."""

    window_pages: int
    #: A window closes once it holds this many vectors (`_WINDOW_VECTORS`).
    window_vectors: int
    windows_queued: int
    #: Builder threads (`_BUILDERS`) and pages per block (`_SCROLL_PAGES`).
    builders: int
    scroll_pages: int
    clock: Callable[[], float]
    progress_seconds: float
    #: Awaited for `_SETTLE_SECONDS` before the catch-up is recorded as done.
    sleep: Callable[[float], Awaitable[None]]


@dataclass
class _StageTimes:
    """Seconds the apply pipeline spent in each stage since the last progress line.

    Each counter is time on the injected clock, not a share of the interval: the stages overlap
    (windows are built while the previous one is written, and its embeddings are awaited
    meanwhile), so they may sum to more than the interval. Compared across runs, the largest
    shows which stage bounds the catch-up. Only the event loop's thread touches them.
    """

    #: Building windows: the seconds the apply loop waited for the next window, that is for the
    #: builder threads to have prepared its pages (store reads, scroll, `reconcile`) and for the
    #: vectors of its moves to be read. The wall time of the wait, not the threads' busy time:
    #: several run at once, so their sum would pass the interval and say nothing about what
    #: paces the run. It is large when building is the limit and near zero when the queue of
    #: windows is full because writes or embeddings are.
    build: float = 0.0
    #: A commit waiting for its window's embeddings.
    embed_wait: float = 0.0
    #: A commit writing to Qdrant: the upserts, payload updates and deletes.
    write: float = 0.0

    def reset(self) -> None:
        """Start counting again from zero."""
        self.build = self.embed_wait = self.write = 0.0


class _CatchUpProgress:
    """Writes a progress line at most every `interval` seconds: counts, rates and stage times.

    Never text. The stage times (`_StageTimes`) are busy seconds since the previous line, and are
    reset when a line is written. The same counts and time left are published for health, if a
    publisher is given.
    """

    def __init__(
        self,
        clock: Callable[[], float],
        interval: float,
        total: int,
        done: int,
        state: _EmbedState,
        times: _StageTimes,
        *,
        publisher: ProgressPublisher | None = None,
    ) -> None:
        """Start measuring from now, and zero the stage times.

        Args:
            clock: Monotonic seconds.
            interval: Seconds between lines.
            total: Listed pages in all.
            done: Listed pages already done when this run began (a resume).
            state: The state when this run began.
            times: The run's stage times, shared with the pipeline that fills them.
            publisher: Where to publish the progress; it is published at once, so that a
                percentage can be shown before the first line.
        """
        self._clock = clock
        self._interval = interval
        self._total = total
        self._done0 = done
        self._times = times
        times.reset()
        self._began = self._last_time = clock()
        self._last_written = _written(state)
        self._publisher = publisher
        if publisher is not None:
            publisher.publish(done, total, None)

    def report(self, name: str, state: _EmbedState, done: int, what: str) -> None:
        """Log a line if the interval has passed: pages done, counts, rates, stage times, time left.

        Args:
            name: The collection.
            state: The state after the window just done.
            done: Listed pages done, in this phase.
            what: The verb of the phase, `applied` or `verified`.
        """
        now = self._clock()
        if now - self._last_time < self._interval:
            return
        written = _written(state)
        span = max(now - self._last_time, 1e-9)
        pages_per_second = (done - self._done0) / max(now - self._began, 1e-9)
        seconds = (self._total - done) / pages_per_second if pages_per_second > 0 else None
        left = "unknown" if seconds is None else _duration(seconds)
        logger.info(
            "catch-up %s: %s %d of %d listed pages (%.1f%%); %d embedded, %d moved, %d kept, "
            "%d deleted; %.0f passages/s over the last %.0f s; about %s left; busy: build %.0f s, "
            "embed wait %.0f s, write %.0f s",
            name,
            what,
            done,
            self._total,
            100 * done / max(self._total, 1),
            state.catchup_embedded,
            state.catchup_moved,
            state.catchup_kept,
            state.catchup_deleted,
            (written - self._last_written) / span,
            span,
            left,
            self._times.build,
            self._times.embed_wait,
            self._times.write,
        )
        self._times.reset()
        self._last_time = now
        self._last_written = written
        if self._publisher is not None:
            self._publisher.publish(done, self._total, seconds)


def _written(state: _EmbedState) -> int:
    """The passages a catch-up has written so far: embedded, moved and kept."""
    return state.catchup_embedded + state.catchup_moved + state.catchup_kept


@dataclass
class _Context:
    """What the windows of one run share, a catch-up's or a repair's: the handles and the state.

    The pipeline that builds and writes windows (`_ReadAhead`, `_Commits`, `_commit`) needs only
    this; what is particular to the kind of run is in its subclass: how a block of pages is
    prepared and where the checkpoint goes.
    """

    config: MirrorConfig
    client: QdrantClient
    name: str
    state_path: Path
    target_store: ArticleStore
    #: The store the collection reflects. The same object as `target_store` in a repair.
    old_store: ArticleStore
    embedder: Embedder
    semaphore: asyncio.Semaphore
    tuning: _Tuning
    #: The state as last written; each checkpoint replaces it.
    state: _EmbedState
    #: Listed pages done in the apply phase, counting those done before a resume.
    pages_done: int = 0
    progress: _CatchUpProgress | None = None
    #: Busy seconds per stage since the last progress line; see `_StageTimes`.
    times: _StageTimes = field(default_factory=_StageTimes)

    def prepare(self, entries: Sequence[_Entry]) -> list[_Prepared]:
        """Prepare a block of consecutive pages, in a builder thread (`_ReadAhead`)."""
        raise NotImplementedError

    def advance(self, window: _Window) -> None:
        """Move the run's checkpoint and counters past a window that is fully written."""
        raise NotImplementedError


@dataclass(kw_only=True)
class _CatchUpContext(_Context):
    """The context of a catch-up: the change list its pages come from, and its header."""

    list_path: Path
    header: _ListHeader

    def prepare(self, entries: Sequence[_Entry]) -> list[_Prepared]:
        """The listed pages' operations (`_prepare_block`)."""
        return _prepare_block(self, entries)

    def advance(self, window: _Window) -> None:
        """The catch-up's checkpoint (`_advance`)."""
        _advance(self, window)


@dataclass
class _Window:
    """A group of consecutive listed pages: built together, committed whole and in order."""

    #: The highest page id in the window: the checkpoint once it is written.
    last_page_id: int = -1
    pages: int = 0
    #: The sum of the pages' `PageOps.delta`.
    delta: int = 0
    #: The sum of the pages' `PageOps.passages` (a repair's expected count), and how many of the
    #: pages needed any write (`PageOps.needs_work`).
    passages: int = 0
    touched: int = 0
    #: The kept points of every page of the window, grouped by the keys they need written: pages
    #: whose updates are equal (a flag flip that leaves the revision alone, say) share an entry,
    #: though most pages' own `text_hash` and `revision_id` make their entry their own.
    keep_groups: dict[_GroupKey, list[int]] = field(default_factory=dict)
    #: `(source id, destination id, payload)` of every move, until their vectors are read.
    move_specs: list[tuple[int, int, dict[str, Any]]] = field(default_factory=list)
    #: `(destination id, the source's vector, payload)`.
    moves: list[tuple[int, list[float], dict[str, Any]]] = field(default_factory=list)
    #: The embedded passages' point ids, payloads and texts, in request order.
    embed_ids: list[int] = field(default_factory=list)
    embed_payloads: list[dict[str, Any]] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    deletes: list[int] = field(default_factory=list)
    #: One task per request of `embedding_batch` texts, in order.
    tasks: list[asyncio.Task[list[list[float]]]] = field(default_factory=list)

    @property
    def vectors(self) -> int:
        """Vectors this window holds in memory until it is written: embeds and moves."""
        return len(self.texts) + len(self.move_specs)

    @property
    def kept(self) -> int:
        """Points whose payload this window updates: what `catchup_kept` counts, not operations."""
        return sum(len(point_ids) for point_ids in self.keep_groups.values())

    def add(self, entry: _Entry, ops: PageOps) -> None:
        """Take one page's operations into the window."""
        self.last_page_id = entry.page_id
        self.pages += 1
        self.delta += ops.delta
        self.passages += ops.passages
        self.touched += ops.needs_work
        for group in ops.keep_updates:
            self.keep_groups.setdefault(_group_key(group.payload), []).extend(group.point_ids)
        self.move_specs.extend(ops.moves)
        for point_id, text, payload in ops.embeds:
            self.embed_ids.append(point_id)
            self.embed_payloads.append(payload)
            self.texts.append(text)
        self.deletes.extend(ops.deletes)


def _check_trip(name: str, state: _EmbedState) -> None:
    """Refuse a catch-up whose passages so far needed far more embedding than edits explain.

    Reads the persisted counters, not a count kept by the process, so it holds across restarts:
    a run that tripped leaves counters that trip again on the next start, before anything is
    built, instead of embedding another 180,000 passages first.

    Raises:
        EmbedRefused: `catchup_embedded + catchup_moved + catchup_kept` is at least
            `_TRIP_AFTER_PASSAGES` and more than `_TRIP_FRACTION` of it is embeddings. Counts only.
    """
    written = _written(state)
    if written >= _TRIP_AFTER_PASSAGES and state.catchup_embedded > _TRIP_FRACTION * written:
        msg = (
            f"{state.catchup_embedded} of the {written} passages written so far by the catch-up "
            f"of {name} needed an embedding ({state.catchup_embedded / written:.0%}), more than "
            f"the {_TRIP_FRACTION:.0%} that edits explain; the text was probably cut or parsed "
            "differently. The collection stays at the old snapshot. Run `embed --full`"
        )
        raise EmbedRefused(msg)


class _Prepared(NamedTuple):
    """A listed page and the operations it needs, ready to be packed into a window."""

    entry: _Entry
    ops: PageOps


def _reconcile_entry(
    ctx: _Context,
    entry: _Entry,
    held: Sequence[tuple[int, dict[str, Any]]],
    *,
    lenient: bool = False,
) -> PageOps:
    """The operations for one listed page: both articles from the stores, the held points given.

    A removed page is not looked up in the target store, nor an added one in the old store. In a
    repair the two stores are one, and the page is read once and given as both, and the held
    points are read `lenient`ly (`_held_points`).

    Raises:
        EmbedRefused: The target store's page is not the one the list was planned from (its
            `text_hash` differs from the list's, or it is there when the list says it is not):
            the store changed under the plan, and every write would be wrong.
    """
    target = None if entry.kind == "removed" else ctx.target_store.get(entry.page_id)
    if (target.text_hash if target is not None else None) != entry.target_hash:
        msg = (
            f"page {entry.page_id} is not as the change list recorded it; the target store "
            "changed after the plan. Run `embed --full`"
        )
        raise EmbedRefused(msg)
    if entry.kind == "added":
        old = None
    elif ctx.old_store is ctx.target_store:
        old = target
    else:
        old = ctx.old_store.get(entry.page_id)
    return reconcile(
        entry.page_id, target, old, _held_points(entry.page_id, held, lenient=lenient)
    )


def _prepare_block(ctx: _Context, entries: Sequence[_Entry]) -> list[_Prepared]:
    """Prepare a block of consecutive listed pages: read what Qdrant holds for them, reconcile.

    Runs in a builder thread, several at once (`_ReadAhead`): one scroll reads every held point of
    the block's pages, and each page's operations are `reconcile`d from its articles in the two
    stores and those points. No vector is read here (`_read_move_vectors` does that per window),
    so what is returned is texts and payloads, never vectors.

    Thread safety, of everything this touches (checked 2026-12-03):

    * `ArticleStore.get` takes the store's lock for the whole read, decompression included (the
      zstd decompressor is not thread-safe), on the one connection the store opened with
      `check_same_thread=False`. Any number of builders may call it; they take turns. A read is
      about 0.05 ms against about 1 ms of `reconcile` a page (the probe of `_BUILDERS`, warm
      cache), so the lock is not what limits them. A cold read of a page waits for the disk with
      the lock held, and would be the thing to give each builder its own read-only connection
      for (as `ArticleStore.iter_signatures` does), if the stage times ever show it.
    * `QdrantClient` over REST is one `httpx.Client`, whose connection pool takes a lock of its
      own (`httpcore`'s `ThreadLock`), and the catch-up already used it from two threads, the
      build's and the commit's. Concurrent requests are what its pool is for (for `localhost`
      and `127.0.0.1` the client disables keep-alive, so each opens its own connection).
    * `reconcile`, the chunker and the payload functions are pure: the only module state is
      compiled regular expressions and frozen configuration.
    * Nothing here writes to `ctx`: `ctx.state`, `ctx.times`, `ctx.progress`, the embedder and
      its semaphore are the event loop thread's alone.

    Args:
        ctx: The run's handles.
        entries: Consecutive listed pages, ascending, at most `scroll_pages` of them.

    Returns:
        One `_Prepared` per entry, in the same order.

    Raises:
        EmbedRefused: A page is not as the change list recorded it, or a point cannot be read.
        ResponseHandlingException: Qdrant failed in transport on every try.
    """
    held = _scroll_pages(ctx.client, ctx.name, [entry.page_id for entry in entries], True)
    return [
        _Prepared(entry, _reconcile_entry(ctx, entry, held.get(entry.page_id, ())))
        for entry in entries
    ]


def _read_move_vectors(
    ctx: _Context, specs: Sequence[tuple[int, int, dict[str, Any]]]
) -> list[tuple[int, list[float], dict[str, Any]]]:
    """Read the vector of every move's source point and pair it with the move's destination.

    Float16 in Qdrant: read back exact, and stored again as float16, so a move copies the vector
    it was made from (the on-box check of docs/ROADMAP.md; the in-memory test client keeps
    float32 and cannot show it).

    Raises:
        EmbedError: A source point is no longer there, or its vector is not `embedding_dimensions`
            finite numbers.
    """
    sources = sorted({source for source, _, _ in specs})
    vectors: dict[int, list[float]] = {}
    for first in range(0, len(sources), _RETRIEVE_POINTS):
        records = _retried(
            partial(
                ctx.client.retrieve,
                collection_name=ctx.name,
                ids=sources[first : first + _RETRIEVE_POINTS],
                with_payload=False,
                with_vectors=True,
            ),
            "retrieve",
        )
        for record in records:
            vectors[int(record.id)] = checked_vectors(
                [record.vector], 1, ctx.config.embedding_dimensions
            )[0]
    missing = [source for source in sources if source not in vectors]
    if missing:
        msg = f"{len(missing)} points a move was to copy a vector from are no longer there"
        raise EmbedError(msg)
    return [(destination, vectors[source], payload) for source, destination, payload in specs]


class _ReadAhead:
    """Pages prepared by several threads ahead of the window being built, handed out in order.

    The list is cut into blocks of `scroll_pages` consecutive pages on the event loop thread, and
    up to `builders` threads prepare blocks at once (`_Context.prepare`: for a catch-up
    `_prepare_block`, the scroll, the stores, `reconcile`; for a repair `_prepare_sweep_block`,
    the same with a range scroll). `next_window` takes the prepared pages in list order, the front
    block first
    whichever finished first, packs them into a window and reads the vectors of its moves. It
    is the only place that decides where a window ends, and it does so exactly as one thread
    building one window at a time did, which is what makes this safe to run in parallel:

    * **The windows are the serial build's.** A window closes after the page that brings it to
      `window_pages` pages or `window_vectors` vectors, so its pages are a function of the
      pages' `PageOps`, taken in list order. A page's `PageOps` is `reconcile`'s of its entry,
      the two stores (never written to) and the points Qdrant holds for it, and only the commit
      of the page's own window changes those, which starts after the window is built, so after
      the page was prepared. Which thread prepared a page, in what order the blocks finished and
      how many ran at once change when the `PageOps` appears and never what it is. So with one
      builder or many, from the same list and the same collection, the windows, their
      operations and their checkpoints are the same
      (`test_catch_up_windows_are_the_same_with_one_builder_as_with_four`).
    * **Reading several windows ahead is safe, not only one.** Windows never share a page (the
      list has a line a page, ascending), and every point `reconcile` reads or a window writes
      is of the page it is for: a move's source is a held point of the same page, a delete is
      a held id, an embed or a keep update is a destination id of the page, and ids are a page's
      own (`records.passage_point_id`). The pages prepared ahead belong to windows not yet
      built, so the commits in flight or queued, which are of earlier windows, write none of
      their points, however far ahead the read goes. A move's vector is read by `next_window`
      once its window is closed, and before the window's own commit, which is when a source may
      be overwritten or deleted.
    * **Memory is bounded**: at most `builders * _BLOCKS_PER_BUILDER` blocks are cut and not yet
      taken, and one more block's pages wait to be packed, so at most
      `(builders * _BLOCKS_PER_BUILDER + 1) * scroll_pages` pages are prepared at once (576).
      They hold texts, ids and payloads, never vectors (about 2.2 passages a page on average,
      2026-11-29, and at most `records.PASSAGE_STRIDE` for one page). The vectors of moves are
      read per window, so they exist only in the at most `windows_queued` windows.
    * **Nothing is left running.** `stop` cancels the blocks no thread has started, and `join`
      waits for the ones running (a read already handed to Qdrant cannot be taken back, like a
      write in `_Commits.abort`), then releases the threads, so no builder is left behind to read
      a store that the caller is about to close.

    A block that failed to prepare raises when its turn comes, after the pages before it were
    packed and not before, so among failures to prepare the first in list order is the one
    raised, as it was when one thread built the windows one after another. The exception is a
    damaged change list: it is met by `_top_up`, on the loop thread, up to
    `builders * _BLOCKS_PER_BUILDER` blocks ahead of the one awaited, so it may be raised before
    an earlier page's failure to prepare, and the pages of the block just awaited are dropped
    with the run. That is harmless: either is a refusal, nothing is written for the pages that
    were not packed, and a resume, once the list is whole, repeats them.
    """

    def __init__(self, ctx: _Context, entries: Iterator[_Entry]) -> None:
        """Make the pool of builder threads; nothing is read or started until the first window.

        Args:
            ctx: The run's handles; its tuning says how many builders and how big a block.
            entries: The pages to do, ascending. Only the event loop thread iterates it.
        """
        self._ctx = ctx
        self._entries = entries
        self._ahead = ctx.tuning.builders * _BLOCKS_PER_BUILDER
        self._pool = ThreadPoolExecutor(
            max_workers=ctx.tuning.builders, thread_name_prefix=_BUILD_THREAD_PREFIX
        )
        #: Blocks cut from the entries, started or done, front (oldest) first.
        self._blocks: deque[asyncio.Future[list[_Prepared]]] = deque()
        #: The pages of the block last taken that no window has packed yet, in list order.
        self._ready: deque[_Prepared] = deque()
        self._exhausted = False

    def _top_up(self) -> None:
        """Cut blocks from the entries and start them until `_ahead` are cut, or none is left.

        Runs on the event loop thread: the entries are a generator reading the change list, and
        a block is a few dozen lines of it.
        """
        loop = asyncio.get_running_loop()
        while not self._exhausted and len(self._blocks) < self._ahead:
            block = list(itertools.islice(self._entries, self._ctx.tuning.scroll_pages))
            if len(block) < self._ctx.tuning.scroll_pages:
                self._exhausted = True
            if block:
                self._blocks.append(loop.run_in_executor(self._pool, self._ctx.prepare, block))

    async def _refill(self) -> bool:
        """Wait for the front block and queue its pages for packing; False when none is left.

        Raises:
            Exception: Whatever preparing the block raised (`_prepare_block`).
        """
        self._top_up()
        if not self._blocks:
            return False
        prepared = await self._blocks[0]
        self._blocks.popleft()
        # The place just freed starts the next block while this one's pages are packed.
        self._top_up()
        self._ready.extend(prepared)
        return True

    async def next_window(self) -> _Window | None:
        """Pack the next prepared pages into a window and read the vectors of its moves.

        The window closes after the page that brings it to `window_pages` pages or
        `window_vectors` vectors (embeds and moves), and the pages after that one wait for the
        next call.

        Returns:
            The window, without its embedding tasks; None when no page is left.

        Raises:
            EmbedRefused: A page is not as the change list recorded it, or a point or the change
                list cannot be read.
            EmbedError: A move's source point is gone or its vector is malformed.
        """
        tuning = self._ctx.tuning
        window = _Window()
        while window.pages < tuning.window_pages and window.vectors < tuning.window_vectors:
            if not self._ready and not await self._refill():
                break
            window.add(*self._ready.popleft())
        if window.pages == 0:
            return None
        window.moves = await asyncio.to_thread(_read_move_vectors, self._ctx, window.move_specs)
        window.move_specs = []
        return window

    def stop(self) -> None:
        """Cancel the blocks no thread has started, so none starts after a failure.

        Does not wait; the blocks running finish their read (`join`).
        """
        self._pool.shutdown(wait=False, cancel_futures=True)

    async def join(self) -> None:
        """Wait for the blocks still running, and join the threads. Call it after `stop`.

        What the blocks raised is collected and dropped on purpose, so that none is reported as
        never retrieved: this is the way out of a run, and a block's error that nothing reached
        is one the run did not need to stop for.

        The threads are joined in a thread of their own, and whether or not the wait for the
        blocks was cancelled. A block's future is cancelled with the task that awaits it while
        its thread goes on (the head block, when a run is cancelled while it waits for one), so
        the wait above does not cover it, and the join is what does; done on the loop it would
        stop the loop until a scroll in flight returned, which can be the retry budget of
        `_retried`.
        """
        try:
            await asyncio.gather(*self._blocks, return_exceptions=True)
        finally:
            await asyncio.to_thread(self._pool.shutdown, wait=True)


class _Commits:
    """The windows built and not yet written, with at most one commit in flight, oldest first.

    This is what lets the next windows be built while the previous one is written, without
    breaking the order the checkpoint needs:

    * **Commits are strictly in window order and never overlap.** One commit task exists at a
      time, always for the oldest window, and the next is started only after the previous one has
      been awaited (`collect`). So "every listed page up to the checkpoint is fully written"
      holds exactly as when commits were awaited inline, and a failed commit means nothing after
      it is written.
    * **Building ahead, a window or several, is safe.** Windows never share a page (the list has
      one line a page, ascending), and a page's points, which are all a window reads or writes,
      are touched only by its own window: building window k+1, or preparing pages of windows
      k+1 to k+m, reads points that the commits of windows up to k do not write, and the vectors
      it reads for moves are of its own pages (`_ReadAhead`).
    * **Memory is the same bound as before**: windows that exist (built, not yet written) never
      exceed `windows_queued`, the one being written included. The pages prepared ahead of them
      hold no vectors (`_ReadAhead`).
    """

    def __init__(self, ctx: _Context, *, advance: bool) -> None:
        """Start with no window."""
        self._ctx = ctx
        self._advance = advance
        self.pending: deque[_Window] = deque()
        self._inflight: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the commit of the oldest window if none is in flight."""
        if self._inflight is None and self.pending:
            self._inflight = asyncio.create_task(
                _commit(self._ctx, self.pending[0], advance=self._advance)
            )

    def add(self, window: _Window) -> None:
        """Queue a built window, and start writing it if nothing else is being written."""
        self.pending.append(window)
        self.start()

    async def collect(self) -> None:
        """Wait for the commit in flight, retire its window and start the next commit.

        Raises:
            Exception: Whatever the commit raised. Its window stays in `pending`, so `abort`
                stops its requests too.
        """
        if self._inflight is None:
            return
        await self._inflight
        self._inflight = None
        self.pending.popleft()
        self.start()

    async def collect_if_done(self) -> None:
        """Retire the commit in flight if it has finished, so a failure shows without waiting."""
        if self._inflight is not None and self._inflight.done():
            await self.collect()

    async def drain(self) -> None:
        """Write every queued window, in order."""
        while self.pending:
            self.start()
            await self.collect()

    async def abort(self) -> None:
        """Stop the commit in flight and the embedding requests of every window not written.

        A failure leaves requests in flight for windows that will never be written. They are
        cancelled, and their exceptions collected so none is reported as never retrieved. A
        write already handed to its thread finishes there; nothing is recorded for it, and it is
        idempotent, like every write of a window repeated after a crash.
        """
        tasks: list[asyncio.Task[Any]] = [task for window in self.pending for task in window.tasks]
        if self._inflight is not None:
            tasks.append(self._inflight)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run_windows(ctx: _Context, entries: Iterator[_Entry], *, advance: bool) -> None:
    """Build windows from the entries, start their embeddings and commit them in order.

    The pipeline of `embed._embed_articles`, with the writing overlapped too: the pages are
    prepared ahead by several threads and packed into windows (`_ReadAhead`), each window's
    requests are started on the shared semaphore, and the windows are written one at a time
    (`_Commits`); up to `windows_queued` windows exist at once, and when the queue is full the
    oldest write is waited for. Reading, embedding and writing overlap, while the writes, and the
    checkpoint, stay in window order. A failure, in a builder or in a commit, stops the builders
    (the ones running finish their read, and the run waits for them), cancels the requests of
    every window not written, and nothing after a failed commit is written.

    The time the loop waits for the next window goes to `ctx.times.build` (`_StageTimes`): the
    wall time of the wait, whatever number of threads were preparing pages meanwhile.

    Args:
        ctx: The run's handles and state.
        entries: The pages to do, ascending. Only this thread iterates it.
        advance: Move the checkpoint, the expected count and the counters after each window (the
            apply phase). A repair leaves them alone: its pages were counted when applied.

    Raises:
        EmbedRefused: The target store is not the one the list was planned from, or, when
            `advance`, the embed trip fired.
        EmbedError: An embedding request failed for good, or the vectors do not match the texts.
    """
    read_ahead = _ReadAhead(ctx, entries)
    commits = _Commits(ctx, advance=advance)
    try:
        while True:
            began = ctx.tuning.clock()
            window = await read_ahead.next_window()
            ctx.times.build += ctx.tuning.clock() - began
            if window is None:
                break
            window.tasks = _start_requests(
                window.texts, ctx.embedder, ctx.semaphore, ctx.config.embedding_batch
            )
            window.texts = []
            commits.add(window)
            await commits.collect_if_done()
            while len(commits.pending) >= ctx.tuning.windows_queued:
                await commits.collect()
        await commits.drain()
    finally:
        # The builders are told first, so that none starts a block while the commits are aborted;
        # and they are joined whatever happens to the abort (a second cancellation, say), so that
        # none outlives the run into the closing of the stores.
        read_ahead.stop()
        try:
            await commits.abort()
        finally:
            await read_ahead.join()


def _keep_operations(window: _Window) -> list[models.SetPayloadOperation]:
    """The set-payload operations of a window's kept points: one per group, at most `_KEEP_POINTS`.

    A group with more points than that is split into consecutive operations of the same keys. The
    operations are in the order their groups first appeared in the window, and a group's points
    in the order its pages were added (ascending page id), so a window's writes are reproducible.
    """
    return [
        models.SetPayloadOperation(
            set_payload=models.SetPayload(
                payload=dict(key), points=list(point_ids[first : first + _KEEP_POINTS])
            )
        )
        for key, point_ids in window.keep_groups.items()
        for first in range(0, len(point_ids), _KEEP_POINTS)
    ]


async def _commit(ctx: _Context, window: _Window, *, advance: bool) -> None:
    """Wait for a window's vectors and write it: upserts, payload updates, deletes, checkpoint.

    In that order, each step complete (`wait=True`) before the next. All of it is idempotent, so
    a crash anywhere repeats the window harmlessly; the checkpoint, written last, is what makes
    the window done. Called for the oldest window only, which keeps the checkpoint honest.

    The payload updates are `_keep_operations`, `_PAYLOAD_OPERATIONS` to a request: about one
    operation a page instead of one a point, which is what Qdrant's write time is made of.

    Raises:
        EmbedError: The vectors do not match the passages; nothing of this window was written.
    """
    waiting = ctx.tuning.clock()
    replies = await asyncio.gather(*window.tasks)
    ctx.times.embed_wait += ctx.tuning.clock() - waiting
    vectors = [vector for reply in replies for vector in reply]
    if len(vectors) != len(window.embed_ids):
        # The client checks every reply; this guards a custom embedder, because zipping short
        # would put vectors on the wrong points.
        msg = f"got {len(vectors)} vectors for {len(window.embed_ids)} passages"
        raise EmbedError(msg)
    points = [
        models.PointStruct(id=destination, vector=vector, payload=payload)
        for destination, vector, payload in window.moves
    ]
    points.extend(
        models.PointStruct(id=point_id, vector=vector, payload=payload)
        for point_id, vector, payload in zip(
            window.embed_ids, vectors, window.embed_payloads, strict=True
        )
    )
    # In threads: a write can wait a minute on Qdrant's optimizer, and the requests of the
    # windows behind this one must keep flowing meanwhile.
    writing = ctx.tuning.clock()
    for first in range(0, len(points), _UPSERT_POINTS):
        batch = points[first : first + _UPSERT_POINTS]
        await asyncio.to_thread(
            _retried,
            partial(ctx.client.upsert, collection_name=ctx.name, points=batch, wait=True),
            "upsert",
        )
    keep_operations = _keep_operations(window)
    for first in range(0, len(keep_operations), _PAYLOAD_OPERATIONS):
        operations: list[models.UpdateOperation] = list(
            keep_operations[first : first + _PAYLOAD_OPERATIONS]
        )
        await asyncio.to_thread(
            _retried,
            partial(
                ctx.client.batch_update_points,
                collection_name=ctx.name,
                update_operations=operations,
                wait=True,
            ),
            "set payload",
        )
    for first in range(0, len(window.deletes), _DELETE_POINTS):
        doomed: list[models.ExtendedPointId] = list(
            window.deletes[first : first + _DELETE_POINTS]
        )
        await asyncio.to_thread(
            _retried,
            partial(
                ctx.client.delete,
                collection_name=ctx.name,
                points_selector=models.PointIdsList(points=doomed),
                wait=True,
            ),
            "delete",
        )
    ctx.times.write += ctx.tuning.clock() - writing
    if advance:
        ctx.advance(window)


def _advance(ctx: _CatchUpContext, window: _Window) -> None:
    """Move the checkpoint past a window that is fully written, and log progress.

    The checkpoint is the window's last page id, the expected point count grows by the window's
    delta (from text, so the same on every repeat) and the counters by what the window wrote.
    The state is written after the writes returned, never before. Then the embed trip is checked
    against the counters just persisted, so that what trips it is on disk for the next start to
    see.

    Raises:
        EmbedRefused: The embed trip (`_check_trip`).
    """
    state = ctx.state
    ctx.state = replace(
        state,
        catchup_last_page_id=window.last_page_id,
        catchup_expected=state.catchup_expected + window.delta,
        catchup_embedded=state.catchup_embedded + len(window.embed_ids),
        catchup_moved=state.catchup_moved + len(window.moves),
        catchup_kept=state.catchup_kept + window.kept,
        catchup_deleted=state.catchup_deleted + len(window.deletes),
    )
    _write_state(ctx.state_path, ctx.state)
    ctx.pages_done += window.pages
    if ctx.progress is not None:
        ctx.progress.report(ctx.name, ctx.state, ctx.pages_done, "applied")
    _check_trip(ctx.name, ctx.state)


# -- apply, verify, finish ------------------------------------------------------------------------


async def _apply(ctx: _CatchUpContext) -> None:
    """Apply the listed pages past the checkpoint, then move the state on to the verify phase.

    Raises:
        EmbedRefused: The embed trip (a rerun after a trip refuses here, before building
            anything), or the target store is not the one the list was planned from.
        EmbedError: The embedding server failed for good; run again to resume.
    """
    _check_trip(ctx.name, ctx.state)
    after = ctx.state.catchup_last_page_id
    ctx.pages_done = _count_through(ctx.list_path, after) if after >= 0 else 0
    ctx.progress = _CatchUpProgress(
        ctx.tuning.clock,
        ctx.tuning.progress_seconds,
        ctx.header.total,
        ctx.pages_done,
        ctx.state,
        ctx.times,
        publisher=ProgressPublisher(ctx.config.data_dir, ctx.name, "catch-up-apply", "pages"),
    )
    logger.info(
        "catch-up %s: applying %d listed pages, %d already done",
        ctx.name,
        ctx.header.total,
        ctx.pages_done,
    )
    with contextlib.closing(_iter_list(ctx.list_path, after)) as entries:
        await _run_windows(ctx, entries, advance=True)
    ctx.state = replace(ctx.state, catchup_phase="verify", catchup_last_page_id=-1)
    _write_state(ctx.state_path, ctx.state)


def _residue(ctx: _Context, entries: Sequence[_Entry]) -> list[_Entry]:
    """The listed pages whose held points do not match the target, from payloads alone.

    A page disagrees when it holds a point whose `text_hash`, `revision_id` or `disambiguation`
    is not the target's, or, on a renamed page, a point with no `embed_hash`, or when it is not in
    the target and still holds any point. The revision and the flag are there for a renamed or
    flag-only page, whose `text_hash` does not change: a write lost on it shows as the old revision
    or flag (an edit that leaves the revision of a renamed page as it was could not be seen;
    Wikipedia does not make one). A lost upsert of a brand-new id leaves the page no point to
    disagree: the count finds it. Runs in a thread.

    **A point with no `embed_hash` is not a disagreement in itself.** It is a legacy point that
    the catch-up kept (module docstring), and keeps without the hash. What accepting it could hide
    is a lost write that leaves a point equal to the target in the three keys read here. A lost
    write leaves the point as it was before it, so, by the write:

    * *A keep update.* It is written only for a key that differs, and the keys a legacy point can
      differ in are `text_hash`, `revision_id` and `disambiguation`, which are read here, and
      `section`, which is not (`chunk` and `page_id` never differ, and `embed_hash` is written
      only on a renamed page, below). `section` is the whole heading path while the embedding
      uses only the last heading, so a kept point can need it written, and it is; but a path
      comes from the page's text, so a page where it differs is one whose `text_hash` differs,
      and a lost update shows there. The point that lost its update still differs in one of the
      three: seen. This covers a changed page's kept points (old `text_hash`) and a disambiguation
      flip (old flag, and revision).
    * *An upsert (a move or an embed) over a held point.* If that point had another `text_hash`
      than the target's, as every point of a changed page has (it holds the old text), the lost
      upsert leaves it: seen. If it had the target's, the page's text is the same and its
      embedded text changed, which only the title does (the chunker and `TEXT_FORM` are the same
      for the whole collection): a *renamed* page, whose passages are embedded again over legacy
      points equal to the target in `text_hash` and flag, and in revision unless the rename left
      it alone. That is the one case, and it is the check this function made on every page
      before: on a renamed page every point must carry `embed_hash`. Every point of one does by
      construction: an embed or a move writes it, and so does the keep update of a passage whose
      text the rename left alone (a heading equal to the title ignoring case, or a title that
      differs only in the whitespace `compose_indexed_text` strips), which `reconcile` gives the
      hash for that reason. So a point still without it on a renamed page is a write that was
      lost: seen.
    * *An upsert over a point with the target's `text_hash` on a page that is not `renamed`*
      happens only when the target was superseded while pending: an earlier target kept the
      point, and this one, with the same text as it but another title than the applied
      snapshot's, embeds the passage again over it (a `changed` page). Only the revision shows
      that loss: a rename makes a revision (MediaWiki records one on every page move).
      **Accepted gap**: if the rename made no revision, verify accepts the point, which is
      legacy and holds a vector made under the old title, and the next month's `_made_from`
      derives its text from the stored article under the new title, so the vector is kept for a
      text it was not made from, and stays wrong. The code before the keep updates were merged
      missed this in verify too, but healed it a month later: the earlier target had written
      the point whole, `embed_hash` of the old title's text included, which no passage of the
      new title named, so it was embedded again. Now the earlier target writes no hash to a
      legacy point of a page it did not rename, so nothing heals it. It is accepted because it
      needs all of: a catch-up superseded before it finished; a page renamed in the later target
      and not in the earlier; a rename that made no revision, which Wikipedia does not make; and
      a write the server acknowledged and then lost (a power cut). A page the earlier target
      renamed has the hash from its keep update, and is not exposed.
    * *An upsert of an added page* has no held point to leave behind.

    Not read here, as before: the point ids of a page (the count finds a lost delete or a lost
    brand-new upsert) and the value of `embed_hash` on a point that carries one.
    """
    held = _scroll_pages(
        ctx.client,
        ctx.name,
        [entry.page_id for entry in entries],
        ["page_id", "text_hash", "embed_hash", "revision_id", "disambiguation"],
    )
    wrong: list[_Entry] = []
    for entry in entries:
        points = held.get(entry.page_id, [])
        if entry.target_hash is None:
            disagrees = bool(points)
        else:
            # Every point of a renamed page was rewritten, so every one carries the hash.
            hashed = entry.kind == "renamed"
            disagrees = any(
                payload.get("text_hash") != entry.target_hash
                or (hashed and payload.get("embed_hash") is None)
                or payload.get("revision_id") != entry.target_revision
                or payload.get("disambiguation") != entry.target_disambiguation
                for _, payload in points
            )
        if disagrees:
            wrong.append(entry)
    return wrong


def _audit_residue(ctx: _Context, page_ids: Sequence[int]) -> list[_Entry]:
    """The audited pages whose held points are not exactly what a full run over the target writes.

    Held ids must equal the ids of the page's passages in the target, every point must carry
    the target's `text_hash`, and an `embed_hash`, where there is one, must be that passage's. A
    legacy point has none and is judged by its id and `text_hash` alone: these pages were not
    listed, so nothing has written to them but a repair. Runs in a thread.

    Raises:
        EmbedRefused: An audited page is not in the target store, so the header is not for it.
    """
    wrong: list[_Entry] = []
    for first in range(0, len(page_ids), ctx.tuning.window_pages):
        block = page_ids[first : first + ctx.tuning.window_pages]
        held = _scroll_pages(
            ctx.client, ctx.name, block, ["page_id", "chunk", "text_hash", "embed_hash"]
        )
        for page_id in block:
            article = ctx.target_store.get(page_id)
            if article is None:
                msg = f"audited page {page_id} is not in the target store; run `embed --full`"
                raise EmbedRefused(msg)
            wanted = {
                passage_point_id(page_id, chunk.index): embed_hash(article, chunk)
                for chunk, _ in embeddable_passages(article)[0]
            }
            points = held.get(page_id, [])
            if {point_id for point_id, _ in points} != set(wanted) or any(
                payload.get("text_hash") != article.text_hash
                or payload.get("embed_hash", wanted[point_id]) != wanted[point_id]
                for point_id, payload in points
            ):
                wrong.append(
                    _Entry(
                        page_id,
                        "recheck",
                        article.text_hash,
                        article.revision_id,
                        article.is_disambiguation,
                    )
                )
    return wrong


async def _repair(ctx: _Context, entries: Sequence[_Entry], what: str) -> None:
    """Reconcile pages again, from what the collection holds now (articles from both stores)."""
    logger.warning(
        "catch-up %s: %d %s pages do not match the target; reconciling them again",
        ctx.name,
        len(entries),
        what,
    )
    await _run_windows(ctx, iter(entries), advance=False)


def _refuse_residue(ctx: _CatchUpContext, entries: Sequence[_Entry], what: str) -> EmbedRefused:
    """The refusal for pages that still disagree after a repair; counts and page ids only."""
    shown = ", ".join(str(entry.page_id) for entry in entries[:5])
    more = ", ..." if len(entries) > 5 else ""
    msg = (
        f"{len(entries)} {what} pages of {ctx.name} still do not match snapshot "
        f"{ctx.header.target} after a repair (page ids {shown}{more}); the collection stays "
        "at the old snapshot. Run `embed --full`"
    )
    return EmbedRefused(msg)


async def _audit(ctx: _CatchUpContext) -> None:
    """Check the audit sample, reconcile what disagrees and check it again.

    Raises:
        EmbedRefused: A sampled page still disagrees after the repair.
    """
    pages = list(ctx.header.audit)
    wrong = await asyncio.to_thread(_audit_residue, ctx, pages)
    if not wrong:
        return
    await _repair(ctx, wrong, "audited")
    remaining = await asyncio.to_thread(_audit_residue, ctx, [entry.page_id for entry in wrong])
    if remaining:
        raise _refuse_residue(ctx, remaining, "audited")


async def _verify(ctx: _CatchUpContext) -> int:
    """Check the collection against the target; repair what disagrees; return the exact count.

    Every listed page's points are read (payload only) and judged by `_residue`; a block with
    residue is reconciled again at once and read again. Then the audit sample, then the exact
    point count. The caller compares the count with the expected one.

    There is no checkpoint, and every call starts at the first listed page, on purpose: what a
    pass read, and the writes of its repairs, may still be only in memory (module docstring), so
    a verify that remembered how far it got would resume past pages whose confirmed writes a
    power cut had lost. A crash costs one more pass; the state stays in phase `verify` so that
    the apply is not repeated.

    Returns:
        The exact number of points in the collection.

    Raises:
        EmbedRefused: A page still disagrees after its repair.
    """
    done = 0
    progress = _CatchUpProgress(
        ctx.tuning.clock,
        ctx.tuning.progress_seconds,
        ctx.header.total,
        done,
        ctx.state,
        ctx.times,
        publisher=ProgressPublisher(ctx.config.data_dir, ctx.name, "catch-up-verify", "pages"),
    )
    logger.info("catch-up %s: verifying %d listed pages", ctx.name, ctx.header.total)
    with contextlib.closing(_iter_list(ctx.list_path)) as entries:
        while block := list(itertools.islice(entries, ctx.tuning.window_pages)):
            wrong = await asyncio.to_thread(_residue, ctx, block)
            if wrong:
                await _repair(ctx, wrong, "listed")
                remaining = await asyncio.to_thread(_residue, ctx, wrong)
                if remaining:
                    raise _refuse_residue(ctx, remaining, "listed")
            done += len(block)
            progress.report(ctx.name, ctx.state, done, "verified")
    await _audit(ctx)
    return await asyncio.to_thread(_exact_count, ctx.client, ctx.name)


async def _run_pending(ctx: _CatchUpContext) -> int:
    """Apply (unless it is done), verify, settle and recount, fixing a wrong count once each way.

    A lost upsert of a brand-new point id leaves every page's payloads right and the count short,
    and no payload read can find which page; the remedy is the whole list again, which is
    idempotent and embeds only what is really missing. Once is enough to cure a lost write and
    not enough to loop on a defect, so a second wrong count refuses. (A crash during the re-apply
    forgets that it happened, and the next process may do it once more: bounded per process.)

    A verify that is clean and a count that is right are not yet a catch-up that is safe to
    record: they were read from what Qdrant acknowledged, which a power cut can still take back
    (`_SETTLE_SECONDS`). So the run waits that long, counts again, and only a count that still
    equals the expected one is returned. A count that moved meanwhile sends the run through
    verify again, once; a second change refuses.

    Returns:
        The exact point count, equal to the expected one, after the settling wait.

    Raises:
        EmbedRefused: The count is still wrong after the re-apply or after the second settling
            wait, or a page does not verify.
    """
    reapplied = resettled = False
    while True:
        if ctx.state.catchup_phase == "apply":
            await _apply(ctx)
        count = await _verify(ctx)
        expected = ctx.state.catchup_expected
        if count == expected:
            logger.info(
                "catch-up %s: verified; waiting %.0f s for what was written to reach the disk",
                ctx.name,
                _SETTLE_SECONDS,
            )
            await ctx.tuning.sleep(_SETTLE_SECONDS)
            count = await asyncio.to_thread(_exact_count, ctx.client, ctx.name)
            if count == expected:
                return count
            if resettled:
                msg = (
                    f"{ctx.name} held {expected} points when verified and {count} after waiting "
                    "for them to reach the disk, twice; the collection stays at the old snapshot. "
                    "Run `embed --full`"
                )
                raise EmbedRefused(msg)
            resettled = True
            logger.warning(
                "catch-up %s: %d points after the wait where %d were counted before it; "
                "verifying again",
                ctx.name,
                count,
                expected,
            )
            continue
        if reapplied:
            msg = (
                f"{ctx.name} holds {count} points after the whole change list was applied twice, "
                f"where {expected} are expected, though every checked page matches snapshot "
                f"{ctx.header.target}; the collection stays at the old snapshot. Run `embed --full`"
            )
            raise EmbedRefused(msg)
        reapplied = True
        logger.warning(
            "catch-up %s: %d points where %d are expected and every listed page matches; "
            "applying the whole list again",
            ctx.name,
            count,
            expected,
        )
        ctx.state = replace(
            ctx.state,
            catchup_phase="apply",
            catchup_last_page_id=-1,
            catchup_expected=ctx.state.catchup_base,
        )
        _write_state(ctx.state_path, ctx.state)


def _sweep_lists(directory: Path, born: str) -> None:
    """Delete every change list (and scratch file of one) of collection `born`.

    Only called when no catch-up is pending, so every such file is stale: the one just finished,
    a superseded one a crash left, or one a crash left after the state was already written.
    """
    for stale in directory.glob(f"{_LIST_PREFIX}{born}_*"):
        stale.unlink(missing_ok=True)


def _finish(ctx: _CatchUpContext, count: int) -> None:
    """Record the catch-up as complete: the new snapshot, the exact count, no catch-up pending.

    Writes the state with every catch-up field back to its default, then deletes the change lists
    of this collection (this one, and any a crash left behind). `ctx.state` is left as it was, so
    the caller can still report the counters. The collection, its settings and its alias are not
    touched: the alias already points here, and an HNSW parameter change would rebuild every
    segment.

    Args:
        ctx: The run.
        count: The exact point count verify found, equal to the expected one.
    """
    state = ctx.state
    done = replace(
        state,
        applied_snapshot=ctx.header.target,
        passages=count,
        articles=ctx.target_store.count(),
        catchup_target="",
        catchup_phase="",
        catchup_last_page_id=-1,
        catchup_base=-1,
        catchup_expected=-1,
        catchup_embedded=0,
        catchup_moved=0,
        catchup_kept=0,
        catchup_deleted=0,
    )
    _write_state(ctx.state_path, done)
    ProgressPublisher(ctx.config.data_dir, ctx.name, "catch-up-verify", "pages").clear()
    _sweep_lists(ctx.list_path.parent, state.born)
    logger.info(
        "catch-up %s complete: now reflects snapshot %s with %d points (%d embedded, %d moved, "
        "%d kept, %d deleted)",
        ctx.name,
        done.applied_snapshot,
        count,
        state.catchup_embedded,
        state.catchup_moved,
        state.catchup_kept,
        state.catchup_deleted,
    )


# -- the run --------------------------------------------------------------------------------------


async def run_catch_up(
    config: MirrorConfig,
    client: QdrantClient,
    target_store: ArticleStore,
    embedder: Embedder | None,
    *,
    dry_run: bool = False,
    clock: Callable[[], float] = time.monotonic,
    window_pages: int = _WINDOW_PAGES,
    window_vectors: int = _WINDOW_VECTORS,
    windows_queued: int = _WINDOWS_QUEUED,
    builders: int = _BUILDERS,
    scroll_pages: int = _SCROLL_PAGES,
    progress_seconds: float = _PROGRESS_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> CatchUpReport:
    """Bring the semantic collection the alias points at from its snapshot to the target's.

    Plans (or resumes) the catch-up, applies it window by window, verifies it and records it
    done; see the module docstring. A pending catch-up to the same target resumes where its state
    says; one to another target is planned again, keeping every page of the old list. A
    collection that already reflects the target is left alone. The caller holds the build lock and
    has chosen this mode with `choose_mode`; the conditions it relies on are checked again.

    Args:
        config: Service settings (`data_dir`, `min_free_disk_gb`, `embedding_*`).
        client: A Qdrant client for the loopback server.
        target_store: The store of the snapshot the keyword index serves (T), read in page-id
            order and page by page. Must be an `ArticleStore`: the plan reads its signatures.
        embedder: Provides one vector per text; closed by the caller. May be None only on a dry
            run.
        dry_run: Plan, log the counts and return, writing nothing (no list, no state).
        clock: Monotonic seconds, for progress lines and the report.
        window_pages: Most listed pages in one window.
        window_vectors: Vectors (texts to embed plus moves) at which a window closes.
        windows_queued: Windows that may be in progress at once.
        builders: Threads that prepare pages at once (`_BUILDERS`). Never changes what is
            written: the windows are the same with one as with any number (`_ReadAhead`).
        scroll_pages: Pages in a block, the unit a builder prepares (`_SCROLL_PAGES`); likewise
            no part of what a window holds.
        progress_seconds: Seconds between progress lines.
        sleep: Awaited for `_SETTLE_SECONDS` once, between a clean verify and recording the
            catch-up as done. Tests pass a recorder; nothing else waits.

    Returns:
        What was (or on a dry run would be) done: counts only.

    Raises:
        ValueError: `embedder` is None and `dry_run` is False, or `builders` or `scroll_pages`
            is below 1.
        EmbedRefused: The collection cannot be brought forward and a person must decide (the
            conditions of `choose_mode`, a Qdrant older than `_QDRANT_FIXED_VERSION` on a run that
            writes, the valve, the base count, the embed trip, a missing change list, a verify
            that fails twice). The state is intact and applied_snapshot is unchanged.
        EmbedError: The embedding server failed for good, or a vector did not match its text.
            The state is intact: run again to resume.
        BuildError: The disk is below the floor and the room the rewritten segments need.
        Exception: Whatever Qdrant or the stores raise. The state is intact: run again to resume.
    """
    if embedder is None and not dry_run:
        msg = "a catch-up that writes needs an embedder; only a dry run may go without one"
        raise ValueError(msg)
    if builders < 1 or scroll_pages < 1:
        msg = f"builders and scroll_pages must be positive, not {builders} and {scroll_pages}"
        raise ValueError(msg)
    began = clock()
    tag = target_store.snapshot.tag
    resolved = _resolve(config, client, tag)
    state = resolved.state
    if state.applied_snapshot == tag and not state.catchup_target:
        logger.info("catch-up %s: already reflects snapshot %s; nothing to do", resolved.name, tag)
        if not dry_run:
            # A crash after the state was written and before the lists were deleted left them.
            _sweep_lists(resolved.state_path.parent, resolved.born)
        return CatchUpReport(
            mode="nothing",
            target=tag,
            applied=tag,
            listed={},
            embedded=0,
            moved=0,
            kept=0,
            deleted=0,
            passages=state.passages,
            seconds=clock() - began,
            dry_run=dry_run,
        )
    _require_fixed_qdrant(client, "catch-up", dry_run=dry_run)
    tuning = _Tuning(
        window_pages,
        window_vectors,
        windows_queued,
        builders,
        scroll_pages,
        clock,
        progress_seconds,
        sleep,
    )
    old_store = _open_old_store(config, state.applied_snapshot)
    try:
        return await _catch_up(
            config,
            client,
            resolved,
            target_store,
            old_store,
            embedder,
            tuning,
            began,
            dry_run=dry_run,
        )
    finally:
        old_store.close()


async def _catch_up(
    config: MirrorConfig,
    client: QdrantClient,
    resolved: _Resolved,
    target_store: ArticleStore,
    old_store: ArticleStore,
    embedder: Embedder | None,
    tuning: _Tuning,
    began: float,
    *,
    dry_run: bool,
) -> CatchUpReport:
    """Plan or resume, then apply, verify and finish; the body of `run_catch_up`.

    Raises:
        EmbedRefused: A pending catch-up to this target whose list or state is missing or
            inconsistent, and everything `run_catch_up` raises.
    """
    state = resolved.state
    applied, tag = state.applied_snapshot, target_store.snapshot.tag
    list_path = _list_path(config.data_dir, resolved.born, applied, tag)
    if state.catchup_target == tag:
        header = _read_header(list_path, applied, tag)
        if state.catchup_phase not in _PHASES or state.catchup_base < 0:
            msg = (
                f"{resolved.name} has a catch-up to {tag} pending, but its state is "
                "inconsistent; run `embed --full`"
            )
            raise EmbedRefused(msg)
        logger.info(
            "catch-up %s: resuming the %s phase of %s -> %s after page id %d",
            resolved.name,
            state.catchup_phase,
            applied,
            tag,
            state.catchup_last_page_id,
        )
    else:
        header, state = await _plan_and_write(
            config, client, resolved, target_store, old_store, tuning, list_path, dry_run=dry_run
        )
    if dry_run or embedder is None:
        return _report(
            state,
            tag,
            applied,
            header.counts,
            state.passages,
            tuning.clock() - began,
            dry_run=True,
        )
    ctx = _CatchUpContext(
        config=config,
        client=client,
        name=resolved.name,
        state_path=resolved.state_path,
        list_path=list_path,
        header=header,
        target_store=target_store,
        old_store=old_store,
        embedder=embedder,
        semaphore=asyncio.Semaphore(config.embedding_concurrency),
        tuning=tuning,
        state=state,
    )
    count = await _run_pending(ctx)
    _finish(ctx, count)
    return _report(
        ctx.state, tag, applied, header.counts, count, tuning.clock() - began, dry_run=False
    )


# -- the repair -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class RepairReport:
    """What a repair did, or on a dry run would do: counts only, nothing about any page."""

    #: Pages swept: the store's, and those with points the store has no article for.
    pages: int
    #: Pages whose points needed at least one write.
    fixed: int
    #: Vectors embedded, vectors moved to another point id, points kept under their id with a
    #: new payload, and points deleted (extra ids of a page, and the points of pages the store
    #: has no article for). Cumulative over every run of this repair, as the state holds.
    embedded: int
    moved: int
    kept: int
    deleted: int
    #: The exact number of points in the collection: at the end of the run, or before it on a
    #: dry run.
    passages: int
    #: The number of points the store says the collection holds: the passages of every page.
    expected: int
    #: Seconds this run took, by the injected clock.
    seconds: float
    #: Nothing was written.
    dry_run: bool


class _NoEmbedder:
    """The embedder of a dry run: it is never asked, and refuses loudly if it is."""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Refuse: a dry run embeds nothing."""
        msg = f"a dry run was asked to embed {len(texts)} texts"
        raise EmbedError(msg)


class _SweepProgress:
    """Writes a progress line at most every `interval` seconds: counts, rates and stage times.

    Never text. The stage times (`_StageTimes`) are busy seconds since the previous line, and are
    reset when a line is written. The same counts and time left are published for health, if a
    publisher is given (never by a dry run, which writes nothing).
    """

    def __init__(
        self,
        clock: Callable[[], float],
        interval: float,
        total: int,
        state: _EmbedState,
        times: _StageTimes,
        *,
        publisher: ProgressPublisher | None = None,
    ) -> None:
        """Start measuring from now, and zero the stage times.

        Args:
            clock: Monotonic seconds.
            interval: Seconds between lines.
            total: The store's pages.
            state: The state when the pass began (a resume counts from its pages done).
            times: The run's stage times, shared with the pipeline that fills them.
            publisher: Where to publish the progress; it is published at once, so that a
                percentage can be shown before the first line.
        """
        self._clock = clock
        self._interval = interval
        self._total = total
        self._done0 = state.repair_pages
        self._times = times
        times.reset()
        self._began = self._last_time = clock()
        self._publisher = publisher
        if publisher is not None:
            publisher.publish(state.repair_pages, total, None)

    def report(self, name: str, state: _EmbedState) -> None:
        """Log a line if the interval has passed: pages done, counts, rate, times, time left."""
        now = self._clock()
        if now - self._last_time < self._interval:
            return
        done = state.repair_pages
        pages_per_second = (done - self._done0) / max(now - self._began, 1e-9)
        seconds = (self._total - done) / pages_per_second if pages_per_second > 0 else None
        left = "unknown" if seconds is None else _duration(seconds)
        logger.info(
            "repair %s: %d of %d pages (%.1f%%), %d needed work; %d embedded, %d moved, %d kept, "
            "%d deleted; %.0f pages/s; about %s left; busy: build %.0f s, embed wait %.0f s, "
            "write %.0f s",
            name,
            done,
            self._total,
            100 * done / max(self._total, 1),
            state.repair_fixed,
            state.repair_embedded,
            state.repair_moved,
            state.repair_kept,
            state.repair_deleted,
            pages_per_second,
            left,
            self._times.build,
            self._times.embed_wait,
            self._times.write,
        )
        self._times.reset()
        self._last_time = now
        if self._publisher is not None:
            self._publisher.publish(done, self._total, seconds)


@dataclass
class _SweepContext(_Context):
    """The context of a repair: the store is both stores, and there is no change list."""

    sweep_progress: _SweepProgress | None = None

    def prepare(self, entries: Sequence[_Entry]) -> list[_Prepared]:
        """The block's operations, orphan points included (`_prepare_sweep_block`)."""
        return _prepare_sweep_block(self, entries)

    def advance(self, window: _Window) -> None:
        """The repair's checkpoint (`_advance_sweep`)."""
        _advance_sweep(self, window)


def _sweep_entries(store: ArticleStore, after: int) -> Generator[_Entry]:
    """The store's pages after page id `after`, in page-id order, as the sweep's entries.

    The signature scan the catch-up's plan reads two of (`ArticleStore.iter_signatures`:
    sequential reads on a few threads, a few minutes for the whole store). Every entry is a
    `recheck` of the page as the store has it, and names the store page before it
    (`_Entry.after`), so that the block it opens reads the ids in between too. The caller closes
    the generator, which closes the scan.

    Args:
        store: The store of the snapshot the collection reflects.
        after: The checkpoint: the pages at or below it are done. -1 for the whole store.
    """
    previous = after
    with contextlib.closing(store.iter_signatures(after)) as signatures:
        for signature in signatures:
            yield _Entry(
                signature.page_id,
                "recheck",
                signature.text_hash,
                signature.revision_id,
                signature.is_disambiguation,
                previous,
            )
            previous = signature.page_id


def _prepare_sweep_block(ctx: _Context, entries: Sequence[_Entry]) -> list[_Prepared]:
    """Prepare a block of the sweep: the points from just after the previous page, reconciled.

    Runs in a builder thread, as `_prepare_block` does, and is as safe there (its docstring). One
    scroll by point id (`_scroll_ids`) reads every held point from the page after the one before
    the block to the block's last page, whatever its payload says, so a point whose page is in no
    store page of the block's range is found: it is of a page the store has no article for, and
    is deleted with the page's every point (an "orphan", `PageOps` with deletes only). The pages
    come back in page-id order, orphans among them, which is what the window's checkpoint needs.
    A point with an empty or foreign payload is read as a point of unknown text
    (`_held_points`, `lenient`): deleted where its id is no passage of the page, overwritten where
    it is.

    Args:
        ctx: The run's handles; both its stores are the store of the applied snapshot.
        entries: Consecutive store pages, ascending, at most `scroll_pages` of them.

    Returns:
        One `_Prepared` per store page and per orphan page, in ascending page order.

    Raises:
        EmbedRefused: A page is not as the store's signature scan recorded it, or a point's id
            cannot be read.
        ResponseHandlingException: Qdrant failed in transport on every try.
    """
    held = _scroll_ids(ctx.client, ctx.name, entries[0].after + 1, entries[-1].page_id, True)
    by_page = {entry.page_id: entry for entry in entries}
    prepared: list[_Prepared] = []
    for page_id in sorted(by_page.keys() | held.keys()):
        entry = by_page.get(page_id)
        if entry is not None:
            prepared.append(
                _Prepared(entry, _reconcile_entry(ctx, entry, held.get(page_id, ()), lenient=True))
            )
            continue
        orphan = _Entry(page_id, "removed", None, None, None)
        doomed = tuple(sorted(point_id for point_id, _ in held[page_id]))
        prepared.append(_Prepared(orphan, PageOps((), (), (), doomed, 0)))
    return prepared


def _after_window(state: _EmbedState, window: _Window) -> _EmbedState:
    """The state with a window's checkpoint, expected count and counters added to it.

    The expected count grows by the window's `passages` (from text, so the same on every
    repeat), and the counters by what the window wrote.
    """
    return replace(
        state,
        repair_last_page_id=window.last_page_id,
        repair_expected=state.repair_expected + window.passages,
        repair_pages=state.repair_pages + window.pages,
        repair_fixed=state.repair_fixed + window.touched,
        repair_embedded=state.repair_embedded + len(window.embed_ids),
        repair_moved=state.repair_moved + len(window.moves),
        repair_kept=state.repair_kept + window.kept,
        repair_deleted=state.repair_deleted + len(window.deletes),
    )


def _advance_sweep(ctx: _SweepContext, window: _Window) -> None:
    """Move the sweep's checkpoint past a window that is fully written, and log progress.

    As `_advance` does for the apply: the state is written after the writes returned, never
    before, and the trip is checked against the counters just persisted.

    Raises:
        EmbedRefused: The trip (`_check_repair_trip`).
    """
    ctx.state = _after_window(ctx.state, window)
    _write_state(ctx.state_path, ctx.state)
    if ctx.sweep_progress is not None:
        ctx.sweep_progress.report(ctx.name, ctx.state)
    _check_repair_trip(ctx.name, ctx.state)


def _check_repair_trip(name: str, state: _EmbedState, *, deleting: int = 0) -> None:
    """Refuse a repair that embeds or deletes far more than damage explains.

    Reads the persisted counters, so it holds across restarts, as `_check_trip` does.

    Args:
        name: The collection, for the message.
        state: The state, whose `repair_embedded` and `repair_deleted` are checked.
        deleting: Points about to be deleted that the state does not count yet: the tail
            (`_sweep`), which is checked before any of it is deleted, so a store that lacks
            every page above its first (a truncated one) cannot take the collection's pages
            with it before the trip speaks.

    Raises:
        EmbedRefused: `repair_embedded` or `repair_deleted` plus `deleting` passed
            `_REPAIR_TRIP_POINTS`. Counts only. What was written stays: the pages done are right,
            and the rest are where they were.
    """
    if max(state.repair_embedded, state.repair_deleted + deleting) > _REPAIR_TRIP_POINTS:
        done = f"embedded {state.repair_embedded} and deleted {state.repair_deleted} points"
        if deleting:
            done += f", and is about to delete {deleting} more above the store's last page"
        msg = (
            f"the repair of {name} has {done}, more than the {_REPAIR_TRIP_POINTS} that damage "
            f"explains; the article store of snapshot {state.applied_snapshot} is probably not "
            "the one the vectors reflect, or is incomplete. Run `embed --full`"
        )
        raise EmbedRefused(msg)


def _scan_tail(client: QdrantClient, name: str, after: int) -> tuple[int, list[int]]:
    """The points of pages above the store's last page, found and not touched.

    The sweep's blocks end at the store's last page; whatever lies above it is the tail. A
    scroll by id of everything above `after` (`_scroll_ids`; empty on a healthy collection, and
    short: it reads from the first id above the last page to the end).

    Args:
        client: A Qdrant client.
        name: The collection.
        after: The sweep's checkpoint once every store page is done: the store's last page id.

    Returns:
        `(pages, point_ids)`: the number of distinct page ids, and the ids in ascending order.
    """
    found = _scroll_ids(client, name, after + 1, None, False)
    return len(found), sorted(point_id for points in found.values() for point_id, _ in points)


def _delete_tail(client: QdrantClient, name: str, point_ids: Sequence[int]) -> None:
    """Delete the tail's points, `_DELETE_POINTS` to a request, each acknowledged.

    Idempotent, so a repeat after a crash finds nothing left to delete.
    """
    for first in range(0, len(point_ids), _DELETE_POINTS):
        doomed: list[models.ExtendedPointId] = list(point_ids[first : first + _DELETE_POINTS])
        _retried(
            partial(
                client.delete,
                collection_name=name,
                points_selector=models.PointIdsList(points=doomed),
                wait=True,
            ),
            "delete",
        )


async def _sweep(ctx: _SweepContext) -> None:
    """Sweep the store's pages past the checkpoint, then the points above its last page.

    Raises:
        EmbedRefused: The trip, or the store is not the one the signatures were read from.
        EmbedError: The embedding server failed for good; run again to resume.
    """
    after = ctx.state.repair_last_page_id
    total = ctx.target_store.count()
    ctx.sweep_progress = _SweepProgress(
        ctx.tuning.clock,
        ctx.tuning.progress_seconds,
        total,
        ctx.state,
        ctx.times,
        publisher=ProgressPublisher(ctx.config.data_dir, ctx.name, "repair", "pages"),
    )
    logger.info(
        "repair %s: sweeping the %d pages of snapshot %s after page id %d",
        ctx.name,
        total,
        ctx.state.applied_snapshot,
        after,
    )
    with contextlib.closing(_sweep_entries(ctx.target_store, after)) as entries:
        await _run_windows(ctx, entries, advance=True)
    pages, point_ids = await asyncio.to_thread(
        _scan_tail, ctx.client, ctx.name, ctx.state.repair_last_page_id
    )
    if point_ids:
        # Scan, check the trip, and only then delete: counted after the delete, a store that
        # lacked most of its pages would already have lost the collection's by the time it spoke.
        # A refusal changes nothing, and a rerun finds the same tail and refuses again.
        _check_repair_trip(ctx.name, ctx.state, deleting=len(point_ids))
        await asyncio.to_thread(_delete_tail, ctx.client, ctx.name, point_ids)
        ctx.state = replace(
            ctx.state,
            repair_pages=ctx.state.repair_pages + pages,
            repair_fixed=ctx.state.repair_fixed + pages,
            repair_deleted=ctx.state.repair_deleted + len(point_ids),
        )
        _write_state(ctx.state_path, ctx.state)


def _restart_sweep(ctx: _SweepContext) -> None:
    """Send the sweep back to the first page, with nothing counted done: the state, written.

    Only `repair_pages` goes back to zero: it is the progress of the pass in hand (pages done of
    the store's total, so the second pass's percentage and rate are its own). `repair_fixed` stays
    with `repair_embedded`, `repair_moved`, `repair_kept` and `repair_deleted`, which the state
    documents as cumulative over every pass and which the trip budgets (`_check_repair_trip`): a
    page the second pass writes again, because its first write did not take, is counted twice,
    which says the work done and not the pages distinct.
    """
    ctx.state = replace(ctx.state, repair_last_page_id=-1, repair_expected=0, repair_pages=0)
    _write_state(ctx.state_path, ctx.state)


async def _run_repair_pending(ctx: _SweepContext) -> int:
    """Sweep, count, settle and count again, sweeping once more for each way the count is wrong.

    The catch-up's endgame (`_run_pending`) for a repair. The expected count is the passages of
    every page of the store, so a count that differs after a sweep is a write that did not take
    (a lost upsert of a brand-new id, which a sweep reads nothing to find) and the remedy is the
    sweep again, from the first page, which is idempotent and writes only what is still wrong.
    Once is enough to cure a lost write and not enough to loop on a defect, so a second wrong
    count refuses. As for the catch-up, a count that is right is not yet safe to record: it was
    read from what Qdrant acknowledged, which a power cut can still take back
    (`_SETTLE_SECONDS`), so the run waits that long and counts again, and a count that moved
    sweeps again, once.

    Returns:
        The exact point count, equal to the expected one, after the settling wait.

    Raises:
        EmbedRefused: The count is still wrong after the second sweep or after the second
            settling wait, or the trip fired.
    """
    reswept = resettled = False
    while True:
        await _sweep(ctx)
        count = await asyncio.to_thread(_exact_count, ctx.client, ctx.name)
        expected = ctx.state.repair_expected
        if count == expected:
            logger.info(
                "repair %s: swept; waiting %.0f s for what was written to reach the disk",
                ctx.name,
                _SETTLE_SECONDS,
            )
            await ctx.tuning.sleep(_SETTLE_SECONDS)
            count = await asyncio.to_thread(_exact_count, ctx.client, ctx.name)
            if count == expected:
                return count
            if resettled:
                msg = (
                    f"{ctx.name} held {expected} points when the repair had swept it and {count} "
                    "after waiting for them to reach the disk, twice. Run `embed --repair "
                    "--dry-run` to see what is wrong, or `embed --full`"
                )
                raise EmbedRefused(msg)
            resettled = True
            logger.warning(
                "repair %s: %d points after the wait where %d were counted before it; "
                "sweeping again",
                ctx.name,
                count,
                expected,
            )
        else:
            if reswept:
                msg = (
                    f"{ctx.name} holds {count} points after the repair swept every page twice, "
                    f"where the store of snapshot {ctx.state.applied_snapshot} gives "
                    f"{expected}. Run `embed --repair --dry-run` to see what is wrong, or "
                    "`embed --full`"
                )
                raise EmbedRefused(msg)
            reswept = True
            logger.warning(
                "repair %s: %d points where %d are expected after a sweep; sweeping again",
                ctx.name,
                count,
                expected,
            )
        _restart_sweep(ctx)


def _finish_repair(ctx: _SweepContext, count: int) -> None:
    """Record the repair as done: the exact count, and no repair pending.

    Writes the state with every repair field back to its default, so that the catch-up's base
    check (`_checked_base`) passes again. `ctx.state` is left as it was, so the caller can still
    report the counters.

    Args:
        ctx: The run.
        count: The exact point count, equal to the expected one.
    """
    state = ctx.state
    done = replace(
        state,
        passages=count,
        articles=ctx.target_store.count(),
        repair_phase="",
        repair_last_page_id=-1,
        repair_expected=0,
        repair_pages=0,
        repair_fixed=0,
        repair_embedded=0,
        repair_moved=0,
        repair_kept=0,
        repair_deleted=0,
    )
    _write_state(ctx.state_path, done)
    ProgressPublisher(ctx.config.data_dir, ctx.name, "repair", "pages").clear()
    logger.info(
        "repair %s complete: %d points as the store of snapshot %s says (%d pages needed work: "
        "%d embedded, %d moved, %d kept, %d deleted)",
        ctx.name,
        count,
        state.applied_snapshot,
        state.repair_fixed,
        state.repair_embedded,
        state.repair_moved,
        state.repair_kept,
        state.repair_deleted,
    )


def _repair_report(
    state: _EmbedState, passages: int, seconds: float, *, dry_run: bool
) -> RepairReport:
    """A report of a repair, or of a dry run's survey, with the counters the state holds."""
    return RepairReport(
        pages=state.repair_pages,
        fixed=state.repair_fixed,
        embedded=state.repair_embedded,
        moved=state.repair_moved,
        kept=state.repair_kept,
        deleted=state.repair_deleted,
        passages=passages,
        expected=state.repair_expected,
        seconds=seconds,
        dry_run=dry_run,
    )


async def _survey(ctx: _SweepContext, began: float) -> RepairReport:
    """The dry run: sweep every page as a repair would, read-only, and say what it would write.

    The same windows a repair builds, with no commit: the pages are prepared by the same builder
    threads, `reconcile`d, and packed, and the counters of what each window holds are added up
    in a state that is never written. A move's source vector is read (a read), nothing is
    embedded and nothing is written, not even the state. Always from the first page: a dry run
    reports the whole collection, whatever a pending repair has done.

    Returns:
        The report: pages swept, pages that disagree, what would be written, the exact count now
        and the count the store gives.
    """
    held = await asyncio.to_thread(_exact_count, ctx.client, ctx.name)
    total = ctx.target_store.count()
    tally = replace(
        ctx.state,
        repair_last_page_id=-1,
        repair_expected=0,
        repair_pages=0,
        repair_fixed=0,
        repair_embedded=0,
        repair_moved=0,
        repair_kept=0,
        repair_deleted=0,
    )
    progress = _SweepProgress(
        ctx.tuning.clock, ctx.tuning.progress_seconds, total, tally, ctx.times
    )
    logger.info(
        "repair %s: a dry run over the %d pages of snapshot %s",
        ctx.name,
        total,
        tally.applied_snapshot,
    )
    with contextlib.closing(_sweep_entries(ctx.target_store, -1)) as entries:
        read_ahead = _ReadAhead(ctx, entries)
        try:
            while True:
                waiting = ctx.tuning.clock()
                window = await read_ahead.next_window()
                ctx.times.build += ctx.tuning.clock() - waiting
                if window is None:
                    break
                tally = _after_window(tally, window)
                progress.report(ctx.name, tally)
        finally:
            read_ahead.stop()
            await read_ahead.join()
    pages, point_ids = await asyncio.to_thread(
        _scan_tail, ctx.client, ctx.name, tally.repair_last_page_id
    )
    tally = replace(
        tally,
        repair_pages=tally.repair_pages + pages,
        repair_fixed=tally.repair_fixed + pages,
        repair_deleted=tally.repair_deleted + len(point_ids),
    )
    return _repair_report(tally, held, ctx.tuning.clock() - began, dry_run=True)


def _check_store(name: str, store: ArticleStore, state: _EmbedState) -> None:
    """Refuse a store that is not the collection's, as far as its size says.

    The sweep deletes every point of a page the store lacks, so a truncated store, or another
    month's, would take pages with it. The state recorded the store's article count when its run
    completed (`_finish`), which a store of that snapshot has still.

    Raises:
        EmbedRefused: The store is empty, or its article count is further than
            `_REPAIR_STORE_TOLERANCE` from the state's.
    """
    articles = store.count()
    if articles == 0:
        msg = f"the article store of snapshot {state.applied_snapshot} is empty; nothing to sweep"
        raise EmbedRefused(msg)
    allowed = _REPAIR_STORE_TOLERANCE * state.articles
    if state.articles and abs(articles - state.articles) > allowed:
        msg = (
            f"the article store of snapshot {state.applied_snapshot} has {articles} articles, but "
            f"{name} was completed over {state.articles}; it is not the store its vectors "
            "reflect, and a repair from it would delete the pages it lacks. Run `embed --full`"
        )
        raise EmbedRefused(msg)


async def run_repair(
    config: MirrorConfig,
    client: QdrantClient,
    embedder: Embedder | None,
    *,
    dry_run: bool = False,
    clock: Callable[[], float] = time.monotonic,
    window_pages: int = _WINDOW_PAGES,
    window_vectors: int = _WINDOW_VECTORS,
    windows_queued: int = _WINDOWS_QUEUED,
    builders: int = _BUILDERS,
    scroll_pages: int = _SWEEP_PAGES,
    progress_seconds: float = _PROGRESS_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> RepairReport:
    """Bring the semantic collection back to exactly what the store of its snapshot says it holds.

    Sweeps every page of the store of the collection's `applied_snapshot` and every point of the
    collection (module docstring, "the repair"): extra ids and the points of pages the store
    lacks are deleted, a stale copy is overwritten, a point whose vector is provably right is
    kept, and nothing else is written. Ends on the exact count the store gives and records it, so
    that a catch-up's base check passes again. Checkpointed and resumable: a pending repair
    resumes from its checkpoint. The caller holds the build lock.

    With `dry_run` the same sweep reads and writes nothing, and the report says how many pages
    disagree and how many points are extra: run it first.

    Args:
        config: Service settings (`data_dir`, `embedding_*`).
        client: A Qdrant client for the loopback server.
        embedder: Provides one vector per text; closed by the caller. May be None only on a dry
            run.
        dry_run: Sweep, log the counts and return, writing nothing (not even the state).
        clock: Monotonic seconds, for progress lines and the report.
        window_pages: Most pages in one window (the commit unit, `_WINDOW_PAGES`).
        window_vectors: Vectors (texts to embed plus moves) at which a window closes.
        windows_queued: Windows that may be in progress at once.
        builders: Threads that prepare blocks at once (`_BUILDERS`).
        scroll_pages: Store pages in a block (`_SWEEP_PAGES`).
        progress_seconds: Seconds between progress lines.
        sleep: Awaited for `_SETTLE_SECONDS` once, between a count that is right and recording
            the repair as done. Tests pass a recorder; nothing else waits.

    Returns:
        What was (or on a dry run would be) done: counts only.

    Raises:
        ValueError: `embedder` is None and `dry_run` is False, or `builders` or `scroll_pages` is
            below 1.
        EmbedRefused: The collection cannot be repaired and a person must decide (no complete
            semantic collection, other settings than the configuration's, a catch-up pending, a
            Qdrant older than `_QDRANT_FIXED_VERSION` on a run that writes, no store of the applied
            snapshot or one that is not the collection's, the trip, a count that is wrong after
            the second sweep). The state is intact and a repair in progress resumes at the next
            run.
        EmbedError: The embedding server failed for good, or a vector did not match its text.
            The state is intact: run again to resume.
        Exception: Whatever Qdrant or the store raise. The state is intact: run again to resume.
    """
    if embedder is None and not dry_run:
        msg = "a repair that writes needs an embedder; only a dry run may go without one"
        raise ValueError(msg)
    if builders < 1 or scroll_pages < 1:
        msg = f"builders and scroll_pages must be positive, not {builders} and {scroll_pages}"
        raise ValueError(msg)
    began = clock()
    resolved = _resolve_collection(config, client)
    state = resolved.state
    if state.catchup_target:
        msg = (
            f"a catch-up of {resolved.name} to snapshot {state.catchup_target} is pending, and the "
            "collection holds both months until it finishes; run `embed` to finish it first (a "
            "repair sweeps the one snapshot the state reflects), or `embed --full`"
        )
        raise EmbedRefused(msg)
    _require_fixed_qdrant(client, "repair", dry_run=dry_run)
    store = _open_old_store(config, state.applied_snapshot)
    try:
        _check_store(resolved.name, store, state)
        ctx = _SweepContext(
            config=config,
            client=client,
            name=resolved.name,
            state_path=resolved.state_path,
            target_store=store,
            old_store=store,
            embedder=embedder or _NoEmbedder(),
            semaphore=asyncio.Semaphore(config.embedding_concurrency),
            tuning=_Tuning(
                window_pages,
                window_vectors,
                windows_queued,
                builders,
                scroll_pages,
                clock,
                progress_seconds,
                sleep,
            ),
            state=state,
        )
        if dry_run:
            return await _survey(ctx, began)
        if state.repair_phase == _SWEEP:
            # A repair that tripped refuses again at once, before it builds a window.
            _check_repair_trip(ctx.name, state)
            logger.info(
                "repair %s: resuming the sweep after page id %d",
                ctx.name,
                state.repair_last_page_id,
            )
        else:
            ctx.state = replace(state, repair_phase=_SWEEP)
            _write_state(ctx.state_path, ctx.state)
        count = await _run_repair_pending(ctx)
        _finish_repair(ctx, count)
        return _repair_report(ctx.state, count, clock() - began, dry_run=False)
    finally:
        store.close()
