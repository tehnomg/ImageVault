"""Library size metrics for the manager (plan v3.2.1, stage 1 / PR A
extended by stage 2 / PR B: source, service and full volume).

Stage 1 (PR A) provided the database metric: a synchronous stat of the
three SQLite files at the library root, an in-memory cache with
stale-preserving failure semantics, and per-library request generations
so a stale concurrent measurement can never overwrite a newer result.

Stage 2 (PR B, this file) adds the physical-volume computation:

- ``source`` — the logical size of the REGISTERED originals: the
  manager reads the catalog (images + videos joined with volumes)
  through a strictly read-only SQLite connection and stats each
  concrete file. The catalog supplies the list of paths; nothing on
  disk is scanned beyond those exact files. A missing file is counted
  in ``missing_count`` and never in the bytes; per-file access errors
  are collected and never abort the computation (``partial`` result).
- the service walk — every real file under the library ``data_dir``
  (database, WAL/SHM, thumbnails, backups, logs, anything else),
  ``lstat`` without following symlinks/reparse points, partitioned
  into components. No extension filter: new service file types are
  counted automatically.
- ``full`` — source + service with duplicate control: the same
  physical file (an original registered inside ``data_dir``) is
  counted ONCE and attributed to the source category; the service
  side reports it under ``duplicates``.
- ``thumbnails`` — the thumbnails component of the same walk.

The full computation runs in a background thread with ONE task slot
per library (a second request while running changes nothing), the
same per-library generation guard, stale-preserving failure semantics
and cancellation support as stage 1. ``GET /libraries/size`` remains
memory-only; nothing lengthy runs synchronously in an HTTP request
except the stage-1 db stat.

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
import sqlite3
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

_METRICS = ("db", "thumbnails", "source", "full")

# Service-walk component buckets. "database" covers the SQLite files
# and their lock at the data_dir root; the known service directories
# map by their top-level name; everything else (config.json, unknown
# directories, future service data) lands in "other" and is therefore
# never lost from the computation.
_COMPONENTS = ("database", "thumbnails", "backups", "logs", "other")

# Per-result cap on the collected error messages; errors_count always
# carries the true total so a partial result never hides its scale.
_ERRORS_CAP = 20

# Read-only catalog query: registered originals (images + videos) with
# their volume anchor. The manager never writes to imagevault.db; the
# connection is opened with mode=ro below.
_SOURCE_QUERY = (
    "SELECT v.anchor AS anchor, v.status AS volume_status, "
    "       i.relative_path AS relative_path "
    "FROM images i JOIN volumes v ON v.id = i.volume_id "
    "UNION ALL "
    "SELECT v.anchor AS anchor, v.status AS volume_status, "
    "       d.relative_path AS relative_path "
    "FROM videos d JOIN volumes v ON v.id = d.volume_id"
)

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
    return {"result": None, "computed_at": None, "stale": False,
            "last_attempt": None, "running": None}


def _derive_state(result: dict | None, running: dict | None,
                  last_attempt: dict | None, stale: bool) -> str:
    """State priority agreed in plan v3.1/v3.2 (owner, 19.12.2026),
    extended by stage 2 with ``partial``.

    1. ``running != null``            -> "running"
    2. no cache and no failed attempt -> "not_computed"
    3. cache, not stale, complete     -> "ok"
    4. cache, not stale, with errors  -> "partial" (fresh data, but
       individual files failed; never presented as fully accurate)
    5. cache, stale                   -> "stale"
    6. otherwise                      -> "error"
    """
    if running is not None:
        return "running"
    if result is None and last_attempt is None:
        return "not_computed"
    if result is not None and not stale:
        status = result.get("status") or "complete"
        return "ok" if status == "complete" else "partial"
    if result is not None and stale:
        return "stale"
    return "error"


def _norm_path_key(path) -> str:
    """Canonical identity of a physical file for duplicate control:
    absolute + case-normalised. Both the source list and the service
    walk are keyed with this, so one file in two categories is seen
    once."""
    return os.path.normcase(os.path.abspath(str(path)))


def _check_library_root(data_dir: Path) -> str | None:
    """Shared root check for the db stat and the full walk: ``lstat`` +
    reparse check BEFORE descending. Returns the error message, or None
    when the root is a real directory."""
    try:
        root_st = os.lstat(data_dir)
    except OSError as exc:
        return f"каталог библиотеки недоступен: {data_dir}: {exc}"
    if stat.S_ISLNK(root_st.st_mode) or _is_reparse_point(root_st):
        return (
            f"каталог библиотеки является ссылкой или reparse point, "
            f"обход не выполняется: {data_dir}"
        )
    if not stat.S_ISDIR(root_st.st_mode):
        return f"каталог библиотеки недоступен: {data_dir}"
    return None


class WalkCancelled(Exception):
    """The background computation was cancelled (library lock, shutdown)."""


def _original_path(anchor: str, relative_path: str) -> Path:
    """Absolute path of one registered original: volume anchor + the
    catalog relative path ("/"-separated in the database)."""
    parts = [p for p in str(relative_path).replace("\\", "/").split("/")
             if p not in ("", ".")]
    return Path(str(anchor), *parts)


def _catalog_source_rows(db_path: Path) -> list[dict]:
    """Read-only catalog access: the manager lists registered originals.

    The connection is strictly read-only (``mode=ro``) with a busy
    timeout: the manager never writes to ``imagevault.db``; a WAL
    database owned by a live worker stays readable concurrently.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(_SOURCE_QUERY).fetchall()]
    finally:
        conn.close()


def _measure_source(library_id: str, data_dir: Path):
    """Category A (исходные данные): the registered originals, stat by
    stat on the exact catalog paths — no directory scans.

    Returns ``(result_or_None, error_or_None, source_keys)`` where
    ``source_keys`` is the set of canonical paths of the files that
    exist (used by the service walk for duplicate control). A missing
    file counts in ``missing_count`` only; a per-file access error is
    collected (capped list + true ``errors_count``) and never aborts
    the computation.
    """
    db_path = data_dir / _MAIN_DB_NAME
    try:
        db_st = os.lstat(db_path)
    except FileNotFoundError:
        return None, _MAIN_DB_MISSING_ERROR, set()
    except OSError as exc:
        return None, f"ошибка доступа к {_MAIN_DB_NAME}: {exc}", set()
    if (stat.S_ISLNK(db_st.st_mode) or _is_reparse_point(db_st)
            or not stat.S_ISREG(db_st.st_mode)):
        # Same rule as the db metric: a link entry or a directory named
        # like the database is "not a database yet", never a zero size.
        return None, _MAIN_DB_MISSING_ERROR, set()
    try:
        rows = _catalog_source_rows(db_path)
    except (sqlite3.Error, OSError) as exc:
        return None, f"не удалось прочитать каталог {_MAIN_DB_NAME}: {exc}", set()
    bytes_total = 0
    files_count = 0
    missing_count = 0
    errors_count = 0
    errors: list[str] = []
    source_keys: set[str] = set()
    unavailable: set[str] = set()
    for row in rows:
        # An offline volume is reported even when its files merely read
        # as missing: the disk itself is unavailable, and the summary
        # must say so.
        if str(row.get("volume_status") or "") != "online":
            unavailable.add(str(row["anchor"]))
        target = _original_path(row["anchor"], row["relative_path"])
        try:
            # os.stat follows symlinks on purpose: an original reached
            # through a link must contribute its real file size. The
            # canonical key of the target deduplicates against the walk.
            st = os.stat(target)
        except FileNotFoundError:
            missing_count += 1
            continue
        except OSError as exc:
            errors_count += 1
            unavailable.add(str(row["anchor"]))
            if len(errors) < _ERRORS_CAP:
                errors.append(f"{row['relative_path']}: {exc}")
            continue
        size = st.st_size if st.st_size > 0 else 0
        bytes_total += size
        files_count += 1
        source_keys.add(_norm_path_key(target))
    result = {
        "library_id": library_id,
        "metric": "source",
        "status": "complete" if errors_count == 0 else "partial",
        "bytes_total": bytes_total,
        "files_count": files_count,
        "missing_count": missing_count,
        "errors_count": errors_count,
        "errors": errors,
        "unavailable_volumes": sorted(unavailable),
    }
    return result, None, source_keys


def _component_of(entry_path: str, data_dir_str: str) -> str:
    """Component bucket of one walked file by its location under the
    library root."""
    rel = os.path.relpath(entry_path, data_dir_str)
    parts = rel.split(os.sep)
    if len(parts) == 1:
        name = parts[0]
        if any(name == db or name.startswith(db + ".") for db in _DB_FILE_NAMES):
            return "database"
        return "other"
    top = parts[0].casefold()
    if top == "thumbnails":
        return "thumbnails"
    if top == "backups":
        return "backups"
    if top == "logs":
        return "logs"
    return "other"


def _walk_data_dir(data_dir: Path, source_keys: set[str],
                   cancel_event: threading.Event | None = None) -> dict:
    """Category B (служебные данные): every real file under the library
    ``data_dir``, ``lstat`` only — symlinks/reparse points are excluded
    without following, so files outside the library never enter the
    metric. Duplicate control: a file whose canonical path is in
    ``source_keys`` (an original registered inside ``data_dir``) is
    counted once — in the source category — and reported under
    ``duplicates`` here."""
    components = {name: 0 for name in _COMPONENTS}
    component_files = {name: 0 for name in _COMPONENTS}
    bytes_total = 0
    files_count = 0
    errors_count = 0
    errors: list[str] = []
    duplicate_files = 0
    duplicate_bytes = 0
    data_dir_str = str(data_dir)
    stack = [data_dir]
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            raise WalkCancelled()
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError as exc:
            errors_count += 1
            if len(errors) < _ERRORS_CAP:
                errors.append(f"{current}: {exc}")
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors_count += 1
                if len(errors) < _ERRORS_CAP:
                    errors.append(f"{entry.path}: {exc}")
                continue
            mode = st.st_mode
            if stat.S_ISLNK(mode) or _is_reparse_point(st):
                continue  # link entry: excluded, never followed
            if stat.S_ISDIR(mode):
                stack.append(Path(entry.path))
                continue
            if not stat.S_ISREG(mode):
                continue
            if _norm_path_key(entry.path) in source_keys:
                duplicate_files += 1
                duplicate_bytes += st.st_size if st.st_size > 0 else 0
                continue
            size = st.st_size if st.st_size > 0 else 0
            bytes_total += size
            files_count += 1
            component = _component_of(entry.path, data_dir_str)
            components[component] += size
            component_files[component] += 1
    return {
        "bytes_total": bytes_total,
        "files_count": files_count,
        "components": components,
        "component_files": component_files,
        "errors_count": errors_count,
        "errors": errors,
        "duplicate_files": duplicate_files,
        "duplicate_bytes": duplicate_bytes,
    }


def _measure_full(library_id: str, data_dir: Path,
                  cancel_event: threading.Event | None = None):
    """Source + service + full computation (категории A, B и В).

    Returns ``(full, source, thumbnails, error, cancelled)``. Exactly
    one of the error/cancelled paths is set; on success all three
    result blocks are returned. The full total is
    ``source.bytes_total + service.bytes_total`` where the service side
    already excludes files counted in the source category, so no
    physical file contributes twice.
    """
    started = _utcnow()
    t0 = time.monotonic()
    root_error = _check_library_root(data_dir)
    if root_error is not None:
        return None, None, None, root_error, False
    source, source_error, source_keys = _measure_source(library_id, data_dir)
    if source_error is not None:
        return None, None, None, source_error, False
    try:
        walk = _walk_data_dir(data_dir, source_keys, cancel_event)
    except WalkCancelled:
        return None, None, None, None, True
    finished = _utcnow()
    duration = round(time.monotonic() - t0, 3)
    errors_count = source["errors_count"] + walk["errors_count"]
    errors = source["errors"] + walk["errors"]
    status = "complete" if errors_count == 0 else "partial"
    source_block = dict(source)
    source_block["started_at"] = started
    source_block["finished_at"] = finished
    source_block["duration_seconds"] = duration
    thumbnails_block = {
        "library_id": library_id,
        "metric": "thumbnails",
        "status": "complete",
        "started_at": started,
        "finished_at": finished,
        "duration_seconds": duration,
        "bytes_total": walk["components"]["thumbnails"],
        "files_count": walk["component_files"]["thumbnails"],
    }
    full = {
        "library_id": library_id,
        "metric": "full",
        "status": status,
        "started_at": started,
        "finished_at": finished,
        "duration_seconds": duration,
        # Полный объём = исходные + служебные; служебная часть уже
        # исключает файлы, учтённые в исходных (см. duplicates).
        "bytes_total": source["bytes_total"] + walk["bytes_total"],
        "source_bytes": source["bytes_total"],
        "service_bytes": walk["bytes_total"],
        "files_count": source["files_count"] + walk["files_count"],
        "missing_files": source["missing_count"],
        "duplicates": {
            "files_count": walk["duplicate_files"],
            "bytes": walk["duplicate_bytes"],
        },
        "components": walk["components"],
        "component_files": walk["component_files"],
        "errors_count": errors_count,
        "errors": errors,
        "unavailable_volumes": source["unavailable_volumes"],
    }
    return full, source_block, thumbnails_block, None, False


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
    # BEFORE descending into children (shared with the full walk).
    root_error = _check_library_root(data_dir)
    if root_error is not None:
        return None, {
            "status": "failed",
            "finished_at": _utcnow(),
            "error": root_error,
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
        # Stage 2 (PR B): background source/full computation state.
        # One task slot per library; generations guard cache writes the
        # same way as the db metric.
        self._full_seq: dict[str, int] = {}
        self._running: dict[str, dict] = {}
        self._cancel: dict[str, threading.Event] = {}

    # ------------------------------------------------------------------ lock

    def lock(self, library_id: str) -> None:
        with self._lock:
            self._locked.add(library_id)
            # A running background walk is cancelled together with the
            # lock: open_folder/unregister mean the library contents are
            # about to change under the computation.
            event = self._cancel.get(library_id)
            if event is not None:
                event.set()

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

    # -------------------------------------------------- source/full (PR B)

    def start_recompute(self, library_id: str, data_dir: Path) -> dict:
        """Start (or report) the background source+full recomputation.

        ONE task slot per library: while a recomputation is running a
        second call changes nothing and returns the current block with
        ``state: "running"``. The computation never runs synchronously
        in the caller's request path beyond registering the generation.
        Raises :class:`SizeLockedError` while the library is locked by
        open_folder/unregister (lock check and generation assignment
        share one critical section, as in ``measure_db``).
        """
        with self._lock:
            if library_id in self._locked:
                raise SizeLockedError(library_id)
            entry = self._cache.get(library_id, {}).get("full")
            if library_id in self._running:
                return self._block(entry, running=self._running[library_id])
            seq = self._full_seq.get(library_id, 0) + 1
            self._full_seq[library_id] = seq
            running = {"started_at": _utcnow(), "seq": seq}
            self._running[library_id] = running
            cancel_event = threading.Event()
            self._cancel[library_id] = cancel_event
        thread = threading.Thread(
            target=self._run_recompute,
            args=(library_id, Path(data_dir), seq, cancel_event),
            name=f"iv-size-{library_id[:8]}",
            daemon=True,
        )
        thread.start()
        return self._block(entry, running=running)

    def cancel_recompute(self, library_id: str) -> bool:
        """Request cancellation of a running background computation.

        The previous successful results stay valid (not zeroed, not
        marked stale); the cancelled attempt is recorded in
        ``last_attempt`` only. Returns whether a computation was running.
        """
        with self._lock:
            event = self._cancel.get(library_id)
            if event is None:
                return False
            event.set()
            return True

    def measure_full(self, library_id: str, data_dir: Path) -> dict:
        """Synchronous source+full measurement (tests and explicit use).

        The same lock/generation semantics as ``measure_db``; the
        result is written to the ``source``, ``thumbnails`` and ``full``
        caches together so the three never disagree.
        """
        with self._lock:
            if library_id in self._locked:
                raise SizeLockedError(library_id)
            seq = self._full_seq.get(library_id, 0) + 1
            self._full_seq[library_id] = seq
            running = {"started_at": _utcnow(), "seq": seq}
            self._running[library_id] = running
            cancel_event = threading.Event()
            self._cancel[library_id] = cancel_event
        try:
            full, source, thumbnails, error, cancelled = _measure_full(
                library_id, data_dir, cancel_event
            )
        except Exception as exc:  # unexpected: a failed attempt, never a crash
            full = source = thumbnails = None
            error = f"неожиданная ошибка расчёта объёма: {exc}"
            cancelled = False
        with self._lock:
            self._running.pop(library_id, None)
            self._cancel.pop(library_id, None)
            if seq != self._full_seq.get(library_id, 0):
                return self._block(self._cache.get(library_id, {}).get("full"))
            return self._write_full_results(library_id, full, source,
                                            thumbnails, error, cancelled)

    def _run_recompute(self, library_id: str, data_dir: Path, seq: int,
                       cancel_event: threading.Event) -> None:
        try:
            full, source, thumbnails, error, cancelled = _measure_full(
                library_id, data_dir, cancel_event
            )
        except Exception as exc:  # unexpected: a failed attempt, never a crash
            full = source = thumbnails = None
            error = f"неожиданная ошибка расчёта объёма: {exc}"
            cancelled = False
        with self._lock:
            self._running.pop(library_id, None)
            self._cancel.pop(library_id, None)
            if seq != self._full_seq.get(library_id, 0):
                return  # a newer generation replaced this one
            self._write_full_results(library_id, full, source, thumbnails,
                                     error, cancelled)

    def _write_full_results(self, library_id: str, full, source,
                            thumbnails, error, cancelled) -> dict:
        """Write (or fail) the three linked cache entries. Caller holds
        ``self._lock`` and has already verified the generation."""
        lib = self._cache.setdefault(library_id, {})
        if cancelled:
            attempt = {"status": "cancelled", "finished_at": _utcnow(),
                       "error": None}
            for metric in ("source", "thumbnails", "full"):
                entry = lib.setdefault(metric, _new_entry())
                entry["last_attempt"] = dict(attempt)
            # The previous successful results stay valid: cancellation
            # does not zero them and does not mark them stale.
            return self._block(lib.get("full"))
        if full is not None:
            attempt = {"status": full["status"],
                       "finished_at": full["finished_at"], "error": None}
            for metric, result in (("source", source),
                                   ("thumbnails", thumbnails),
                                   ("full", full)):
                entry = lib.setdefault(metric, _new_entry())
                entry["result"] = result
                entry["computed_at"] = result["finished_at"]
                entry["stale"] = False
                entry["last_attempt"] = dict(attempt)
        else:
            attempt = {"status": "failed", "finished_at": _utcnow(),
                       "error": error}
            for metric in ("source", "thumbnails", "full"):
                entry = lib.setdefault(metric, _new_entry())
                # A failed attempt keeps the previous successful results
                # and marks them stale; it never zeros them.
                entry["stale"] = True
                entry["last_attempt"] = dict(attempt)
        return self._block(lib.get("full"))

    # -------------------------------------------------------------- reading

    def snapshot(self, library_id: str) -> dict:
        """Memory-only snapshot for ``GET /libraries/size``.

        Touches no filesystem: safe for the regular UI poll. All metrics
        share one block shape (``state``/``cached``/``running``/
        ``last_attempt``); the ``db`` metric can also be computed
        synchronously (stage 1), the ``source``/``thumbnails``/``full``
        metrics arrive through the background computation (stage 2).
        The background ``running`` state applies to the three metrics
        it recomputes; ``db`` keeps its own state.
        """
        with self._lock:
            lib = self._cache.get(library_id, {})
            running = self._running.get(library_id)
            out: dict[str, dict] = {}
            for metric in _METRICS:
                if metric == "db":
                    out[metric] = self._block(lib.get(metric))
                else:
                    out[metric] = self._block(lib.get(metric),
                                              running=running)
            return out

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _block(entry: dict | None, running: dict | None = None) -> dict:
        if entry is None:
            return {
                "state": "not_computed" if running is None else "running",
                "cached": None,
                "running": running,
                "last_attempt": None,
            }
        cached = None
        if entry["result"] is not None:
            cached = dict(entry["result"])
            cached["stale"] = entry["stale"]
            cached["computed_at"] = entry["computed_at"]
        if running is None:
            running = entry["running"]
        state = _derive_state(entry["result"], running, entry["last_attempt"],
                              entry["stale"])
        return {
            "state": state,
            "cached": cached,
            "running": running,
            "last_attempt": entry["last_attempt"],
        }