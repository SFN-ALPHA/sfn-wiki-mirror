"""The per-snapshot article store: one SQLite file, zstd-compressed text, title lookup.

`build.run_parse` fills it (one writer, a transaction per batch of articles); `index` and
`search` read it back through the `records.ArticleSource` protocol; the API serves article
windows out of it. One file per snapshot, `articles/<snapshot>_<date>.db` on local SSD, so a new
snapshot builds beside the old one and the old one keeps serving until the swap.

Layout (schema version 2):

* `meta` - key/value: the snapshot (`snapshot`, JSON), the schema version, and the
  `parser_version` of the `parse` module that produced the text (written once, when the build
  creates the store);
* `chunks` - the chunk ids already ingested, so an interrupted parse resumes (`chunks_done`);
* `articles` - one row per page id: title, folded title, revision, categories (JSON), the
  disambiguation flag, licence, abstract (plain text), the text (zstd) and its `text_hash`;
* `redirects` - alias titles, folded for lookup, pointing at a page id.

Non-obvious constraints:

* **`text_hash` is a column, so nobody has to decompress to compare texts.** Search compares a
  hit's payload hash with the stored article's, and the W3 monthly diff compares two months'
  rows, both without touching the zstd blobs. It is stored as given and handed back as stored;
  `add_many` refuses an article whose hash is not `records.text_hash` of its own text, because a
  wrong hash would silently drop good search hits and hide changed text from the diff.
* **`parser_version` is passed in by the build, not imported here.** The store is a container,
  not a parser, and the API process that opens it read-only should not import the HTML parser.
  `build.run_parse` passes `parse.PARSER_VERSION`. Schema 1 files (no hash column, no parser
  version) are refused like any other version; none exists on a live box, so there is no
  migration.

* **Highest revision wins.** Enterprise can list a page twice (an edit landed between chunks).
  `add_many` upserts with `WHERE excluded.revision_id > articles.revision_id`, so replaying a
  chunk after a crash, or ingesting chunks out of order, converges on the same rows. A page's
  redirects are replaced only when its row was written.
* **WAL while building, a plain immutable file when serving.** `create`/writable `open` use WAL
  with `synchronous=NORMAL` (a crash may lose the last transaction, never corrupt; the chunk was
  not marked done, so it is re-ingested). `finalize` checkpoints, switches the file back to a
  rollback journal and records `complete=1` in `meta`. A WAL database cannot be opened by a
  reader that cannot create `-wal`/`-shm` files, and the API user has read-only access to the
  directory (docs/DESIGN.md section 6); so a read-only `open` requires `complete=1`, refuses
  anything else, and opens with `immutable=1` (no locking at all; sound because a finished store
  never changes again).
* **A finished store is never reopened for writing by accident.** A writable `open` of a store
  flagged `complete=1` raises `StoreError` unless the caller passes `allow_complete=True`: the
  switch back to WAL it would make, and the flag it would withdraw, happen under the feet of an
  API that may be serving the file. The build never needs it (a finished store is done), so only
  tests and a deliberate repair use the escape hatch, and the first write through it withdraws
  the flag.
* **`create` is atomic.** The file is built under a temporary name and renamed when its schema
  and snapshot row are committed, so an existing store file always has both.
* **Compressors are not thread-shared.** One `ZstdCompressor` and one `ZstdDecompressor` per
  store instance, used under the instance lock. A read-only store may be shared by the API's
  worker threads; every read takes the lock for the few hundred microseconds it needs.
* **The signature scan reads a read-only store in parallel, and only a read-only one.**
  `iter_signatures` is latency-bound on the live box (one thread, one SQLite page read at a time),
  so it cuts the page-id space into fixed-size segments and reads them on several threads, each
  with its own `immutable=1` connection to the same file, yielding the segments strictly in
  page-id order with a bounded read-ahead. That is sound only because a read-only store never
  changes; a writable (WAL, single-writer) store reads the same segments inline on the shared
  connection under the lock, since a second connection to a store being written is outside what
  this module promises. The worker connections need the file at the path it was opened from, and
  they never touch the compressors above.
* **Titles resolve in three steps** (see `by_title`): exact, case-insensitive, redirect.

See docs/DESIGN.md sections 5 and 12.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import deque
from collections.abc import Generator, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import islice
from pathlib import Path
from typing import Any, Final, NamedTuple

import zstandard

from wiki_mirror.records import Article, SnapshotMeta, normalise_title, text_hash

__all__ = [
    "ArticleSignature",
    "ArticleStore",
    "StoreError",
    "snapshot_from_json",
    "snapshot_to_json",
    "store_path",
]

#: Bumped when the table layout changes; `open` refuses a file from another version rather than
#: guess (a store is rebuildable from the snapshot, so refusing is cheap). 2 added the
#: `articles.text_hash` column and the `parser_version` meta row (docs/DESIGN.md section 12.3).
_SCHEMA_VERSION: Final = "2"

#: zstd level for article text. About 3x on prose; level 9 compresses roughly a third faster
#: than 19 for a few percent less ratio, which matters when the writer is the build's bottleneck.
_ZSTD_LEVEL: Final = 9

#: Rows fetched per round trip when streaming the whole store.
_FETCH_BATCH: Final = 500

#: Page ids per segment of the signature scan (`ArticleStore.iter_signatures`): one query, read
#: whole by one worker. Page ids are sparse (the live box holds about 7.3 million articles per
#: store over about 82 million ids, so a segment averages about 4,400 rows), and where they are
#: dense a segment holds at most this many rows, which bounds what one worker buffers.
_SIGNATURE_SEGMENT_IDS: Final = 50_000

#: Threads reading signature segments at once on a read-only store. The one-thread scan on the
#: live box is latency-bound, not throughput-bound: 6,250 SQLite page reads a second of about
#: 13 KB (81 MB/s) at a queue depth near 1, which made the 7.3 million-article plan take about 28
#: minutes. Each article's zstd text sits inline in its row, so the five signature columns are
#: spread over the whole file and every leaf page costs a disk read. Measured there 2026-11-29 on
#: the October store (local NVMe storage), on fresh 2M-id slices spaced past the
#: read-ahead so no trial was served from cache: 1 worker 122-131 MB/s (~11k rows/s); 4 workers
#: 451-456 MB/s (36-40k rows/s); 8 workers 453-460 MB/s (32-34k rows/s); 12 and 16 workers
#: ~290 MB/s (18-19k rows/s), where the threads convoy on the GIL that sqlite3 retakes per row.
#: Four reaches the plateau with half the threads and memory of eight, and the catch-up runs two
#: scans at once (eight threads), which is still on it.
_SIGNATURE_SCAN_WORKERS: Final = 4

#: Segments in flight or buffered per worker. Two keeps every worker busy while the consumer
#: drains the head segment, and caps what a slow consumer can make the scan hold: the catch-up
#: runs two scans at once under a 2 GB unit memory limit.
_SIGNATURE_READAHEAD_PER_WORKER: Final = 2

#: Thread-name prefix of the scan's worker pool, so a test (or `py-spy`) can tell its threads.
_SCAN_THREAD_PREFIX: Final = "wiki-mirror-sigscan"

#: One signature segment, `[lo, hi)` by page id. `ORDER BY page_id` is the table's own rowid
#: order, so SQLite sorts nothing.
_SIGNATURE_SEGMENT_SQL: Final = (
    "SELECT page_id, title, revision_id, text_hash, is_disambiguation"
    " FROM articles WHERE page_id >= ? AND page_id < ? ORDER BY page_id"
)

_SCHEMA: Final = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE articles (
    page_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    title_fold TEXT NOT NULL,
    revision_id INTEGER NOT NULL,
    revision_time TEXT NOT NULL,
    categories TEXT NOT NULL,
    is_disambiguation INTEGER NOT NULL,
    license TEXT NOT NULL,
    abstract TEXT NOT NULL,
    text BLOB NOT NULL,
    chars INTEGER NOT NULL,
    text_hash INTEGER NOT NULL
);
CREATE INDEX articles_title ON articles (title);
CREATE INDEX articles_title_fold ON articles (title_fold);
CREATE TABLE redirects (
    alias_fold TEXT NOT NULL,
    page_id INTEGER NOT NULL,
    alias TEXT NOT NULL,
    PRIMARY KEY (alias_fold, page_id)
) WITHOUT ROWID;
CREATE INDEX redirects_page ON redirects (page_id);
"""

_UPSERT: Final = """
INSERT INTO articles (page_id, title, title_fold, revision_id, revision_time, categories,
                      is_disambiguation, license, abstract, text, chars, text_hash)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(page_id) DO UPDATE SET
    title = excluded.title, title_fold = excluded.title_fold,
    revision_id = excluded.revision_id, revision_time = excluded.revision_time,
    categories = excluded.categories, is_disambiguation = excluded.is_disambiguation,
    license = excluded.license, abstract = excluded.abstract, text = excluded.text,
    chars = excluded.chars, text_hash = excluded.text_hash
WHERE excluded.revision_id > articles.revision_id
"""

_ARTICLE_COLUMNS: Final = (
    "page_id, title, revision_id, revision_time, categories, is_disambiguation, license,"
    " abstract, text, text_hash"
)


class StoreError(RuntimeError):
    """The file is not an article store this code can use."""


class ArticleSignature(NamedTuple):
    """What identifies an article's stored text, without the text.

    `ArticleStore.iter_signatures` yields these for the semantic catch-up's diff against the
    index. Field types match `records.Article`; `text_hash` is the stored signed 64-bit integer.
    """

    page_id: int
    title: str
    revision_id: int
    text_hash: int
    is_disambiguation: bool


def store_path(data_dir: Path, snapshot: SnapshotMeta) -> Path:
    """Where a snapshot's article store lives: `<data_dir>/articles/<id>_<date>.db`."""
    return data_dir / "articles" / f"{snapshot.identifier}_{snapshot.tag}.db"


class ArticleStore:
    """One snapshot's articles. Implements `records.ArticleSource`.

    Build with `create` then `add_many` and `mark_chunk_done`; serve with
    `open(path, readonly=True)`. Do not construct directly.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        snapshot: SnapshotMeta,
        *,
        path: Path,
        parser_version: int,
        readonly: bool,
        complete: bool = False,
    ) -> None:
        """Wrap an open connection (use `create` or `open`).

        `path` is the file `conn` was opened on: the signature scan's worker threads open their
        own connections to it.
        """
        self._conn = conn
        self._path = path
        self._snapshot = snapshot
        self._parser_version = parser_version
        self._readonly = readonly
        self._complete = complete
        self._lock = threading.RLock()
        self._compressor = zstandard.ZstdCompressor(level=_ZSTD_LEVEL)
        self._decompressor = zstandard.ZstdDecompressor()

    # -- construction -----------------------------------------------------------------------

    @classmethod
    def create(cls, path: Path, snapshot: SnapshotMeta, *, parser_version: int) -> ArticleStore:
        """Create a new, empty store for a snapshot and open it for writing.

        Args:
            path: Where the file goes (`store_path`). Its directory is created.
            snapshot: The snapshot being built; kept in the file.
            parser_version: `parse.PARSER_VERSION` of the code that will fill the store; kept in
                the file so a later run can tell whether its text may be copied forward.

        Raises:
            FileExistsError: A store is already there. Resume with `open(readonly=False)`.
        """
        if path.exists():
            raise FileExistsError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        building = path.with_name(path.name + ".creating")
        building.unlink(missing_ok=True)
        conn = sqlite3.connect(building)
        try:
            with conn:
                conn.executescript(_SCHEMA)
                conn.execute(
                    "INSERT INTO meta (key, value)"
                    " VALUES ('schema', ?), ('snapshot', ?), ('parser_version', ?)",
                    (_SCHEMA_VERSION, snapshot_to_json(snapshot), str(parser_version)),
                )
        finally:
            conn.close()
        building.replace(path)
        return cls.open(path, readonly=False)

    @classmethod
    def open(
        cls, path: Path, *, readonly: bool = True, allow_complete: bool = False
    ) -> ArticleStore:
        """Open an existing store.

        Read-only access is for serving and indexing, and only a COMPLETE store (one `finalize`
        has been called on) may be opened that way: the API must never serve a half-built store.
        The connection uses `mode=ro&immutable=1`, so SQLite takes no locks and creates no
        `-wal`/`-shm`/journal files, and the file opens from a directory the caller cannot write
        to (the API user has read-only access to `articles/`). That is only safe because a
        finished store never changes again; a writer must not touch it while it is served.

        The connection is created with `check_same_thread=False` so FastAPI's threadpool can
        share one instance; every method takes the instance lock, which serialises use of the
        connection and of the (non-thread-safe) zstd decompressor. One shared connection rather
        than one per thread: reads take microseconds and the lock is never the bottleneck.

        Args:
            path: The store file.
            readonly: True (default) for the serving mode above. False is for the build's single
                writer (WAL, `synchronous=NORMAL`); it reopens an incomplete store to resume.
            allow_complete: Let a writable open take a store that is already complete. Off by
                default (module docstring); meaningless with `readonly=True`.

        Raises:
            StoreError: The file is missing, is not a store, is from another schema version
                (a schema-1 store included), records no parser version, (read-only) is not
                complete, or (writable) is complete and `allow_complete` is not set. The refusal
                happens before anything is written to the file.
        """
        if not path.is_file():
            msg = f"no article store at {path}"
            raise StoreError(msg)
        if readonly:
            conn = cls._connect_readonly(path, immutable=False)
        else:
            conn = sqlite3.connect(path, check_same_thread=False)
        try:
            version = _meta(conn, "schema")
            raw = _meta(conn, "snapshot")
            parser = _meta(conn, "parser_version")
            complete = _meta(conn, "complete") == "1"
        except sqlite3.DatabaseError:
            conn.close()
            msg = f"{path} is not an article store"
            raise StoreError(msg) from None
        if version != _SCHEMA_VERSION or raw is None:
            conn.close()
            msg = f"{path} is a store from another schema version ({version!r}); rebuild it"
            raise StoreError(msg)
        if parser is None or not parser.isdigit():
            # `create` writes the row in the same transaction as the schema, so a schema-2 file
            # without it was damaged or made by hand; nothing can be said about its text.
            conn.close()
            msg = f"{path} records no parser version; it is damaged, rebuild it"
            raise StoreError(msg)
        if readonly:
            conn.close()
            if not complete:
                msg = f"{path} is an incomplete store (the build has not finished); not serving it"
                raise StoreError(msg)
            conn = cls._connect_readonly(path, immutable=True)
        elif complete and not allow_complete:
            # Refused before the WAL switch below, which is the step that would change a file
            # the API may have open.
            conn.close()
            msg = f"{path} is a finished store, never reopened for writing (delete it to rebuild)"
            raise StoreError(msg)
        else:
            conn.execute("PRAGMA journal_mode = WAL")
            # NORMAL, not FULL: a power cut may lose the last transaction but cannot corrupt the
            # file, and the chunk that held it was not yet marked done, so it is re-ingested.
            conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = -65536")
        return cls(
            conn,
            snapshot_from_json(raw),
            path=path,
            parser_version=int(parser),
            readonly=readonly,
            complete=complete,
        )

    @staticmethod
    def _connect_readonly(path: Path, *, immutable: bool) -> sqlite3.Connection:
        """Open a read-only connection; `immutable` also promises the file never changes.

        The first, non-immutable probe reads the `complete` flag. A store still in WAL mode
        (incomplete) cannot be opened from an unwritable directory, which surfaces as a
        `StoreError` rather than a raw SQLite error.
        """
        flags = "mode=ro&immutable=1" if immutable else "mode=ro"
        uri = f"{path.resolve().as_uri()}?{flags}"
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        except sqlite3.OperationalError:
            msg = f"{path} cannot be opened read-only (is it an incomplete, WAL-mode store?)"
            raise StoreError(msg) from None
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        except sqlite3.OperationalError:
            conn.close()
            msg = f"{path} cannot be opened read-only (is it an incomplete, WAL-mode store?)"
            raise StoreError(msg) from None
        except sqlite3.DatabaseError:
            # Not OperationalError: the file is no SQLite database at all ("file is not a
            # database"). Closed here, or every probe of such a file would leak a handle.
            conn.close()
            msg = f"{path} is not an article store"
            raise StoreError(msg) from None
        return conn

    # -- writing ----------------------------------------------------------------------------

    def add_many(self, articles: Iterable[Article]) -> int:
        """Store articles in one transaction; for a repeated page the highest revision wins.

        Args:
            articles: Articles of any number of pages. A page already stored with an equal or
                higher revision is left untouched (and so are its redirects).

        Returns:
            How many articles were written (inserted or replaced by a newer revision).

        Raises:
            StoreError: The store was opened read-only, or an article's `text_hash` is not the
                hash of its own text (the whole batch is rolled back).
        """
        self._require_writable()
        written = 0
        with self._lock:
            try:
                self._clear_complete()
                for article in articles:
                    written += self._add(article)
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return written

    def _add(self, article: Article) -> int:
        """Upsert one article inside the open transaction; 1 if its row was written."""
        if article.text_hash != text_hash(article.text):
            # A bug upstream (parser, spool, a hand-built Article), not bad data: refuse loudly
            # rather than store a hash that would mislead search and the W3 diff.
            msg = f"article {article.page_id} carries a text hash that is not its text's"
            raise StoreError(msg)
        text = article.text.encode("utf-8")
        cursor = self._conn.execute(
            _UPSERT,
            (
                article.page_id,
                article.title,
                article.title.casefold(),
                article.revision_id,
                article.revision_time,
                json.dumps(article.categories, ensure_ascii=False),
                int(article.is_disambiguation),
                article.license,
                article.abstract,
                self._compressor.compress(text),
                len(article.text),
                article.text_hash,
            ),
        )
        if cursor.rowcount != 1:
            return 0
        self._conn.execute("DELETE FROM redirects WHERE page_id = ?", (article.page_id,))
        self._conn.executemany(
            "INSERT OR IGNORE INTO redirects (alias_fold, page_id, alias) VALUES (?, ?, ?)",
            [
                (normalise_title(alias).casefold(), article.page_id, alias)
                for alias in article.redirects
                if normalise_title(alias)
            ],
        )
        return 1

    def mark_chunk_done(self, chunk_id: str) -> None:
        """Record that every article of a chunk has been added (commits immediately)."""
        self._require_writable()
        with self._lock, self._conn:
            self._clear_complete()
            self._conn.execute("INSERT OR IGNORE INTO chunks (chunk_id) VALUES (?)", (chunk_id,))

    @property
    def is_complete(self) -> bool:
        """Whether `finalize` has run and nothing has been written since.

        Only a complete store can be opened read-only; callers (the API) check this instead of
        catching `StoreError` when they want to report "building" rather than fail.
        """
        return self._complete

    def _clear_complete(self) -> None:
        """Withdraw the complete flag before the first write to a finalized store."""
        if self._complete:
            self._conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '0')")
            self._complete = False

    def finalize(self) -> None:
        """Make the store servable: checkpoint the WAL, leave WAL mode and flag it complete.

        Called by the build once every chunk is in. The order matters: the checkpoint folds the
        WAL into the main file, `journal_mode = DELETE` removes the `-wal`/`-shm` files and
        makes the file self-contained, and only then is `complete=1` recorded (and checkpointed
        in turn by the journal switch's own commit), so a crash between steps leaves a store
        that still reads as incomplete. Safe to call more than once.
        """
        self._require_writable()
        with self._lock:
            self._conn.commit()
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("PRAGMA journal_mode = DELETE")
            self._conn.execute("PRAGMA optimize")
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '1')"
                )
            self._complete = True

    def _require_writable(self) -> None:
        """Refuse a write on a read-only store with a clear error."""
        if self._readonly:
            msg = "the article store was opened read-only"
            raise StoreError(msg)

    def close(self) -> None:
        """Close the database."""
        with self._lock:
            self._conn.close()

    # -- reading (records.ArticleSource) ----------------------------------------------------

    @property
    def snapshot(self) -> SnapshotMeta:
        """The snapshot these articles came from."""
        return self._snapshot

    @property
    def parser_version(self) -> int:
        """The `parse.PARSER_VERSION` of the code that built this store, as recorded at creation.

        Read-only: the build records it once, and a store whose text came from two parsers would
        make the number a lie.
        """
        return self._parser_version

    def chunks_done(self) -> frozenset[str]:
        """The chunk ids already ingested."""
        with self._lock:
            rows = self._conn.execute("SELECT chunk_id FROM chunks").fetchall()
        return frozenset(row[0] for row in rows)

    def revision_map(self) -> dict[int, int]:
        """Page id to revision id for every article (the W3 sync diffs on this).

        About 100 bytes per article in memory: 700 MB for the full English Wikipedia.
        """
        with self._lock:
            cursor = self._conn.execute("SELECT page_id, revision_id FROM articles")
            return dict(cursor.fetchall())

    def get(self, page_id: int) -> Article | None:
        """The article with this page id, or None."""
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_ARTICLE_COLUMNS} FROM articles WHERE page_id = ?",  # noqa: S608
                (page_id,),
            ).fetchone()
            return self._article(row) if row is not None else None

    def by_title(self, title: str) -> Article | None:
        """Resolve a title: exact display title, then case-insensitive, then a redirect.

        The title is normalised first (`records.normalise_title`: underscores to spaces, runs of
        whitespace collapsed, first letter upper-cased). Then:

        1. an article whose title is exactly that;
        2. an article whose title matches ignoring case. Two pages can differ only in case
           ("AIDS" and "Aids"); when the typed spelling matches neither exactly, the lowest page
           id wins, which is the older and almost always the primary page;
        3. an alias a redirect page points from, matched ignoring case, lowest page id first.
        """
        wanted = normalise_title(title)
        if not wanted:
            return None
        folded = wanted.casefold()
        queries = (
            ("WHERE title = ? ORDER BY page_id LIMIT 1", wanted),
            ("WHERE title_fold = ? ORDER BY page_id LIMIT 1", folded),
            (
                "WHERE page_id = (SELECT page_id FROM redirects WHERE alias_fold = ?"
                " ORDER BY page_id LIMIT 1)",
                folded,
            ),
        )
        with self._lock:
            for clause, value in queries:
                row = self._conn.execute(
                    # Columns and clauses are module constants; only `value` is data.
                    f"SELECT {_ARTICLE_COLUMNS} FROM articles {clause}",  # noqa: S608
                    (value,),
                ).fetchone()
                if row is not None:
                    return self._article(row)
        return None

    def random_title(self, pick: float) -> str | None:
        """The title of the article `pick` lands on, for the reader's "Random article" link.

        `pick` is mapped onto the range of page ids the store holds, and the first article at or
        after that id is chosen, wrapping to the first one. Each step is a lookup on the primary
        key, never a scan. An article after a gap in the ids is therefore chosen more often than
        its neighbours, which is acceptable for a "surprise me" link.

        Args:
            pick: A number in [0, 1); the caller brings the randomness.

        Returns:
            The title, or None when the store holds no article.
        """
        at_or_after = "SELECT title FROM articles WHERE page_id >= ? ORDER BY page_id LIMIT 1"
        with self._lock:
            # Two subqueries: SQLite reads a lone min() or max() off the end of the key, but
            # both in one select would scan the table.
            low, high = self._conn.execute(
                "SELECT (SELECT min(page_id) FROM articles), (SELECT max(page_id) FROM articles)"
            ).fetchone()
            if low is None:
                return None
            target = low + int(pick * (high - low + 1))
            row = (
                self._conn.execute(at_or_after, (target,)).fetchone()
                or self._conn.execute(at_or_after, (low,)).fetchone()
            )
        return str(row[0])

    def iter_articles(self, after: int | None = None) -> Iterator[Article]:
        """Every article in page-id order, fetched in bounded batches.

        Args:
            after: Resume point: only articles with a page id greater than this (the indexer
                passes the last page id it finished). None starts from the beginning.
        """
        last = -1 if after is None else after
        while True:
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT {_ARTICLE_COLUMNS} FROM articles WHERE page_id > ?"  # noqa: S608
                    " ORDER BY page_id LIMIT ?",
                    (last, _FETCH_BATCH),
                ).fetchall()
                batch = [self._article(row) for row in rows]
            if not batch:
                return
            yield from batch
            last = batch[-1].page_id

    def iter_signatures(
        self,
        after: int | None = None,
        *,
        workers: int | None = None,
        segment_ids: int | None = None,
    ) -> Generator[ArticleSignature, None, None]:
        """Every article's signature in ascending page-id order, without its text.

        The scan behind the semantic catch-up's diff (docs/ROADMAP.md). It reads five small
        columns and never touches the zstd blob or the redirect table, but each article's blob
        sits inline in its row, so on the live box the scan is bound by the latency of one page
        read at a time, not by throughput (`_SIGNATURE_SCAN_WORKERS`). So the page-id space, from
        `after + 1` (or the lowest id) up to the highest id present when the scan starts, is cut
        into contiguous segments of `segment_ids` ids. Each segment is read whole by one
        `page_id >= ? AND page_id < ?` query, and the segments are yielded strictly in order,
        so the output is the same whichever way they were read: every article once, ascending.

        **Read-only store (the catch-up's case): parallel.** `workers` threads each read segments
        on their own `mode=ro&immutable=1` connection to the same file, so many page reads are
        outstanding at once. That is sound only because a read-only store never changes.
        **Writable store (the build's single writer, in WAL): inline.** The same segments are
        read one at a time on the store's shared connection under its lock, with no thread and
        no extra connection, because a second connection to a store being written is outside
        what this module promises. `workers` is ignored there (as is `workers=1` anywhere),
        and rows a writer adds above the highest id the scan started with are not seen.

        Memory is bounded however slow the consumer is: at most `workers * 2` segments are
        submitted or buffered ahead of the one being yielded
        (`_SIGNATURE_READAHEAD_PER_WORKER`), so at most `(2 * workers + 1) * segment_ids` rows
        are held, a few hundred bytes each, and far fewer where page ids are sparse. Each
        worker's connection keeps SQLite's default small page cache, not the shared
        connection's 64 MB: a scan reads every page once, so a big cache would only cost memory.

        **Shutdown.** The threads and connections last as long as the iterator. When it is
        exhausted, closed early (`close()`, or a `break` that drops it) or raises, the segments
        not yet started are cancelled, those in flight finish (one segment's read each), the
        threads are joined and every worker connection is closed, all before control returns.
        An error in a worker (a failed read, a connection that cannot open) reaches the consumer
        as that exception, after every row of the segments before it, never swallowed and
        never as a hang.

        Args:
            after: Resume point: only articles with a page id strictly greater than this (a
                checkpointed caller passes the last page id it finished). None starts from the
                beginning.
            workers: Reader threads on a read-only store; None takes `_SIGNATURE_SCAN_WORKERS`.
                Exists so tests can force a worker count.
            segment_ids: Page ids per segment; None takes `_SIGNATURE_SEGMENT_IDS`. Exists so
                tests can force many small segments.

        Returns:
            A generator of one `ArticleSignature` per article, with the `text_hash` as stored.
            Close it (or exhaust it) to release the worker threads and connections promptly.

        Raises:
            ValueError: `workers` or `segment_ids` is below 1. Raised by this call, not by the
                first row.
            StoreError: (while iterating) a worker's connection cannot be opened, for instance
                because the file is gone from the path the store was opened from.
            sqlite3.Error: (while iterating) a segment's read failed.
        """
        worker_count = _SIGNATURE_SCAN_WORKERS if workers is None else workers
        segment_size = _SIGNATURE_SEGMENT_IDS if segment_ids is None else segment_ids
        if worker_count < 1:
            msg = f"workers must be a positive integer, not {worker_count}"
            raise ValueError(msg)
        if segment_size < 1:
            msg = f"segment_ids must be a positive integer, not {segment_size}"
            raise ValueError(msg)
        segments = self._signature_segments(after, segment_size)
        if self._readonly and worker_count > 1:
            return self._scan_signatures_parallel(segments, worker_count)
        return self._scan_signatures_inline(segments)

    def _signature_segments(
        self, after: int | None, segment_ids: int
    ) -> Iterator[tuple[int, int]]:
        """The half-open page-id ranges `[lo, hi)` a signature scan reads, in ascending order.

        The ranges tile the ids from `after + 1` (or the lowest id) up to the highest id present
        when the first one is asked for, so a gap longer than a segment costs a few empty ranges
        and an empty store or an `after` past the highest id costs none. The lock is held only
        for the two bound queries, never across a yield.
        """
        with self._lock:
            # Two statements on purpose: SQLite answers a lone MIN or MAX over the rowid with one
            # seek to an end of the b-tree, but both in one query scan the whole table, which is
            # the cost this scan exists to avoid.
            low = self._conn.execute("SELECT MIN(page_id) FROM articles").fetchone()[0]
            high = self._conn.execute("SELECT MAX(page_id) FROM articles").fetchone()[0]
        if low is None:
            return
        start = low if after is None else max(low, after + 1)
        stop = high + 1
        for lo in range(start, stop, segment_ids):
            # Clamped, so no bound ever exceeds the highest id by more than one.
            yield lo, min(lo + segment_ids, stop)

    def _scan_signatures_inline(
        self, segments: Iterator[tuple[int, int]]
    ) -> Generator[ArticleSignature, None, None]:
        """Read signature segments one at a time on the shared connection, under the lock.

        The writable store's path and the single-worker one: the same segments and the same
        query as the parallel scan, with no thread and no connection of its own to clean up. The
        lock is held for one segment's read, not across the yields.
        """
        for lo, hi in segments:
            with self._lock:
                rows = _read_signature_segment(self._conn, lo, hi)
            yield from rows

    def _scan_signatures_parallel(
        self, segments: Iterator[tuple[int, int]], workers: int
    ) -> Generator[ArticleSignature, None, None]:
        """Read signature segments on `workers` threads, yielded in order with bounded read-ahead.

        Only for a read-only (immutable) store: each thread opens its own connection to the
        file. The consumer submits segments until `workers * 2` are pending, then waits on the
        oldest one, so no more than that is ever read ahead. Nothing is created until the first
        row is asked for, and the `finally` releases everything on every way out.
        """
        local = threading.local()
        opened: list[sqlite3.Connection] = []
        opened_lock = threading.Lock()

        def read(lo: int, hi: int) -> list[ArticleSignature]:
            """Read one segment on this thread's own connection, opening it on first use."""
            conn: sqlite3.Connection | None = getattr(local, "conn", None)
            if conn is None:
                # Opened here, not by an executor initializer: a failing initializer breaks the
                # pool with `BrokenThreadPool`, hiding the real `StoreError` from the consumer.
                conn = self._connect_readonly(self._path, immutable=True)
                with opened_lock:
                    opened.append(conn)
                local.conn = conn
            return _read_signature_segment(conn, lo, hi)

        readahead = workers * _SIGNATURE_READAHEAD_PER_WORKER
        pending: deque[Future[list[ArticleSignature]]] = deque()
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=_SCAN_THREAD_PREFIX)
        try:
            while True:
                for lo, hi in islice(segments, readahead - len(pending)):
                    pending.append(pool.submit(read, lo, hi))
                if not pending:
                    return
                # The head's own exception, if it has one, is raised here, in order.
                yield from pending.popleft().result()
        finally:
            # Waits for the reads in flight before any connection is closed: closing one under a
            # running statement is what this ordering rules out. Every worker has exited by the
            # time `opened` is read, so the list is complete.
            try:
                pool.shutdown(wait=True, cancel_futures=True)
            finally:
                for conn in opened:
                    conn.close()

    def count(self) -> int:
        """Number of articles stored."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM articles").fetchone()
        return int(row[0])

    def _article(self, row: tuple[Any, ...]) -> Article:
        """Build an `Article` from an `_ARTICLE_COLUMNS` row (caller holds the lock)."""
        aliases = self._conn.execute(
            "SELECT alias FROM redirects WHERE page_id = ? ORDER BY alias", (row[0],)
        ).fetchall()
        return Article(
            page_id=row[0],
            title=row[1],
            revision_id=row[2],
            revision_time=row[3],
            text=self._decompressor.decompress(row[8]).decode("utf-8"),
            # As stored, not recomputed: the point of the column is that a read can tell which
            # text it holds without trusting, or paying for, a second hash of the blob.
            text_hash=row[9],
            abstract=row[7],
            categories=tuple(json.loads(row[4])),
            redirects=tuple(alias[0] for alias in aliases),
            is_disambiguation=bool(row[5]),
            license=row[6],
        )


def snapshot_to_json(snapshot: SnapshotMeta) -> str:
    """Serialise a snapshot description (the store's meta row and the download's snapshot.json)."""
    return json.dumps(
        {
            "identifier": snapshot.identifier,
            "date": snapshot.date,
            "record_count": snapshot.record_count,
            "chunk_ids": list(snapshot.chunk_ids),
        }
    )


def snapshot_from_json(raw: str) -> SnapshotMeta:
    """Inverse of `snapshot_to_json`.

    Raises:
        ValueError: The text is not JSON or lacks a field (KeyError and TypeError are folded in).
    """
    try:
        data = json.loads(raw)
        return SnapshotMeta(
            identifier=str(data["identifier"]),
            date=str(data["date"]),
            record_count=int(data["record_count"]),
            chunk_ids=tuple(str(chunk) for chunk in data["chunk_ids"]),
        )
    except (KeyError, TypeError) as exc:
        msg = "not a snapshot description"
        raise ValueError(msg) from exc


def _read_signature_segment(conn: sqlite3.Connection, lo: int, hi: int) -> list[ArticleSignature]:
    """Every signature with `lo <= page_id < hi`, in page-id order, read whole on `conn`.

    The one read both the inline and the parallel signature scans make. The rows are turned into
    `ArticleSignature` here, on the worker, so the consumer that merges two scans in the
    catch-up does the least work per row. sqlite3 releases the GIL while a statement steps,
    which is what lets several of these overlap their disk reads.

    Args:
        conn: A connection to the article store; the caller owns it and, if it is shared, its lock.
        lo: First page id of the segment (inclusive).
        hi: End of the segment (exclusive).
    """
    rows = conn.execute(_SIGNATURE_SEGMENT_SQL, (lo, hi)).fetchall()
    return [ArticleSignature(row[0], row[1], row[2], row[3], bool(row[4])) for row in rows]


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    """One value from the meta table, or None."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])
