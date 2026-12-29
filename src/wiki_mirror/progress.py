"""How far a long semantic run has got: a small file the run publishes and health reads.

**What this is.** The record of one run's work in progress (done of total, and the time left),
in `<data_dir>/state/semantic_progress.json`, with its writer (`ProgressPublisher`) and its
reader (`read_progress`).

**How it fits.** The embedding run (`embed`) and the catch-up's apply and verify and the repair
(`catchup`) publish it as the build user whenever they log a progress line, and remove it once the
run is recorded complete. The API's health report reads it as the API user, which never writes it.

**Design pointer.** docs/DECISIONS.md D15 and docs/OPERATIONS.md "The semantic index".

**Non-obvious constraints.**

* **Advisory only.** The run's state file (`index_semantic_<born>.json`) is the one thing a resume
  trusts. Nothing decides anything about a run from this file.
* **Never raises into a run.** The runs are unattended and take hours or days; a full disk or a
  wrong permission here must not fail, slow or change one. The writer logs its first failure and
  then stays silent.
* **Not fsynced.** A power cut that loses or empties the file costs nothing, the next progress
  line writes it again, and a run must not pay two fsyncs a line for it.
* **Stale is possible and expected.** A run that fails or is killed leaves its last record, so a
  reader judges by `updated_at`.
* **The time left covers the current phase only.** During a catch-up's apply it leaves out the
  verify that follows, and at 100% it leaves out what a run does after its last page (the audit or
  the tail scan, the 60 s settling wait, the final count).
* **`done` can exceed `total`.** A repair also counts pages that have points but are not in the
  store, which `total` (the store's pages) does not include, so a reader clamps the percentage.
* **No text, ever.** Names, counts and times only: no article, query or key.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

__all__ = [
    "ACTIVITIES",
    "PROGRESS_FILE_NAME",
    "ProgressPublisher",
    "SemanticProgress",
    "progress_file",
    "read_progress",
]

logger = logging.getLogger(__name__)

#: The file's name under `<data_dir>/state/`.
PROGRESS_FILE_NAME: Final = "semantic_progress.json"
#: What a run can be doing.
ACTIVITIES: Final = ("embed", "catch-up-apply", "catch-up-verify", "repair")


@dataclass(frozen=True, slots=True)
class SemanticProgress:
    """One published record; the file is its JSON form, one key per field."""

    #: The Qdrant collection the run is writing.
    collection: str
    #: One of `ACTIVITIES`.
    activity: str
    #: Units done, counting those done before a resume.
    done: int
    #: Units in all.
    total: int
    #: `articles` (embed) or `pages` (catch-up, repair).
    unit: str
    #: Seconds left in the current phase only, at the run's own rate; None until a rate is known.
    #: A catch-up's apply does not count the verify after it, and no estimate counts what a run
    #: does after its last page (module docstring).
    eta_seconds: float | None
    #: Wall-clock seconds since the epoch when this was written.
    updated_at: float


def progress_file(data_dir: Path) -> Path:
    """Where the record lives: `<data_dir>/state/semantic_progress.json`."""
    return data_dir / "state" / PROGRESS_FILE_NAME


def read_progress(data_dir: Path) -> SemanticProgress | None:
    """The last published record, or None when there is none that can be trusted.

    Args:
        data_dir: The service's local data directory.

    Returns:
        The record, or None when the file is absent, unreadable or not JSON, or a field is missing
        or of the wrong type, the activity is unknown, a count is negative, or `updated_at` is not
        finite. A negative or non-finite `eta_seconds` reads as None within an otherwise good
        record. Never raises and logs nothing: health calls it on every poll.
    """
    try:
        raw = json.loads(progress_file(data_dir).read_text(encoding="utf-8"))
        return _parse(raw)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        # Absent is the normal state between runs, and a damaged advisory file is not worth
        # failing health for; both read as "no record". OverflowError is an integer too big for a
        # float, RecursionError a file nested past the decoder's depth.
        return None


def _parse(raw: Any) -> SemanticProgress:
    """Validate and build a record from decoded JSON.

    Raises:
        KeyError, TypeError, ValueError, OverflowError: A field is missing, of the wrong type or
            out of range.
    """
    collection, activity, unit = raw["collection"], raw["activity"], raw["unit"]
    if not isinstance(collection, str) or not isinstance(unit, str) or activity not in ACTIVITIES:
        raise ValueError("a name is of the wrong type or unknown")
    eta = raw["eta_seconds"]
    updated_at = _number(raw["updated_at"])
    if not math.isfinite(updated_at):
        raise ValueError("updated_at is not finite")
    return SemanticProgress(
        collection=collection,
        activity=activity,
        done=_count(raw["done"]),
        total=_count(raw["total"]),
        unit=unit,
        eta_seconds=None if eta is None else _usable_eta(_number(eta)),
        updated_at=updated_at,
    )


def _count(value: object) -> int:
    """A count: a whole number, not negative (a JSON `true` is not one)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("not a count")
    return value


def _number(value: object) -> float:
    """A JSON number as a float, which may be NaN or infinite (a JSON `true` is not one)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("not a number")
    return float(value)


def _usable_eta(seconds: float | None) -> float | None:
    """The seconds left if they can be shown (finite, not negative), else None."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


class ProgressPublisher:
    """Writes the progress record of one run; neither method ever raises."""

    def __init__(
        self,
        data_dir: Path,
        collection: str,
        activity: str,
        unit: str,
        *,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        """Describe the run; nothing is written yet.

        Args:
            data_dir: The service's local data directory.
            collection: The Qdrant collection the run is writing.
            activity: One of `ACTIVITIES`; a reader rejects any other.
            unit: What `done` and `total` count.
            wall_clock: Seconds since the epoch, for `updated_at`.
        """
        self._path = progress_file(data_dir)
        self._scratch = self._path.with_suffix(self._path.suffix + ".tmp")
        self._collection = collection
        self._activity = activity
        self._unit = unit
        self._wall_clock = wall_clock
        self._warned = False

    def publish(self, done: int, total: int, eta_seconds: float | None) -> None:
        """Replace the record atomically (temp file in the same directory, then rename).

        Args:
            done: Units done, counting those done before a resume.
            total: Units in all.
            eta_seconds: Seconds left, or None if unknown; a negative or non-finite value is
                stored as null.
        """
        try:
            record = SemanticProgress(
                collection=self._collection,
                activity=self._activity,
                done=done,
                total=total,
                unit=self._unit,
                eta_seconds=_usable_eta(eta_seconds),
                updated_at=self._wall_clock(),
            )
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # The mode follows the umask, as the run's state file's does, so the API can read it.
            self._scratch.write_text(json.dumps(asdict(record)), encoding="utf-8")
            self._scratch.replace(self._path)
        except Exception:
            # Safe to swallow: the file is advisory and the run's own state file is its truth.
            # Not BaseException, so that an interrupt or a cancellation still stops the run.
            self._warn_once("write")

    def clear(self) -> None:
        """Remove the record, if there is one: the run is complete.

        A temp file that a killed or failed write left behind goes too.
        """
        try:
            self._path.unlink(missing_ok=True)
            self._scratch.unlink(missing_ok=True)
        except Exception:
            # Safe to swallow, as in `publish`: a record left behind only ages.
            self._warn_once("remove")

    def _warn_once(self, what: str) -> None:
        """Log this publisher's first failure, with its traceback, and no later one.

        A disk that stays full would otherwise write a line at every progress interval for days.
        Called from an `except` block only.
        """
        if self._warned:
            return
        self._warned = True
        logger.warning(
            "progress %s: could not %s %s; the run goes on without it",
            self._collection,
            what,
            self._path,
            exc_info=True,
        )
