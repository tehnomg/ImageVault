"""Library size metrics for the manager (plan v3.2.1, stage 1 / PR A).

Only the database metric exists in this stage: a synchronous stat of the
three SQLite files at the library root, an in-memory cache with
stale-preserving failure semantics, and per-library request generations
so a stale concurrent measurement can never overwrite a newer result.

Background walks (thumbnails, full size), the single task slot, the
library lock hooks in open_folder/unregister and the manager shutdown
wait arrive in stage 2 (PR B). The result format and the
``GET /libraries/size`` contract are already unified for all three
metrics, so later stages do not change the API shape.

Agreed decisions (owner, 19.12.2026):
- the manager never opens ``imagevault.db`` — file stats only;
- missing ``-wal``/``-shm`` count as zero, never as an error;
- a missing ``imagevault.db`` is a failed attempt with a diagnostic that
  says the database has not been created yet or the directory is
  inaccessible — never a zero size;
- access errors fail the attempt without zeroing; the previous successful
  result is kept and marked stale;
- ``computed_at`` is the time of the last SUCCESSFUL measurement, not of
  the last attempt;
- ``state`` priority: running > not_computed > ok > stale > error;
- DB-stat uses ``lstat`` and never follows symlinks/reparse points: the
  size of an external target never enters the metric; a link entry, or a
  directory named like a db file, counts as "not a database file"
  (excluded; for the main file it triggers the missing-db diagnostic);
- the root ``data_dir`` itself is checked with ``lstat`` + reparse check
  BEFORE descending: a symlinked or junctioned library root is refused
  (failed attempt with a diagnostic) so the walk never counts files
  outside the library through the root link;
- the lock check and the generation assignment in ``measure_db`` share
  one critical section under ``self._lock`` (the lock ``lock()``/
  ``unlock()`` use), so a measurement can never register for a library
  locked in between the two steps.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Exact SQLite file names at the library root. Comparison is by exact
# name (case-insensitive on Windows via the paths themselves): a file
# like "imagevault.db.backup" is NOT a database file and never lands in
# the db component.
_DB_FILE_NAMES = ("imagevault.db", "imagevault.db-wal", "imagevault.db-shm")
_MAIN_DB_NAME = "imagevault.db"

_METRICS = ("db", "thumbnails", "full")

_MAIN_DB_MISSING_ERROR = (
    "Основная база imagevault.db не найдена: библиотека ещё не открывалась "
    "(база создаётся при первом запуске worker) или каталог недоступен."
)


def _is_reparse_point(st: os.stat_result) -> bool:
    """Windows reparse-point detection (junctions and other reparse tags).

    Symlinks already report ``S_IFLNK``; the reparse attribute additionally
    covers junctions and other reparse points on Windows. On POSIX the
    attribute is absent, so this is simply ``False``.
    """
    attributes = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attributes & reparse_flag)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_entry() -> dict:
    return {"result": None, "computed_at": None, "stale": False, "last_attempt": None}


def _derive_state(result: dict | None, running: dict | None,
                  last_attempt: dict | None, stale: bool) -> str:
    """State priority agreed in plan v3.1/v3.2 (owner, 19.12.2026).

    1. ``running != null``            -> "running"
    2. no cache and no failed attempt -> "not_computed"
    3. cache, not stale               -> "ok"
    4. cache, stale                   -> "stale"
    5. otherwise                      -> "error"
    """
    if running is not None:
        return "running"
    if result is None and last_attempt is None:
        return "not_computed"
    if result is not None and not stale:
        return "ok"
    if result is not None and stale:
        return "stale"
    return "error"


class SizeLockedError(RuntimeError):
    """The library is locked by open_folder/unregister; no size work."""

    def __init__(self, library_id: str):
        self.library_id = library_id
        super().__init__(library_id)


def _stat_db_files(library_id: str, data_dir: Path):
    """Stat the three SQLite files; return ``(result_or_None, attempt)``.

    The root ``data_dir`` is checked first with ``lstat`` + reparse check:
    a symlinked or junctioned root is refused without descending (the
    walk must never count files outside the library through the root
    link). Sidecar files (``-wal``/``-shm``) may be absent — that is a
    zero contribution, not an error. The main database file may not exist
    yet (a registered library that was never opened) — that is a failed
    attempt with a diagnostic, never a silent zero. Any access error
    fails the attempt too. On success the result carries the exact total
    and a per-file size map (absent files are ``None``).
    """
    started = _utcnow()
    t0 = time.monotonic()
    # The root itself must be a REAL directory. Path.is_dir() follows
    # symlinks, so a symlinked or junctioned data_dir would let the walk
    # count files outside the library; refuse via lstat + reparse check
    # BEFORE descending into children.
    try:
        root_st = os.lstat(data_dir)
    except OSError as exc:
        return None, {
            "status": "failed",
            "finished_at": _utcnow(),
            "error": f"каталог библиотеки недоступен: {data_dir}: {exc}",
        }
    if stat.S_ISLNK(root_st.st_mode) or _is_reparse_point(root_st):
        return None, {
            "status": "failed",
            "finished_at": _utcnow(),
            "error": (
                f"каталог библиотеки является ссылкой или reparse point, "
                f"обход не выполняется: {data_dir}"
            ),
        }
    if not stat.S_ISDIR(root_st.st_mode):
        return None, {
            "status": "failed",
            "finished_at": _utcnow(),
            "error": f"каталог библиотеки недоступен: {data_dir}",
        }
    sizes: dict[str, int | None] = {}
    errors: list[str] = []
    main_absent = False
    for name in _DB_FILE_NAMES:
        path = data_dir / name
        try:
            # lstat: never follow symlinks/reparse points. The size of an
            # external target must never enter the metric; a link entry
            # counts as "not a database file" (excluded, None).
            st = os.lstat(path)
        except FileNotFoundError:
            sizes[name] = None
            if name == _MAIN_DB_NAME:
                main_absent = True
            continue
        except OSError as exc:
            sizes[name] = None
            errors.append(f"ошибка доступа к {name}: {exc}")
            continue
        if stat.S_ISLNK(st.st_mode) or _is_reparse_point(st):
            # Symlink or Windows reparse point: excluded without following.
            sizes[name] = None
            if name == _MAIN_DB_NAME:
                main_absent = True
            continue
        if not stat.S_ISREG(st.st_mode):
            # A directory (or other non-regular entry) named like a db
            # file is not a database file; never counted.
            sizes[name] = None
            if name == _MAIN_DB_NAME:
                main_absent = True
            continue
        sizes[name] = st.st_size
    if main_absent:
        errors.append(_MAIN_DB_MISSING_ERROR)
    if errors:
        return None, {
            "status": "failed",
            "finished_at": _utcnow(),
            "error": "; ".join(errors),
        }
    total = sum(value for value in sizes.values() if value is not None)
    count = sum(1 for value in sizes.values() if value is not None)
    finished = _utcnow()
    result = {
        "library_id": library_id,
        "metric": "db",
        "status": "complete",
        "started_at": started,
        "finished_at": finished,
        "duration_seconds": round(time.monotonic() - t0, 3),
        "bytes_total": total,
        "files_count": count,
        "files": sizes,
        # The components partition is filled by the full-size walk in
        # stage 2 (PR B); kept in the contract from the start.
        "components": None,
    }
    attempt = {"status": "complete", "finished_at": finished, "error": None}
    return result, attempt


class LibrarySizeService:
    """In-memory size-metric cache for the manager (stage 1 / PR A).

    Thread-safety contract (plan v3.2.1):
    - ``self._lock`` guards short critical sections only; no filesystem
      work happens under it (``GET /libraries/size`` is memory-only).
    - DB-stat requests are ordered per library by a monotonic request
      generation: before writing, a request verifies that its seq still
      equals the CURRENT generation for its library, so a stale request
      never changes the cache or the last attempt — even while a newer
      request is still in flight — and requests of DIFFERENT libraries
      never compete.
    - The library lock (``self._locked``) is populated in stage 2 (PR B)
      by open_folder/unregister; the measurement path honours it with a
      409 ``size_locked``, and the lock check plus generation assignment
      happen in ONE critical section under ``self._lock`` (the same lock
      ``lock()``/``unlock()`` use), so no measurement can register for a
      library locked between the two steps.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._locked: set[str] = set()
        # cache[library_id][metric] = entry(_new_entry())
        self._cache: dict[str, dict[str, dict]] = {}
        # Per-library DB-stat request generations (plan v3.2.1, point 1).
        self._db_seq: dict[str, int] = {}
        self._db_last_written: dict[str, int] = {}

    # ------------------------------------------------------------------ lock

    def lock(self, library_id: str) -> None:
        with self._lock:
            self._locked.add(library_id)

    def unlock(self, library_id: str) -> None:
        with self._lock:
            self._locked.discard(library_id)

    def is_locked(self, library_id: str) -> bool:
        with self._lock:
            return library_id in self._locked

    # -------------------------------------------------------------------- db

    def measure_db(self, library_id: str, data_dir: Path) -> dict:
        """Synchronous DB measurement; returns the ``db`` metric block.

        Raises :class:`SizeLockedError` while the library is locked by
        open_folder/unregister. The lock check and the generation
        assignment share ONE critical section under ``self._lock`` (the
        same lock ``lock()``/``unlock()`` use), so a measurement can
        never register for a library that was locked in between the two
        steps. The cache write is guarded by the per-library generation:
        before touching ``cached`` or ``last_attempt`` the request
        verifies that its ``seq`` still equals the CURRENT generation
        for this ``library_id`` — a stale request changes neither the
        cache nor the last attempt, regardless of completion order
        (the comparison stays within the concrete library).
        """
        with self._lock:
            if library_id in self._locked:
                raise SizeLockedError(library_id)
            seq = self._db_seq.get(library_id, 0) + 1
            self._db_seq[library_id] = seq
        result, attempt = _stat_db_files(library_id, Path(data_dir))
        with self._lock:
            if seq != self._db_seq.get(library_id, 0):
                # A newer request has been registered for this library;
                # this stale request must not change the cache or the
                # last attempt, even while the newer request is still
                # in flight.
                return self._block(self._cache.get(library_id, {}).get("db"))
            self._db_last_written[library_id] = seq
            entry = self._cache.setdefault(library_id, {}).setdefault("db", _new_entry())
            if result is not None:
                entry["result"] = result
                # computed_at is the time of the last SUCCESSFUL
                # measurement (plan v3.2.1, point 2).
                entry["computed_at"] = result["finished_at"]
                entry["stale"] = False
            else:
                # A failed attempt keeps the previous successful result
                # and marks it stale; it never zeros it.
                entry["stale"] = True
            entry["last_attempt"] = attempt
            return self._block(entry)

    # -------------------------------------------------------------- reading

    def snapshot(self, library_id: str) -> dict:
        """Memory-only snapshot for ``GET /libraries/size``.

        Touches no filesystem: safe for the regular UI poll. All three
        metrics share one block shape (``state``/``cached``/``running``/
        ``last_attempt``); in stage 1 only ``db`` can hold data.
        """
        with self._lock:
            lib = self._cache.get(library_id, {})
            return {metric: self._block(lib.get(metric)) for metric in _METRICS}

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _block(entry: dict | None) -> dict:
        if entry is None:
            return {
                "state": "not_computed",
                "cached": None,
                "running": None,
                "last_attempt": None,
            }
        cached = None
        if entry["result"] is not None:
            cached = dict(entry["result"])
            cached["stale"] = entry["stale"]
            cached["computed_at"] = entry["computed_at"]
        running = None  # background tasks arrive in stage 2 (PR B)
        state = _derive_state(entry["result"], running, entry["last_attempt"], entry["stale"])
        return {
            "state": state,
            "cached": cached,
            "running": running,
            "last_attempt": entry["last_attempt"],
        }