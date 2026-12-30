"""The mirror's HTTP surface: search, windowed article reads, health and the MCP door.

Called over the LAN with a bearer key: by the primary client (the one holding
`WIKI_MIRROR_API_KEY`) on the REST routes, and by other agents (Claude Code, ...) through MCP at
`/mcp` (`mcp_server`), each with a key of its own. Everything else, the download, parse and
index stages, runs from the command line
(`wiki_mirror.__main__`), never from a route: the API process runs as a user with no
internet and no write access to the data, whose only outbound connection is the embedding of a
semantic question (`query_embed`, docs/DECISIONS.md D10).

Non-obvious constraints:

* **Every route needs a key, including unknown paths and `/mcp`,** except the reader's sign-in
  page, sign-out and static files; on `/reader` paths the key may also come in the reader's cookie
  (`_Guard`). Authentication is a pure ASGI middleware (`_Guard`), so an unauthenticated caller
  cannot even learn which paths exist, and it runs before request validation. The key is the
  primary key (`WIKI_MIRROR_API_KEY`, client `primary`; never accepted from the cookie) or one in
  the live clients file (`keys.ClientKeys`: hashed, compared in constant time, re-read when the
  file changes, so a key added or revoked works at once without a restart).
  The matched client name is on `request.state.client` and in every log line of the request.
  It is *not* `BaseHTTPMiddleware`: that wraps the response body in a second task and stream,
  which is the wrong thing to put in front of a transport that owns its own tasks and streaming.
* **`X-Request-ID` is accepted if it matches `^[A-Za-z0-9._:-]{1,64}$`**, otherwise replaced by
  a generated one, and either way echoed on the response and carried in every log line.
* **Query text is never logged.** Questions can be personal, so a search is logged as its
  length and result count only; the access log is off in `serve` for the same reason (it would
  print the query string of `GET /v1/wiki/article?title=...`).
* **Errors are `{"error": "<code>", "detail": "<short>"}`** and never carry the offending input.
  `503 not_ready` means there is no snapshot to serve yet (the first build has not finished; the
  service notices it by itself within `serving.ALIAS_RECHECK_SECONDS`, no restart).
* **The service follows the alias and the index state.** Each request reads the snapshot it holds
  a lease on (`serving.ServedSnapshot`), which opens the next snapshot's article store when a
  build moves the Qdrant alias, or when the aliased collection's `applied_snapshot` moves (W3's
  in-place monthly update), so new data reaches the API without a restart. If the new store
  cannot be opened, or the collection has no usable index state, the old one keeps serving and
  `/v1/wiki/health` says `degraded` (the log says why).
* **A mirror that stops refreshing shows on health.** `degraded` also means the snapshot being
  served is more than `STALE_AFTER_DAYS` old (a monthly build that has been failing quietly), its
  last build failed, or its index was cut by a different chunker than this code's. The body keeps
  its shape; the reason for `degraded` is in the log, once per change, and in `reasons`.
* **Health says why it is `degraded`.** `reasons` is a list of short plain sentences, empty when
  the status is anything else. Besides the causes above it names six that the maintenance
  job's record adds: the record is more than `MAINTENANCE_STALE_MINUTES` old (its timer or the
  job has stopped), Qdrant was restarted after a failure within `QDRANT_CRASH_REPORT_HOURS`,
  Qdrant is above `QDRANT_MEMORY_WARN_FRACTION` of its memory cap, a collection is held by the
  crash-loop guard, Qdrant's unit is unreadable or not installed, and a served collection holds
  another number of points than its state says (count drift, D18). It also names the five that
  the nightly update and a hung build add (docs/DECISIONS.md D12): the last update was held,
  failed or rolled back, updates have been deferred for more than `UPDATE_DEFERRED_DAYS`, and a
  running build has not stamped its state for `BUILD_STALLED_HOURS`. Two more stand alone: the
  semantic index being left behind (complete, but of an older snapshot than the one served for
  more than `SEMANTIC_BEHIND_DAYS`: the unattended catch-up did not run or did not finish, D15),
  and a repair left pending with no write for `REPAIR_STALLED_HOURS` (D18; while a repair is
  pending the state promises no count, so a refused or killed repair would otherwise leave
  health `ok` for good, and a running one writes every window).
  Count drift exists because Qdrant 1.12.4 gave back deleted points on a restart (2026-12-04) and
  nothing else would have said so before the next catch-up refused. Health does not count (an
  exact count takes seconds and health is polled): it reads the counts the maintenance job
  records (`maintenance_record.CountReport`) and ignores one that the state has moved on from.
  A reason never carries a key, a query or article text, nor any free text read from a file.
* **`status` is the one field a monitor watches** (D12): anything but `ok` means a person should
  look, and a box that does not answer is the same alarm. These extra causes only turn a serving
  mirror (`ok` or `degraded`) `degraded`; `building` and `empty` say more than they would.
* **Health also shows the semantic collection and the maintenance record.** `semantic` is the
  collection the `wikipedia_semantic` alias points at, asked live from Qdrant (status, optimizer,
  counts, whether its embedding run completed); `maintenance` is the record the maintenance job
  leaves (`maintenance_record`). Both are `null` when there is none, and neither changes the
  status by itself: nothing depends on the semantic collection unless a search asks for it, so an
  unpaired one (still indexing, or a month behind for a day) is not a fault. (The maintenance
  record's *age*, a recent crash, memory pressure and a semantic index more than
  `SEMANTIC_BEHIND_DAYS` behind the snapshot served do, as above.)
* **Search has three modes, one result shape** (`search`): `lexical` (the default), `semantic` and
  `hybrid`. A `semantic` or `hybrid` request that cannot be served is `503 semantic_unavailable`
  with a plain reason (no semantic index for the snapshot served, or the embedding server did not
  answer), never keyword results under another mode's name (docs/DECISIONS.md D10). The embedding
  is the one outbound connection this process makes: to `embedding_url` only, with the API's own
  `EMBEDDING_API_KEY`; the firewall allows nothing else.
* **Overload is `503 search_busy`.** A search that finds every Qdrant search slot taken for the
  whole wait (`search.SEARCH_MAX_IN_FLIGHT`, `search.SEARCH_SLOT_WAIT_SECONDS`) is refused with a
  fixed sentence and never sent: queries queued inside Qdrant outlive the requests that wanted
  them.
* **Health also lists `search_modes`**, the modes a search can use right now, and the reason
  semantic is off in the `semantic` block (`searchable_reason`).
* **Health also shows how far a long semantic run has got** (`semantic_progress`, read from the
  file `progress` leaves): collection, activity, done, total, unit, percent, the time of the last
  record, whether it has stalled and the seconds left. It is `null` unless the run's own state says
  something is still pending, and it never changes the status.
* **Health also carries the last code update** (`update`: when, from and to which commit, and
  the outcome: `updated`, `current`, `deferred`, `held`, `failed` or `rolled_back`, and
  `deferred_since`, when a run of deferrals began), read from the file `deploy/update.sh` leaves.
  It is `null` when there is none. The outcomes `held`, `failed` and `rolled_back`, and a
  deferral older than `UPDATE_DEFERRED_DAYS`, turn the status `degraded`, as above.
* **Only HTTP is served.** `_Guard` refuses any other ASGI scope type (a websocket upgrade is
  closed with 1008) rather than let it reach a route; `lifespan` passes, since the server needs it.

See docs/DESIGN.md sections 6 and 12.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
import weakref
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Final

from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wiki_mirror.build import read_build_state
from wiki_mirror.config import MirrorConfig
from wiki_mirror.embed import ALIAS as SEMANTIC_ALIAS
from wiki_mirror.embed import (
    semantic_index_complete,
    semantic_index_info,
    semantic_recorded_passages,
    semantic_repair_stamp,
)
from wiki_mirror.index import recorded_passages
from wiki_mirror.keys import ClientKeys
from wiki_mirror.maintenance_record import (
    MAX_TEXT_CHARS,
    CountReport,
    MaintenanceRecord,
    read_maintenance_record,
    record_as_dict,
)
from wiki_mirror.mcp_server import MCP_PATH, build_mcp_door
from wiki_mirror.mediacache import MediaNotifier
from wiki_mirror.progress import read_progress
from wiki_mirror.reader.auth import (
    build_auth_router,
    client_from_cookie,
    is_cross_site,
    is_public_path,
    is_reader_path,
    sign_in_redirect,
)
from wiki_mirror.reader.pages import build_pages_router
from wiki_mirror.records import MAX_PAGE_ID
from wiki_mirror.search import (
    SearchBusyError,
    SearchMode,
    SemanticUnavailableError,
    reply_as_dict,
)
from wiki_mirror.serving import ServedSnapshot, Serving
from wiki_mirror.update_record import read_update_record, record_time

__all__ = ["HealthSource", "SearchBody", "ServiceHealth", "build_service", "create_app"]

logger = logging.getLogger("wiki_mirror.api")

#: What a caller may send as `X-Request-ID`; anything else is replaced.
_REQUEST_ID: Final = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")

#: Build phases in which a build is running and nothing may be served yet.
_BUILDING_PHASES: Final = frozenset({"downloading", "parsing", "indexing"})

#: Days past a snapshot's date after which health calls the mirror `degraded`. Snapshots are
#: monthly (docs/DESIGN.md section 5), so 40 days is a month plus a week and a half: room for one
#: late or retried build, but not for a build that has been failing for a whole cycle.
STALE_AFTER_DAYS: Final = 40

#: Minutes past the maintenance record's `ran_at` after which health calls the mirror `degraded`.
#: The timer fires every 15 minutes, so 60 is four missed runs in a row: the timer is off or the
#: job is failing before it can write, not one slow or skipped run.
MAINTENANCE_STALE_MINUTES: Final = 60

#: Hours after a Qdrant restart following a failure during which health stays `degraded`.
#: systemd brings Qdrant back in seconds, so the crash would otherwise vanish from health at once;
#: a day is long enough for the operator to see it on the next look and read why.
QDRANT_CRASH_REPORT_HOURS: Final = 24

#: Fraction of Qdrant's memory cap (anonymous memory, which cannot be given back) above which
#: health is `degraded`. The kernel's OOM kill comes at the cap itself; 90% leaves a margin to act
#: in, as the 2026-10-23 kill (HNSW graphs built in RAM) showed there was none to spare.
QDRANT_MEMORY_WARN_FRACTION: Final = 0.9

#: Days of unbroken deferrals of the nightly update after which health is `degraded`. An update
#: defers while the build lock is held, and the longest legitimate holder is the full embedding
#: run, measured at about 3 days (2026-10-20 to 2026-10-22, docs/ROADMAP.md W2); 4 days is that
#: plus a day's margin, so a long semantic run does not raise it but a lock held by something
#: stuck does.
UPDATE_DEFERRED_DAYS: Final = 4

#: Hours since a running build last stamped its state after which health is `degraded`. A normal
#: build stamps `updated_at` after every downloaded chunk (about 6 s), every parsed chunk (minutes)
#: and every 20 indexed batches (about 10 s; a Qdrant stall measured at 144 s on 2026-10-17, and
#: at worst 3 tries of 600 s each per upsert before the build fails by itself), and waits for
#: nothing between stages, so the longest normal gap is minutes. 12 hours is far past that, yet
#: still soon enough for a monitor to catch a hung build within the day.
BUILD_STALLED_HOURS: Final = 12

#: Days a served snapshot may go with the semantic index still on an older one before health is
#: `degraded`. The catch-up starts by itself after the build swaps in and takes about 2 to 6 hours
#: plus about 2 more of indexing (measured 2026-11-29), so 2 days covers a retry day. Past that the
#: same rule catches a refused catch-up, a dead embedding server and a run cut off by a reboot,
#: none of which anyone is watching.
SEMANTIC_BEHIND_DAYS: Final = 2

#: Hours since a pending repair of the semantic collection last wrote its state after which health
#: is `degraded`. A running repair writes the state after every window (1,024 pages: seconds to a
#: few minutes), and its longest silences are the exact counts at the end (each under the 600 s a
#: count may take, `embed._COUNT_TIMEOUT_SECONDS`) and the 60 s wait between them, so nothing
#: legitimate is quiet for 2 hours. Past that, the repair was refused, killed or left unfinished,
#: and until it finishes the state promises no count, so the count check cannot see drift. The
#: lock is not the test: the API user does not open the build lock, and an embed run writes no
#: build state (`embed.semantic_repair_stamp`).
REPAIR_STALLED_HOURS: Final = 2

#: Minutes after a semantic run's last progress record beyond which health calls the progress
#: `stalled` and stops giving an estimate. A run publishes about once a minute while it commits
#: work, and its quiet stretches (planning, the final audit and count, the 60 s settle) last a few
#: minutes.
PROGRESS_STALLED_MINUTES: Final = 10

#: The time format of the maintenance record (`maintenance_record`): UTC, second resolution.
_RECORD_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"

#: Produces the body of `GET /v1/wiki/health`.
HealthSource = Callable[[], dict[str, Any]]


class SearchBody(BaseModel):
    """The body of `POST /v1/wiki/search`."""

    model_config = ConfigDict(extra="forbid")

    #: Keywords or a question; the lexical encoder drops stop-words. Never logged.
    query: str = Field(min_length=1, max_length=500)
    #: Most articles to return.
    limit: int = Field(default=8, ge=1, le=20)
    #: How to rank. `lexical` stays the default until the golden set and the fusion-weight check
    #: pass (docs/ROADMAP.md W2 items 5 and 6); `semantic` and `hybrid` are opt-in.
    mode: SearchMode = "lexical"


class ServiceHealth:
    """Works out the health report from the build state, the alias and the snapshot served.

    The report keeps its shape from release to release; new keys are added, none renamed:

    * `status`: `ok`, `degraded`, `building` or `empty`; `reasons` says why it is `degraded`.
    * `reasons`: short plain sentences, empty unless `status` is `degraded`.
    * `snapshot`, `applied_snapshot`, `articles`, `passages`, `collection`, `build`: the lexical
      index being served and the build state. A running build whose state has not been stamped
      for `BUILD_STALLED_HOURS` makes `status` `degraded`.
    * `update`: the last run of `deploy/update.sh`, or null. A `held`, `failed` or `rolled_back`
      outcome, or a deferral older than `UPDATE_DEFERRED_DAYS`, makes `status` `degraded`.
    * `semantic`: the collection behind the `wikipedia_semantic` alias as Qdrant reports it now
      (`collection`, `status`, `optimizer_status`, `points`, `indexed_vectors`, `segments`, and
      `complete`, whether its embedding run finished, and `searchable_reason`, the plain reason
      `semantic` and `hybrid` searches cannot be served now, or null when they can), or null
      when there is no such alias or Qdrant could not be asked. By itself it does not change
      `status`: an unpaired semantic index is not a fault, because nothing depends on it by
      default. Only a complete one of an older snapshot than the one served for more than
      `SEMANTIC_BEHIND_DAYS` makes `status` `degraded`; a box with no semantic index never is.
    * `semantic_progress`: how far a pending embedding, catch-up or repair run has got
      (`collection`, `activity`, `done`, `total`, `unit`, `percent`, `updated_at`, `stalled`,
      `eta_seconds`), or null when there is no record or its run has nothing pending. It is
      `stalled` after `PROGRESS_STALLED_MINUTES` without a record, and never changes `status`.
    * `maintenance`: the maintenance job's last record (`maintenance_record`), or null when there
      is no trustworthy one (the normal state before the timer is first enabled). Its age, a
      recent Qdrant crash, Qdrant's memory against its cap, a collection held by the crash-loop
      guard, an unreadable or missing Qdrant unit and count drift (a served collection holding
      another number of points than its state says, D18) can make `status` `degraded`; so can a
      repair left pending with no write for `REPAIR_STALLED_HOURS`.
    * `search_modes`: the modes a search can use right now (`lexical`, and `semantic` and `hybrid`
      when the semantic index is paired with the snapshot served), empty while nothing is served.
      Read from the pairing `serving` keeps; the embedding server is never called.
    """

    def __init__(
        self,
        config: MirrorConfig,
        served: ServedSnapshot,
        client: QdrantClient,
        *,
        state_reader: Callable[[Any], Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        stale_after_days: int = STALE_AFTER_DAYS,
    ) -> None:
        """Remember what to look at.

        Args:
            config: Service settings (`data_dir`, where the build state lives).
            served: The holder of the snapshot being served; asked, each time, where the alias
                points and whether the matching store is open.
            client: The Qdrant client, asked how many passages the alias holds.
            state_reader: Reads the build state; defaults to `build.read_build_state`.
            clock: The current time, UTC; tests inject theirs. Defaults to the system clock.
            stale_after_days: Age of the served snapshot, in days, past which the mirror is
                `degraded`.
        """
        self._config = config
        self._served = served
        self._client = client
        self._read_state = state_reader or read_build_state
        self._clock = clock or (lambda: datetime.now(UTC))
        self._stale_after = stale_after_days
        self._stale_logged = False
        self._stale_reason = ""
        # Which of the record-derived causes (maintenance, update, stalled build) are currently
        # raised, so each is logged once when it starts and once when it clears (see `_track`).
        self._raised: set[str] = set()
        self._semantic_failing = False
        self._count_failing = False
        # The route is a plain `def`, so FastAPI runs overlapping polls in a thread pool, and they
        # share the "logged once" state above and the staleness flag. One lock guards all of it
        # (never held across a call to Qdrant, and never taken twice by one call: not reentrant).
        self._lock = threading.Lock()
        # Counting a 7M-row table on every health poll would be wasteful, and a store never
        # changes while it is open. Keyed by (collection, applied snapshot): one entry per store
        # ever served. The collection alone would go stale when an in-place update (W3) opens
        # next month's store under the same collection name.
        self._articles: dict[tuple[str, str], int] = {}

    def __call__(self) -> dict[str, Any]:
        """The health report; never raises (a health route that fails reports nothing)."""
        build = self._build()
        passages = 0
        counted = True
        with self._served.lease(fresh=True) as serving:
            collection = self._served.alias
            problem = self._served.problem
            if collection is not None:
                try:
                    passages = int(
                        self._client.count(collection_name=collection, exact=False).count
                    )
                except Exception as exc:
                    # Deliberately broad: the client raises its own family of errors for a
                    # server that is down, restarting or refusing, and health must still
                    # answer, as "degraded". Only the type is logged, once per outage: a
                    # traceback on every poll would drown the log while Qdrant is down.
                    self._note_count(type(exc).__name__)
                    counted = False
                else:
                    self._note_count(None)
            articles = self._article_count(serving)
            # From the pairing `serving` keeps (local state and Qdrant): health never calls the
            # embedding server, which a poll must not wait on.
            modes = list(serving.search.modes) if serving is not None else []
            searchable_reason = serving.search.semantic_reason if serving is not None else None
            snapshot = serving.store.snapshot.date if serving is not None else None
            applied = serving.applied_snapshot if serving is not None else None
            stale = self._is_stale(snapshot)
            status, reasons = self._status(build, collection, serving, problem, counted, stale)
        record = read_maintenance_record(self._config.data_dir)
        update = read_update_record(self._config.data_dir)
        semantic = self._semantic(counted, searchable_reason)
        # These causes only turn a serving mirror `degraded`; while a build runs or nothing is
        # built yet, `building` and `empty` say more than a stale timer would. They are still
        # tracked in that case so their log lines stay paired.
        extra = [
            *self._maintenance_reasons(record),
            *self._update_reasons(update),
            *self._build_stalled_reasons(build),
            *self._semantic_behind_reasons(semantic, applied, build),
            *self._count_drift_reasons(record, collection, semantic, build),
            *self._repair_pending_reasons(semantic),
        ]
        if status in ("ok", "degraded") and extra:
            status, reasons = "degraded", [*reasons, *extra]
        return {
            "status": status,
            "reasons": reasons,
            "snapshot": snapshot,
            "applied_snapshot": applied,
            "articles": articles,
            "passages": passages,
            "collection": collection,
            "build": build,
            # The last code update (update.sh), or null if none is recorded. A held, failed or
            # rolled-back update leaves the previous code serving, but it needs a person and
            # nothing else will say so, hence `_update_reasons`; reading it can never fail health
            # (update_record).
            "update": update,
            "semantic": semantic,
            "semantic_progress": self._semantic_progress(),
            "maintenance": None if record is None else record_as_dict(record),
            "search_modes": modes,
        }

    def _semantic(self, counted: bool, searchable_reason: str | None) -> dict[str, Any] | None:
        """The collection the semantic alias points at, asked from Qdrant now.

        Args:
            counted: Whether the passage count succeeded this poll. When it did not, Qdrant is
                down or hung and asking again would cost health a second and third timeout for
                nothing, so the lookup is skipped.
            searchable_reason: Why `semantic` and `hybrid` searches cannot be served now (the
                holder's verdict, `WikiSearch.semantic_reason`), or None when they can.

        Returns:
            Its status, optimizer status, counts, whether its embedding run completed and
            `searchable_reason`; None when the alias does not exist or Qdrant could not be asked
            (logged, never raised: health must answer, and nothing depends on the semantic index
            unless a search asks for it).
        """
        if not counted:
            return None
        try:
            aliases = self._client.get_aliases().aliases
            name = next(
                (a.collection_name for a in aliases if a.alias_name == SEMANTIC_ALIAS), None
            )
            if name is None:
                self._note_semantic_lookup(None)
                return None
            info = self._client.get_collection(name)
        except Exception as exc:
            # Deliberately broad, as for the count above: a Qdrant that is down, restarting or
            # refusing must not stop health from answering. Only the exception's type is logged,
            # and only when the lookup starts failing: a response body could carry anything, and
            # health is polled often.
            self._note_semantic_lookup(type(exc).__name__)
            return None
        self._note_semantic_lookup(None)
        failure = getattr(info.optimizer_status, "error", None)
        return {
            "collection": name,
            "status": info.status.value,
            # Qdrant's own error text, cut as the maintenance record cuts it.
            "optimizer_status": "ok" if failure is None else f"error: {failure}"[:MAX_TEXT_CHARS],
            "points": info.points_count,
            "indexed_vectors": info.indexed_vectors_count,
            "segments": info.segments_count,
            "complete": self._embedding_complete(name),
            "searchable_reason": searchable_reason,
        }

    def _note_semantic_lookup(self, error: str | None) -> None:
        """Log once when the semantic lookup starts failing and once when it recovers.

        Args:
            error: The failure's exception type name, or None when the lookup worked.
        """
        with self._lock:
            if error is not None and not self._semantic_failing:
                logger.warning(
                    "health: the semantic collection could not be asked (%s)",
                    error,
                    extra={"component": "api", "event": "semantic_lookup_failed"},
                )
            elif error is None and self._semantic_failing:
                logger.info(
                    "health: the semantic collection can be asked again",
                    extra={"component": "api", "event": "semantic_lookup_recovered"},
                )
            self._semantic_failing = error is not None

    def _note_count(self, error: str | None) -> None:
        """Log once when the passage count starts failing and once when it recovers.

        Args:
            error: The failure's exception type name, or None when the count worked.
        """
        with self._lock:
            if error is not None and not self._count_failing:
                logger.warning(
                    "health: Qdrant could not be asked (%s)",
                    error,
                    extra={"component": "api", "event": "count_failed"},
                )
            elif error is None and self._count_failing:
                logger.info(
                    "health: Qdrant can be asked again",
                    extra={"component": "api", "event": "count_recovered"},
                )
            self._count_failing = error is not None

    def _embedding_complete(self, name: str) -> bool:
        """Whether the index state file of semantic collection `name` says its run completed.

        An absent, unreadable or malformed file is False: a run nobody can vouch for is not
        complete.
        """
        # Quiet: health polls this, and the reader would otherwise log an unreadable state on
        # every poll.
        return semantic_index_complete(self._config.data_dir, name, quiet=True)

    def _maintenance_reasons(self, record: MaintenanceRecord | None) -> list[str]:
        """The `degraded` causes the maintenance record brings, as plain sentences.

        Each cause is logged once when it starts and once when it clears. No record is not a
        cause: the timer may simply not be enabled yet.

        Args:
            record: The maintenance record, or None when there is none that can be trusted.
        """
        now = self._clock()
        reasons: list[str] = []
        stale = crash = pressure = unreadable = None
        held: dict[str, str] = {}
        if record is not None:
            ran = _record_time(record.ran_at)
            if ran is None:
                stale = "the maintenance job's last run time is unreadable"
            elif now - ran > timedelta(minutes=MAINTENANCE_STALE_MINUTES):
                minutes = int((now - ran).total_seconds() // 60)
                stale = (
                    f"the maintenance job last ran at {record.ran_at}, {minutes} minutes ago; "
                    "its timer or the job has stopped"
                )
            unit = record.qdrant
            crashed = _record_time(unit.last_crash_at) if unit.last_crash_at else None
            if crashed is not None and now - crashed < timedelta(hours=QDRANT_CRASH_REPORT_HOURS):
                crash = f"Qdrant was restarted after a failure at {unit.last_crash_at}"
            if (
                unit.anon_bytes is not None
                and unit.memory_max_bytes
                and unit.anon_bytes > QDRANT_MEMORY_WARN_FRACTION * unit.memory_max_bytes
            ):
                percent = round(100 * unit.anon_bytes / unit.memory_max_bytes)
                pressure = f"Qdrant holds {percent}% of its memory cap and is close to being killed"
            if unit.found is None:
                unreadable = (
                    "the maintenance job could not read Qdrant's unit, so crashes and memory "
                    "are not watched"
                )
            elif unit.found is False:
                unreadable = (
                    "Qdrant's unit is not installed, so the maintenance job does not watch "
                    "crashes and memory"
                )
            for collection in record.collections:
                if collection.held:
                    held[collection.name] = (
                        f"{collection.name} is held by the maintenance job: {collection.held}"
                    )
        # A hold for a collection that has since left the record clears like any other cause, so
        # every hold raised before starts as None and is overwritten by the ones still in force.
        with self._lock:
            causes: dict[str, str | None] = {
                k: None for k in self._raised if k.startswith("held:")
            }
            causes.update({f"held:{name}": reason for name, reason in held.items()})
            causes.update(
                {"maintenance": stale, "crash": crash, "memory": pressure, "unit": unreadable}
            )
            for key, reason in causes.items():
                self._track(key, reason)
                if reason is not None:
                    reasons.append(reason)
        return reasons

    def _update_reasons(self, update: Mapping[str, Any] | None) -> list[str]:
        """The `degraded` causes the last code update brings, as fixed plain sentences.

        A held, failed or rolled-back update, and a deferral that has gone on longer than
        `UPDATE_DEFERRED_DAYS`, are faults a person must act on (docs/DECISIONS.md D12). Each is
        logged once when it starts and once when it clears. The record's `detail` is never
        quoted, and a deferral with no known start (`deferred_since` absent or invalid) raises
        nothing: a streak of unknown length is not proof of a long one.

        Args:
            update: The update record (`update_record.read_update_record`), or None when there
                is none that can be trusted.
        """
        outcome = update["outcome"] if update is not None else None
        causes: dict[str, str | None] = {
            "update_held": None,
            "update_failed": None,
            "update_rolled_back": None,
            "update_deferred": None,
        }
        if outcome == "held":
            causes["update_held"] = (
                "the last code update is held: a format change needs a person's decision"
            )
        elif outcome == "failed":
            causes["update_failed"] = "the last code update failed"
        elif outcome == "rolled_back":
            causes["update_rolled_back"] = "the last code update was rolled back"
        elif outcome == "deferred" and update is not None:
            since = record_time(update.get("deferred_since"))
            if since is not None:
                waited = self._clock() - since
                if waited > timedelta(days=UPDATE_DEFERRED_DAYS):
                    causes["update_deferred"] = (
                        f"code updates have waited {waited.days} days for a running build or job"
                    )
        return self._track_all(causes)

    def _build_stalled_reasons(self, build: Mapping[str, Any]) -> list[str]:
        """The `degraded` cause of a build that has stopped stamping its state, as a sentence.

        Only a running build (`_BUILDING_PHASES`) can stall; one that failed or finished is
        reported by its own phase. A missing or unparseable `updated_at` raises nothing: this
        is a watchdog on a clock, and no clock is no evidence.

        Args:
            build: The build state as `_build` returns it.
        """
        stalled: str | None = None
        if build.get("phase") in _BUILDING_PHASES:
            updated = build.get("updated_at")
            stamped = _record_time(updated if isinstance(updated, str) else None)
            if stamped is not None:
                silent = self._clock() - stamped
                if silent > timedelta(hours=BUILD_STALLED_HOURS):
                    hours = int(silent.total_seconds() // 3600)
                    stalled = f"the build has made no progress for {hours} hours"
        return self._track_all({"build_stalled": stalled})

    def _semantic_behind_reasons(
        self, semantic: Mapping[str, Any] | None, applied: str | None, build: Mapping[str, Any]
    ) -> list[str]:
        """The `degraded` cause of a semantic index left behind the served snapshot, as a sentence.

        Only a complete semantic index can be behind, and only an older `applied_snapshot` than
        the one served counts; a box with no semantic index, or none that is complete, is never
        degraded by this rule. "Served since" is the build state's `updated_at` after the build's
        last write (phase `serving`), which is when the lexical alias moved to the snapshot. A
        build state in any other phase, or with no readable time, raises nothing: a watchdog on a
        clock needs a clock.

        Args:
            semantic: The `semantic` block of the report, or None.
            applied: The applied snapshot tag being served, or None when nothing is.
            build: The build state as `_build` returns it.
        """
        behind: str | None = None
        updated = build.get("updated_at")
        since = _record_time(updated if isinstance(updated, str) else None)
        if (
            semantic is not None
            and semantic["complete"]
            and applied is not None
            and since is not None
            and build.get("phase") == "serving"
        ):
            info = semantic_index_info(self._config.data_dir, semantic["collection"], quiet=True)
            waited = self._clock() - since
            if (
                info is not None
                and info.complete
                and info.applied_snapshot
                and info.applied_snapshot < applied
                and waited > timedelta(days=SEMANTIC_BEHIND_DAYS)
            ):
                behind = (
                    f"the semantic index is of snapshot {info.applied_snapshot}, behind the "
                    f"served {applied} for {waited.days} days; see wiki-mirror status and "
                    "docs/OPERATIONS.md (the monthly catch-up)"
                )
        return self._track_all({"semantic_behind": behind})

    def _count_drift_reasons(
        self,
        record: MaintenanceRecord | None,
        collection: str | None,
        semantic: Mapping[str, Any] | None,
        build: Mapping[str, Any],
    ) -> list[str]:
        """The `degraded` causes of a served collection that holds another number than its state.

        The maintenance job counts the keyword collection and the semantic one exactly now and
        then, and records each count beside the number the state promised at that moment
        (`maintenance_record.CountReport`); health compares and never counts, because an exact
        count costs seconds and health is polled. A count is read only when it is still about
        what the state promises now: a catch-up, a repair or a build that finished since moved
        the state's number, and the old count then says nothing (the job counts again within one
        run); and while a catch-up or a repair is pending the state promises nothing at all.
        While a build runs the whole check is silent, as the other record-derived causes are.
        Each cause is logged once when it starts and once when it clears. No record, or none that
        counted, is no cause.

        Args:
            record: The maintenance record, or None when there is none that can be trusted.
            collection: The keyword collection being served, or None.
            semantic: The `semantic` block of the report, or None.
            build: The build state as `_build` returns it.
        """
        found: dict[str, str] = {}
        if record is not None and build.get("phase") not in _BUILDING_PHASES:
            data_dir = self._config.data_dir
            promises: dict[str, tuple[str, int | None]] = {}
            if collection is not None:
                promises[collection] = ("keyword", recorded_passages(data_dir, collection))
            if semantic is not None:
                name = semantic["collection"]
                total = semantic_recorded_passages(data_dir, name, quiet=True)
                promises[name] = ("semantic", total)
            for count in record.counts:
                kind, promised = promises.get(count.collection, ("", None))
                if promised == count.expected and count.exact != count.expected:
                    found[f"count:{count.collection}"] = _drift_reason(kind, count)
        with self._lock:
            causes: dict[str, str | None] = {
                key: None for key in self._raised if key.startswith("count:")
            }
            causes.update(found)
            for key, reason in causes.items():
                self._track(key, reason)
        return list(found.values())

    def _repair_pending_reasons(self, semantic: Mapping[str, Any] | None) -> list[str]:
        """The `degraded` cause of a repair that was started and that nothing is carrying on.

        While a repair is pending the state promises no count (`semantic_recorded_passages`), so
        `_count_drift_reasons` is blind to the collection, and a repair that was refused or killed
        would leave health `ok` for good. A pending repair whose state has not been written for
        `REPAIR_STALLED_HOURS` is that: a running one writes it every window. A repair that is
        running, or that has just been started or refused, raises nothing, nor does a state file
        whose time is in the future of the clock (no clock is no evidence).

        Args:
            semantic: The `semantic` block of the report, or None.
        """
        stalled: str | None = None
        if semantic is not None:
            stamp = semantic_repair_stamp(self._config.data_dir, semantic["collection"], quiet=True)
            if stamp is not None:
                idle = self._clock() - datetime.fromtimestamp(stamp, UTC)
                if idle > timedelta(hours=REPAIR_STALLED_HOURS):
                    hours = int(idle.total_seconds() // 3600)
                    stalled = (
                        f"a repair of the semantic index was started and has written nothing for "
                        f"{hours} hours, and its point count is not checked until it finishes; "
                        "run wiki-mirror embed-now --repair (docs/OPERATIONS.md)"
                    )
        return self._track_all({"repair_pending": stalled})

    def _semantic_progress(self) -> dict[str, Any] | None:
        """How far a pending semantic run has got, from the record it publishes.

        Reporting only: it adds no `degraded` cause, since a stalled repair and a semantic index
        left behind have their own. A failed or killed run leaves its record behind, and so can a
        completed one, so a record counts only while the state of its collection says something
        is still pending (the run not complete, a catch-up or a repair outstanding); otherwise it
        would be shown for a month.

        Returns:
            The record with `percent`, `stalled` and a whole number of `eta_seconds` (None when
            unknown or stalled), or None when there is no usable record or nothing is pending.
        """
        data_dir = self._config.data_dir
        record = read_progress(data_dir)
        if record is None:
            return None
        info = semantic_index_info(data_dir, record.collection, quiet=True)
        if info is None or not (
            not info.complete
            or info.catchup_target
            or semantic_repair_stamp(data_dir, record.collection, quiet=True) is not None
        ):
            return None
        try:
            updated = datetime.fromtimestamp(record.updated_at, UTC)
        except (OverflowError, OSError, ValueError):
            # A finite number that is no date is a damaged advisory file, like any other.
            return None
        stalled = self._clock() - updated > timedelta(minutes=PROGRESS_STALLED_MINUTES)
        if record.total == 0:
            percent = 0.0
        elif record.done >= record.total:
            # Capped before dividing: a far larger `done` would overflow a float.
            percent = 100.0
        else:
            percent = round(100 * record.done / record.total, 1)
        eta = None if stalled or record.eta_seconds is None else round(record.eta_seconds)
        return {
            "collection": record.collection,
            "activity": record.activity,
            "done": record.done,
            "total": record.total,
            "unit": record.unit,
            "percent": percent,
            "updated_at": updated.strftime(_RECORD_TIME_FORMAT),
            "stalled": stalled,
            "eta_seconds": eta,
        }

    def _track_all(self, causes: Mapping[str, str | None]) -> list[str]:
        """Track each cause (`_track`) under the lock and return the reasons now in force."""
        with self._lock:
            for key, reason in causes.items():
                self._track(key, reason)
            return [reason for reason in causes.values() if reason is not None]

    def _track(self, key: str, reason: str | None) -> None:
        """Log cause `key` once when `reason` first appears and once when it clears.

        The caller holds `self._lock`.
        """
        if reason is not None and key not in self._raised:
            self._raised.add(key)
            logger.warning(
                "health: degraded: %s",
                reason,
                extra={"component": "api", "event": f"degraded_{key}"},
            )
        elif reason is None and key in self._raised:
            self._raised.discard(key)
            logger.info(
                "health: the %s cause of degraded has cleared",
                key,
                extra={"component": "api", "event": f"cleared_{key}"},
            )

    def _article_count(self, serving: Serving | None) -> int:
        """Articles in the open store, counted once per store."""
        if serving is None:
            return 0
        key = (serving.collection, serving.applied_snapshot)
        if key not in self._articles:
            self._articles[key] = serving.store.count()
        return self._articles[key]

    def _build(self) -> dict[str, Any]:
        """The build state as a plain mapping, or a stand-in if it cannot be read."""
        try:
            state = self._read_state(self._config.data_dir)
            return dict(state) if isinstance(state, Mapping) else asdict(state)
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("health: the build state is unreadable", exc_info=True)
            return {"phase": "unknown", "error": "the build state could not be read"}

    def _status(
        self,
        build: Mapping[str, Any],
        collection: str | None,
        serving: Serving | None,
        problem: str | None,
        counted: bool,
        stale: bool,
    ) -> tuple[str, list[str]]:
        """`ok`, `degraded`, `building` or `empty`, and why it is `degraded` (else empty).

        The reasons are fixed sentences: the serving holder's own summary, never an exception's
        text, which could carry a path or an address.
        """
        phase = build.get("phase")
        reasons: list[str] = []
        if problem is not None:
            reasons.append(f"serving has a problem: {problem}")
        if not counted:
            reasons.append("Qdrant could not be asked")
        if reasons:
            return "degraded", reasons
        if collection is None:
            return ("building" if phase in _BUILDING_PHASES else "empty"), []
        if serving is None or serving.collection != collection:
            # The holder recorded no problem yet is not serving what the alias names: the alias
            # moved a moment ago and the next look will catch up.
            return "degraded", ["the alias moved and serving has not caught up with it yet"]
        if phase == "failed":
            reasons.append("the last build failed")
        if stale:
            reasons.append(self._stale_reason)
        return ("degraded" if reasons else "ok"), reasons

    def _is_stale(self, snapshot: str | None) -> bool:
        """Whether the snapshot being served is older than `stale_after_days`.

        Logs a warning when it first becomes stale and an info line when it stops being so, not
        on every poll. A date that cannot be read counts as stale: a store whose own record is
        garbled is not one to call healthy.
        """
        with self._lock:
            return self._is_stale_locked(snapshot)

    def _is_stale_locked(self, snapshot: str | None) -> bool:
        """`_is_stale` with `self._lock` already held (it guards the logged-once flag)."""
        if snapshot is None:
            self._stale_logged = False
            return False
        age: int | None
        try:
            age = (self._clock().date() - date.fromisoformat(snapshot)).days
        except ValueError:
            age = None
        stale = age is None or age > self._stale_after
        self._stale_reason = (
            "the date of the snapshot served is unreadable"
            if age is None
            else f"the snapshot served is {age} days old, past the {self._stale_after}-day limit"
        )
        if stale and not self._stale_logged:
            logger.warning(
                "health: the snapshot served (%s) is %s days old, past the %d-day limit; "
                "check the monthly build (`wiki-mirror status`)",
                snapshot,
                "an unreadable number of" if age is None else age,
                self._stale_after,
                extra={"component": "api", "event": "stale"},
            )
        elif not stale and self._stale_logged:
            logger.info("health: the snapshot served is fresh again", extra={"component": "api"})
        self._stale_logged = stale
        return stale


def _drift_reason(kind: str, count: CountReport) -> str:
    """The sentence for a collection that holds `count.exact` points where its state says another.

    Numbers and a command only: no text read from a file. The semantic index has a repair; the
    keyword index is only ever built whole, so a damaged one is rebuilt (docs/OPERATIONS.md, "A
    point count that differs from its state").
    """
    held = f"holds {count.exact:,} points but its state says {count.expected:,}"
    if kind == "semantic":
        return (
            f"the semantic index {held}; run wiki-mirror embed-now --repair (docs/OPERATIONS.md)"
        )
    return f"the keyword index {held}; it was damaged since it was built (docs/OPERATIONS.md)"


def _record_time(text: str | None) -> datetime | None:
    """A maintenance-record time (`YYYY-MM-DDTHH:MM:SSZ`, UTC) as an aware datetime, or None."""
    if text is None:
        return None
    try:
        return datetime.strptime(text, _RECORD_TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


class _Guard:
    """Pure ASGI middleware: request id, authentication, and a JSON 500 for a crash.

    Gives every HTTP request an id, requires a key from `keys`, puts `request_id` and `client`
    on the request state, stamps `X-Request-ID` on whatever response goes out, and turns an
    exception that escaped a route into a logged JSON 500 so the caller never parses a
    traceback page.

    The key comes as `Authorization: Bearer`. On a reader path (`/reader` and below) it may come
    in the reader's cookie instead, which is not read on any other path and never signs in as the
    primary client (`reader.auth`). There too sign-in, sign-out and the static files are let
    through with no key, as client `-`, and a `GET` or `HEAD` of anything else without one is sent
    to sign in rather than refused. Any other method on a reader path whose `Origin` is not this
    service is refused (403) before a key is looked at: the browser would add the person's cookie
    to another page's post, and sign-in needs no cookie at all.

    Only two scope types get past it: `http`, authenticated as above, and `lifespan`, which the
    server needs to start and stop the app (it carries no client). Any other type - a websocket,
    or one a later ASGI revision adds - is refused: this service has no such routes, and a scope
    type the guard does not understand is one it cannot authenticate, so it must not be passed on
    "untouched" to whatever might one day be mounted behind it.
    """

    def __init__(self, app: ASGIApp, keys: ClientKeys) -> None:
        """Wrap `app`; `keys` decides who is let in."""
        self.app = app
        self._keys = keys

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI call (see the class docstring)."""
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await _refuse_scope(scope, receive, send)
            return
        headers = Headers(scope=scope)
        supplied = headers.get("x-request-id", "")
        request_id = supplied if _REQUEST_ID.fullmatch(supplied) else uuid.uuid4().hex
        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = request_id
        started = False

        async def stamped_send(message: Message) -> None:
            """Forward a message, adding the request id to the response head."""
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        path: str = scope["path"]
        # The cookie and the keyless paths are for the reader alone. They are judged on
        # `scope["path"]`, which is what the router matches only while no root path is set: with
        # one, a `/reader/...` path can route to `/v1/...`, so only the bearer header counts then.
        reader = not scope.get("root_path") and is_reader_path(path)
        if (
            reader
            and scope["method"] not in ("GET", "HEAD")
            and is_cross_site(headers.get("origin"), headers.get("host", ""))
        ):
            logger.warning(
                "cross-site request refused request=%s",
                request_id,
                extra={
                    "component": "api",
                    "event": "reader_cross_site_refused",
                    "request_id": request_id,
                },
            )
            await _error(403, "forbidden", "cross-site request")(scope, receive, stamped_send)
            return
        client = self._client_of(headers.get("authorization", ""))
        if client is None and reader:
            client = client_from_cookie(self._keys, headers.get("cookie", ""))
            if client is None and is_public_path(path):
                client = "-"  # sign-in, sign-out and static files: let in, as nobody
        if client is None:
            if reader and scope["method"] in ("GET", "HEAD"):
                # A person following a link. Neither path nor query is logged: they hold a title
                # or a question.
                logger.info(
                    "sign-in required request=%s",
                    request_id,
                    extra={
                        "component": "api",
                        "event": "reader_sign_in_required",
                        "request_id": request_id,
                    },
                )
                await sign_in_redirect(path, scope["query_string"])(scope, receive, stamped_send)
                return
            logger.warning(
                "unauthorized request=%s",
                request_id,
                extra={"component": "api", "event": "unauthorized", "request_id": request_id},
            )
            denied = _error(401, "unauthorized", "invalid service token")
            denied.headers["WWW-Authenticate"] = "Bearer"
            await denied(scope, receive, stamped_send)
            return
        state["client"] = client
        try:
            await self.app(scope, receive, stamped_send)
        except Exception:
            # The last line of defence: whatever escaped a route is logged with its request id
            # and answered as JSON, so the caller never parses a traceback page.
            logger.exception(
                "unhandled error request=%s client=%s",
                request_id,
                client,
                extra={
                    "component": "api",
                    "event": "error",
                    "request_id": request_id,
                    "client": client,
                },
            )
            if started:
                raise  # the head is already sent; the server drops the connection
            await _error(500, "internal", "unexpected error; see the service log")(
                scope, receive, stamped_send
            )

    def _client_of(self, authorization: str) -> str | None:
        """The client an `Authorization` header authenticates, or None."""
        scheme, _, token = authorization.partition(" ")
        # Checked even when the scheme is wrong, so the time taken does not depend on it.
        client = self._keys.authenticate(token.strip())
        return client if scheme.lower() == "bearer" else None


async def _refuse_scope(scope: Scope, receive: Receive, send: Send) -> None:
    """Refuse an ASGI scope that is neither `http` nor `lifespan`, and log that it happened.

    A websocket is closed with code 1008 (policy violation) - sent as `websocket.close` before
    accept, which servers answer as an HTTP 403 - and anything else is dropped without a reply,
    since no response is defined for a scope type this code does not know.
    """
    kind = str(scope["type"])
    logger.warning(
        "refused a %s connection",
        kind,
        extra={"component": "api", "event": "scope_refused", "scope_type": kind},
    )
    if kind == "websocket":
        await receive()  # the connect message; the close below answers it
        await send({"type": "websocket.close", "code": 1008})


def create_app(
    config: MirrorConfig,
    served: ServedSnapshot,
    health_source: HealthSource,
    *,
    keys: ClientKeys | None = None,
) -> FastAPI:
    """Build the FastAPI application: REST routes, the MCP door and the guard in front.

    Args:
        config: Service settings; `api_key` must be set.
        served: The snapshot being served. Routes borrow it per request (`lease()`); while it
            holds nothing, search and article answer 503 `not_ready` and health still answers.
        health_source: Produces the `/v1/wiki/health` body.
        keys: Who may call. Defaults to the primary key plus `config.clients_file`;
            tests inject one with their own clock.

    Returns:
        The application, ready for uvicorn. Its lifespan starts the MCP session manager, which
        can run once, so build one application per process.

    Raises:
        ValueError: `config.api_key` is not set (a service that answers without a key is not a
            service to start), or the clients file exists but is malformed
            (`keys.ClientKeyError`, a `ValueError`).
    """
    if config.api_key is None:
        msg = "the mirror's API needs WIKI_MIRROR_API_KEY"
        raise ValueError(msg)
    client_keys = keys or ClientKeys(config.clients_file, config.api_key.get_secret_value())
    door = build_mcp_door(config, served)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        """Run the MCP session manager for as long as the application runs."""
        async with door.running():
            yield

    app = FastAPI(
        title="Wikipedia Mirror Service",
        version="0.4.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(_Guard, keys=client_keys)
    app.include_router(build_auth_router(client_keys))
    # The reader tells the image fetcher what was viewed over a local Unix datagram socket, which
    # is not network egress (CLAUDE.md, constraint 6). The socket lasts as long as the
    # application; closing it with the application keeps one that is built and dropped (a test)
    # from leaking it.
    notifier = MediaNotifier(config.media_socket)
    weakref.finalize(app, notifier.close)
    # After the sign-in routes: the pages end with a catch-all for unknown reader addresses.
    app.include_router(
        build_pages_router(served, health_source, data_dir=config.data_dir, notifier=notifier)
    )
    # A route to the SDK's ASGI endpoint, not `mount`: a mount at `/mcp` redirects `/mcp` to
    # `/mcp/`, which an MCP client configured with the bare URL should never have to follow.
    app.router.routes.append(Route(MCP_PATH, endpoint=door.app, include_in_schema=False))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        """422 naming the failing fields and rules, never the values (a query can be personal)."""
        problems = [
            f"{'.'.join(str(part) for part in error['loc'][1:]) or error['loc'][0]}: {error['msg']}"
            for error in exc.errors()
        ]
        return _error(422, "invalid_request", "; ".join(problems))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Routing errors (unknown path, wrong method) in the service's error shape."""
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error(exc.status_code, code, "no such route" if exc.status_code == 404 else code)

    @app.post("/v1/wiki/search")
    def search_route(body: SearchBody, request: Request) -> Response:
        """Search in the requested mode: one result per article, best first, one shape."""
        request_id: str = request.state.request_id
        client: str = request.state.client
        try:
            with served.lease() as serving:
                if serving is None:
                    return _not_ready()
                reply = serving.search.search(
                    body.query, body.limit, body.mode, request_id=request_id
                )
        except SemanticUnavailableError as unavailable:
            # Never keyword results under another mode's name: the caller asked for the meaning of
            # the question and is told plainly that it cannot be had. The reason is one of
            # `serving`'s or `query_embed`'s fixed sentences; the query is not in the log.
            logger.warning(
                "semantic search unavailable request=%s client=%s mode=%s kind=%s reason=%s",
                request_id,
                client,
                body.mode,
                unavailable.kind,
                unavailable.reason,
                extra={
                    "component": "api",
                    "event": "semantic_unavailable",
                    "request_id": request_id,
                    "client": client,
                    "mode": body.mode,
                    "kind": unavailable.kind,
                },
            )
            return _error(503, "semantic_unavailable", unavailable.reason)
        except SearchBusyError as busy:
            logger.warning(
                "search refused as busy request=%s client=%s mode=%s",
                request_id,
                client,
                body.mode,
                extra={
                    "component": "api",
                    "event": "search_busy",
                    "request_id": request_id,
                    "client": client,
                    "mode": body.mode,
                },
            )
            return _error(503, "search_busy", busy.reason)
        except (UnexpectedResponse, ResponseHandlingException):
            logger.exception(
                "the index refused the query request=%s client=%s",
                request_id,
                client,
                extra={
                    "component": "api",
                    "event": "index_error",
                    "request_id": request_id,
                    "client": client,
                },
            )
            return _error(503, "index_unavailable", "the passage index could not answer")
        logger.info(
            "search request=%s client=%s mode=%s query_chars=%d results=%d",
            request_id,
            client,
            reply.mode,
            len(body.query),
            len(reply.results),
            extra={
                "component": "api",
                "event": "search",
                "request_id": request_id,
                "client": client,
                "mode": reply.mode,
                "query_chars": len(body.query),
                "results": len(reply.results),
            },
        )
        return JSONResponse(reply_as_dict(reply))

    @app.get("/v1/wiki/article")
    def article_route(
        request: Request,
        page_id: Annotated[int | None, Query(ge=0, le=MAX_PAGE_ID)] = None,
        title: Annotated[str | None, Query(min_length=1, max_length=300)] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Response:
        """One window of one article's text, by page id or by title."""
        request_id: str = request.state.request_id
        client: str = request.state.client
        if (page_id is None) == (title is None):
            return _error(422, "invalid_request", "give exactly one of page_id or title")
        with served.lease() as serving:
            if serving is None:
                return _not_ready()
            reply = serving.search.read(page_id=page_id, title=title, offset=offset)
        if reply is None:
            return _error(404, "not_found", "no article matches")
        logger.info(
            "article request=%s client=%s page_id=%d offset=%d",
            request_id,
            client,
            reply.page_id,
            reply.offset,
            extra={
                "component": "api",
                "event": "article",
                "request_id": request_id,
                "client": client,
                "page_id": reply.page_id,
            },
        )
        return JSONResponse(reply_as_dict(reply))

    @app.get("/v1/wiki/health")
    def health_route() -> Response:
        """Snapshot, counts and build state; `status` says whether to trust the service."""
        return JSONResponse(health_source())

    return app


def build_service(
    config: MirrorConfig,
    served: ServedSnapshot,
    client: QdrantClient,
    *,
    keys: ClientKeys | None = None,
    state_reader: Callable[[Any], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Assemble the application over a snapshot holder and a Qdrant client (what `serve` runs).

    Args:
        config: Service settings, with the API key set.
        served: The snapshot being served; the caller owns it and closes it.
        client: The Qdrant client.
        keys: Who may call; see `create_app`.
        state_reader: Reads the build state; defaults to `build.read_build_state`.
        clock: The current time (UTC) for the staleness check of `/v1/wiki/health`; defaults to
            the system clock. Tests inject theirs so a fixed snapshot date does not age out.

    Raises:
        ValueError: As `create_app`.
    """
    health = ServiceHealth(config, served, client, state_reader=state_reader, clock=clock)
    return create_app(config, served, health, keys=keys)


def _error(status_code: int, code: str, detail: str) -> JSONResponse:
    """A JSON error in the service's shape."""
    return JSONResponse({"error": code, "detail": detail}, status_code=status_code)


def _not_ready() -> JSONResponse:
    """The 503 for a service that has no snapshot to serve yet."""
    return _error(503, "not_ready", "no snapshot is being served yet")
