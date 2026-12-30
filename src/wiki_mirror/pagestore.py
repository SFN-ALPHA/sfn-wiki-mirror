"""The per-snapshot pages file: one SQLite file of cleaned article HTML for the web reader.

`pagebuild.run_pages` writes it with `PageStoreWriter`; the web reader reads one page at a time
with `read_page`, and `pages_info` says what a file holds. It sits beside the article store as
`articles/<snapshot>_<date>.pages` and shares nothing with it but the directory and the snapshot
description.

See docs/ROADMAP.md "Phase 2: real pages".

Layout (schema version 1, this file's own: `deploy/FORMAT` and the article store's schema do not
change):

* `meta` - key/value: `schema`, `snapshot` (JSON), `cleaner_version`, `pages` (the number of
  rows) and `complete`;
* `chunks` - the chunk ids already ingested, so an interrupted pass resumes;
* `pages` - one row per page id: the revision, the cleaned HTML (zstd) and the headings (JSON,
  `[[level, text, anchor], ...]`).

Non-obvious constraints:

* **Built under one name, served under another.** The file is written at `building_path(final)`
  and renamed onto `final` only when every chunk of its snapshot is in. So a file at the final
  name is whole and never changes again, which is what makes the `immutable=1` read safe, and
  lets a rebuild replace a file the API is reading (the open inode lives on). The writer refuses
  to open any other name.
* **A database is never left beside another one's journal or WAL.** SQLite would apply a `-wal`,
  or roll back a `-journal`, left by a deleted file to the new file of the same name and corrupt
  it, so both are removed with the file and again before a new one takes the name.
* **Highest revision wins**, as in the article store, so replaying a chunk after a crash, or
  ingesting chunks out of order, converges on the same rows.
* **No handle is kept.** `read_page` opens, reads and closes, so there is nothing to swap when
  the file is replaced or deleted.
* **The row count is kept in `meta`**, updated in the same transaction as the rows. The table
  has no secondary index, so `COUNT(*)` would walk every leaf of a file of about 51 GB, after
  every chunk of the build and on every look at what the file holds.
* **The HTML is sent to browsers as markup**, so a damaged row is refused, not served: each zstd
  frame carries a checksum, and the size it declares is checked before anything is allocated.
* **File modes are the unit's umask**, as for the article store.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import zstandard

from wiki_mirror.pagehtml import Section
from wiki_mirror.records import SnapshotMeta
from wiki_mirror.store import snapshot_from_json, snapshot_to_json

__all__ = [
    "PageRow",
    "PageStoreError",
    "PageStoreWriter",
    "PagesInfo",
    "StoredPage",
    "building_path",
    "compress_html",
    "discard_building",
    "pages_info",
    "pages_path",
    "read_page",
]

#: This file's own layout version, independent of the article store's.
_SCHEMA_VERSION: Final = "1"

#: zstd level for the HTML, as the article store's text (`store._ZSTD_LEVEL`).
_ZSTD_LEVEL: Final = 9

#: Largest page, uncompressed, that is written or read. Far above any rendered article (the eight
#: fixture records average 41 KB of HTML before cleaning); it exists so that a damaged blob that
#: declares a huge size cannot exhaust the API process's memory.
_MAX_PAGE_BYTES: Final = 64 * 1024 * 1024

_BUILDING_SUFFIX: Final = ".building"

#: What SQLite may leave beside a database file, and the file itself (first, so that a kill
#: part-way leaves only sidecars, which `create` removes).
_DATABASE_FILES: Final = ("", "-journal", "-wal", "-shm")

_SCHEMA: Final = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE pages (
    page_id INTEGER PRIMARY KEY,
    revision_id INTEGER NOT NULL,
    html BLOB NOT NULL,
    contents TEXT NOT NULL
);
"""

_UPSERT: Final = """
INSERT INTO pages (page_id, revision_id, html, contents) VALUES (?, ?, ?, ?)
ON CONFLICT(page_id) DO UPDATE SET
    revision_id = excluded.revision_id, html = excluded.html, contents = excluded.contents
WHERE excluded.revision_id > pages.revision_id
"""


class PageStoreError(RuntimeError):
    """The file is not a pages file this code can use."""


@dataclass(frozen=True, slots=True)
class PageRow:
    """One cleaned page as the stage writes it."""

    page_id: int
    revision_id: int
    #: `compress_html` of the cleaned HTML; the workers compress, the single writer only inserts.
    html: bytes
    #: The headings as JSON, `[[level, text, anchor], ...]`.
    contents: str


@dataclass(frozen=True, slots=True)
class StoredPage:
    """One page as the reader gets it."""

    page_id: int
    revision_id: int
    #: The cleaned HTML, safe to send as markup if `cleaner_version` is still served.
    html: str
    contents: tuple[Section, ...]
    #: The `pagehtml.CLEANER_VERSION` that wrote the file.
    cleaner_version: int


@dataclass(frozen=True, slots=True)
class PagesInfo:
    """What a finished pages file holds."""

    snapshot: SnapshotMeta
    cleaner_version: int
    pages: int


def pages_path(data_dir: Path, snapshot: SnapshotMeta) -> Path:
    """Where a snapshot's finished pages file lives: `<data_dir>/articles/<id>_<date>.pages`."""
    return data_dir / "articles" / f"{snapshot.identifier}_{snapshot.tag}.pages"


def building_path(path: Path) -> Path:
    """The name a pages file is written under until it is whole (module docstring)."""
    return path.with_name(path.name + _BUILDING_SUFFIX)


def compress_html(html: str) -> bytes:
    """Compress a cleaned page for `PageRow.html`, with a checksum in the frame.

    Args:
        html: The cleaned HTML.

    Raises:
        ValueError: The page is larger than `read_page` would accept (or is not encodable as
            UTF-8), so it is refused here rather than stored and unreadable.
    """
    raw = html.encode("utf-8")
    if len(raw) > _MAX_PAGE_BYTES:
        msg = f"a page of {len(raw)} bytes is larger than a pages file holds"
        raise ValueError(msg)
    return zstandard.ZstdCompressor(level=_ZSTD_LEVEL, write_checksum=True).compress(raw)


def discard_building(path: Path) -> None:
    """Delete an unfinished pages file, with its journal and WAL.

    Args:
        path: A `building_path`. Nothing there is ever served, so deleting it loses only the work.

    Raises:
        PageStoreError: `path` is not a building path.
    """
    _require_building_name(path)
    _delete_database(path)


class PageStoreWriter:
    """The single writer of one unfinished pages file.

    Build with `create`, or `open` to resume; then `add_many` and `mark_chunk_done` per chunk, and
    `finalize`. Do not construct directly.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        path: Path,
        snapshot: SnapshotMeta,
        cleaner_version: int,
    ) -> None:
        """Wrap an open, writable connection on `path` (use `create` or `open`)."""
        self._conn = conn
        self._path = path
        self._snapshot = snapshot
        self._cleaner_version = cleaner_version

    @classmethod
    def create(
        cls, path: Path, snapshot: SnapshotMeta, *, cleaner_version: int
    ) -> PageStoreWriter:
        """Create an empty pages file and open it for writing.

        It is made under a `.creating` name and renamed, so a file at `path` always has its
        schema and snapshot.

        Args:
            path: A `building_path`. Its directory is created.
            snapshot: The snapshot being built; `finalize` wants every one of its chunks.
            cleaner_version: `pagehtml.CLEANER_VERSION` of the code that will fill the file.

        Raises:
            FileExistsError: A file is already there. Resume with `open`.
            PageStoreError: `path` is not a building path.
        """
        _require_building_name(path)
        if path.exists():
            raise FileExistsError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        creating = path.with_name(path.name + ".creating")
        _delete_database(creating)
        conn = sqlite3.connect(creating)
        try:
            with conn:
                conn.executescript(_SCHEMA)
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema', ?), ('snapshot', ?),"
                    " ('cleaner_version', ?), ('pages', '0'), ('complete', '0')",
                    (_SCHEMA_VERSION, snapshot_to_json(snapshot), str(cleaner_version)),
                )
        finally:
            conn.close()
        # There is no file at `path`; this removes a journal or WAL a deleted one left there.
        _delete_database(path)
        creating.replace(path)
        return cls.open(path)

    @classmethod
    def open(cls, path: Path) -> PageStoreWriter:
        """Open an unfinished pages file to go on filling it.

        A file killed between `finalize`'s flag and its rename is still at the building name,
        flagged complete; it was never served, so it is taken back and the flag withdrawn.

        Args:
            path: A `building_path`.

        Raises:
            PageStoreError: `path` is not a building path, or what is there is no schema-1 pages
                file (missing, damaged, something else). Deleting it is safe.
            sqlite3.OperationalError: The file cannot be used just now (locked, an I/O error,
                permissions). It says nothing about the file's content: do not delete it.
        """
        _require_building_name(path)
        if not path.is_file():
            msg = f"no unfinished pages file at {path}"
            raise PageStoreError(msg)
        conn = sqlite3.connect(path)
        try:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
            ).fetchone()
            if found is None:
                raise ValueError("no meta table")  # translated below with the other damage
            snapshot, cleaner_version, _ = _header(conn)
            # Before the WAL switch, so that the withdrawal is in the file itself: an immutable
            # reader does not look in a WAL.
            with conn:
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '0')")
            conn.execute("PRAGMA journal_mode = WAL")
            # NORMAL, as the article store builds: a power cut may lose the last transaction, and
            # the chunk that held it was not yet marked done, so it is cleaned again.
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA cache_size = -65536")  # 64 MB, as the article store
        except sqlite3.OperationalError:
            conn.close()
            raise
        except (sqlite3.DatabaseError, KeyError, TypeError, ValueError) as exc:
            conn.close()
            msg = f"{path.name} is not an unfinished pages file ({type(exc).__name__})"
            raise PageStoreError(msg) from None
        return cls(conn, path, snapshot, cleaner_version)

    @property
    def snapshot(self) -> SnapshotMeta:
        """The snapshot the file is being built from."""
        return self._snapshot

    @property
    def cleaner_version(self) -> int:
        """The `pagehtml.CLEANER_VERSION` recorded when the file was created."""
        return self._cleaner_version

    def add_many(self, rows: Iterable[PageRow]) -> int:
        """Store pages in one transaction; for a repeated page the highest revision wins.

        Args:
            rows: Pages in any order. A page already stored with an equal or higher revision is
                left untouched. If reading `rows` raises, nothing of the batch is kept.

        Returns:
            How many rows were written (inserted or replaced by a newer revision).
        """
        written = added = 0
        with self._conn:
            for row in rows:
                new = (
                    self._conn.execute(
                        "SELECT 1 FROM pages WHERE page_id = ?", (row.page_id,)
                    ).fetchone()
                    is None
                )
                cursor = self._conn.execute(
                    _UPSERT, (row.page_id, row.revision_id, row.html, row.contents)
                )
                written += cursor.rowcount
                added += new
            self._conn.execute("UPDATE meta SET value = value + ? WHERE key = 'pages'", (added,))
        return written

    def mark_chunk_done(self, chunk_id: str) -> None:
        """Record that every page of a chunk has been added (commits immediately)."""
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO chunks (chunk_id) VALUES (?)", (chunk_id,))

    def chunks_done(self) -> frozenset[str]:
        """The chunk ids already ingested."""
        rows = self._conn.execute("SELECT chunk_id FROM chunks").fetchall()
        return frozenset(row[0] for row in rows)

    def count(self) -> int:
        """Number of pages stored (from `meta`; module docstring)."""
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'pages'").fetchone()
        return int(row[0])

    def finalize(self, final: Path) -> None:
        """Make the file whole and servable, rename it onto `final` and close the writer.

        The checkpoint folds the WAL into the file, leaving WAL mode removes `-wal` and `-shm`,
        and only then is `complete=1` recorded, so a kill at any step leaves a building file that
        `open` takes back. A file already at `final` is replaced in one step.

        Args:
            final: The serving name (`pages_path`).

        Raises:
            PageStoreError: A chunk of the snapshot is not marked done, or the file would not
                leave WAL mode (something else has it open). Nothing is renamed.
            sqlite3.OperationalError: The database is locked or cannot be written. Nothing is
                renamed.
        """
        missing = set(self._snapshot.chunk_ids) - self.chunks_done()
        if missing:
            msg = f"{len(missing)} chunks are not in the pages file; not finalizing it"
            raise PageStoreError(msg)
        # FULL from here on: the file and its flag have to be on the disk before the rename is.
        self._conn.execute("PRAGMA synchronous = FULL")
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mode = self._conn.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if mode != "delete":
            # Renaming now would leave the WAL, and whatever is only in it, at the old name.
            msg = f"{self._path.name} could not leave WAL mode; is something else reading it?"
            raise PageStoreError(msg)
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '1')")
        self._conn.close()
        self._path.replace(final)

    def close(self) -> None:
        """Close the database; harmless after `finalize`."""
        self._conn.close()


def read_page(path: Path, page_id: int) -> StoredPage | None:
    """One page of a finished pages file.

    Opens, reads and closes on every call (module docstring), so it is safe from any thread.

    Args:
        path: The serving name (`pages_path`).
        page_id: Wikipedia's page id.

    Returns:
        The page, or None when there is no file or it holds no such page.

    Raises:
        PageStoreError: The file is there but is not a complete schema-1 pages file, or the row
            cannot be decoded.
    """
    with _reading(path) as opened:
        if opened is None:
            return None
        conn, info = opened
        row = conn.execute(
            "SELECT revision_id, html, contents FROM pages WHERE page_id = ?", (page_id,)
        ).fetchone()
        if row is None:
            return None
        return StoredPage(
            page_id=page_id,
            revision_id=int(row[0]),
            html=_decompress(row[1]),
            contents=_sections(row[2]),
            cleaner_version=info.cleaner_version,
        )


def pages_info(path: Path) -> PagesInfo | None:
    """What a finished pages file holds, without reading any page.

    Args:
        path: The serving name (`pages_path`).

    Returns:
        The description, or None when there is no file.

    Raises:
        PageStoreError: The file is there but is not a complete schema-1 pages file.
    """
    with _reading(path) as opened:
        return None if opened is None else opened[1]


@contextlib.contextmanager
def _reading(path: Path) -> Iterator[tuple[sqlite3.Connection, PagesInfo] | None]:
    """Open a finished pages file for one read, or yield None when there is none.

    Every way the file can be unusable, found here or inside the block, comes out as
    `PageStoreError`. The message names the file and the error's class, never a value from it.
    """
    # immutable: no lock, no journal, no `-shm`, so it opens from a directory the API user cannot
    # write to; sound because a file at a serving name never changes.
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError:
        if not path.exists():
            yield None
            return
        msg = f"{path.name} cannot be opened"
        raise PageStoreError(msg) from None
    try:
        snapshot, cleaner_version, meta = _header(conn)
        if meta.get("complete") != "1":
            raise ValueError("unfinished")  # translated below with the other damage
        yield conn, PagesInfo(snapshot, cleaner_version, int(meta["pages"]))
    except (
        sqlite3.Error,
        zstandard.ZstdError,
        KeyError,
        TypeError,
        ValueError,
        RecursionError,  # JSON nested past Python's limit
    ) as exc:
        msg = f"{path.name} is not a usable pages file ({type(exc).__name__})"
        raise PageStoreError(msg) from None
    finally:
        conn.close()


def _header(conn: sqlite3.Connection) -> tuple[SnapshotMeta, int, dict[str, str]]:
    """The snapshot, the cleaner version and the whole meta table of a schema-1 file.

    Raises:
        sqlite3.Error: There is no readable meta table.
        KeyError: A value is missing.
        TypeError: A value has the wrong type.
        ValueError: Another schema version, or a value that does not parse.
    """
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    if meta.get("schema") != _SCHEMA_VERSION:
        msg = "another schema version"
        raise ValueError(msg)
    return snapshot_from_json(meta["snapshot"]), int(meta["cleaner_version"]), meta


def _decompress(blob: bytes) -> str:
    """The HTML in a stored blob, bounded.

    Raises:
        zstandard.ZstdError: The blob is not a zstd frame, or fails its checksum.
        ValueError: It declares more than `_MAX_PAGE_BYTES`, or is not UTF-8.
    """
    # The declared size is checked first: zstd allocates whatever a frame declares and ignores
    # `max_output_size`, which bounds only a frame that declares nothing.
    if zstandard.frame_content_size(blob) > _MAX_PAGE_BYTES:
        msg = "a page declares an impossible size"
        raise ValueError(msg)
    raw = zstandard.ZstdDecompressor().decompress(blob, max_output_size=_MAX_PAGE_BYTES)
    return raw.decode("utf-8")


def _sections(raw: str) -> tuple[Section, ...]:
    """The headings in a stored `contents` value.

    Raises:
        ValueError: It is not JSON of the shape `[[level, text, anchor], ...]`.
    """
    data = json.loads(raw)
    if not isinstance(data, list):
        msg = "contents is not a list"
        raise ValueError(msg)
    found = []
    for entry in data:
        match entry:
            case [int(level), str(text), str(anchor)]:
                found.append(Section(level, text, anchor))
            case _:
                msg = "contents holds something that is not a heading"
                raise ValueError(msg)
    return tuple(found)


def _require_building_name(path: Path) -> None:
    """Refuse to write or delete anything but a building file: a served file never changes."""
    if not path.name.endswith(_BUILDING_SUFFIX):
        msg = f"{path.name} is not the name of an unfinished pages file"
        raise PageStoreError(msg)


def _delete_database(path: Path) -> None:
    """Delete a database file and what SQLite keeps beside it; missing ones are fine."""
    for suffix in _DATABASE_FILES:
        path.with_name(path.name + suffix).unlink(missing_ok=True)
