"""Content-addressed raw metadata storage (audit v2 D4; spec §3.2, §13.3).

Raw bytes are hashed with SHA-256 over the EXACT original bytes (never over
re-serialized JSON). Raws of at most ``limits.INLINE_THRESHOLD_BYTES`` are
returned for inline BLOB storage in the sources tables; larger raws are
written as files under ``<data_dir>/metadata_blobs/<sha[:2]>/<sha>.bin`` and
registered in ``metadata_blobs``.

There is no mutable ``ref_count``: the source of truth for liveness is the
set of real references in ``image_metadata_sources.blob_sha256`` /
``video_metadata_sources.blob_sha256`` (FK ``ON DELETE RESTRICT``). Garbage
collection is two-phase and crash safe: mark ``deleting`` in a transaction,
unlink the file in a second IMMEDIATE transaction (serialized against writers
by the SQLite write lock), then drop the row in a third transaction;
interrupted runs are recovered on the next pass. The same file phase sweeps
orphan files left by writer transactions that rolled back after
``store()`` published the file. A committed source can never reference a
missing file; callers must register sources via ``attach_source()`` inside a
single transaction.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import threading
import uuid
from pathlib import Path

from database.repository import insert_metadata_source
from .limits import INLINE_THRESHOLD_BYTES, MAX_RAW_SIZE_BYTES

# Serializes the file-mutating sections of store() within this process.
# Cross-actor serialization (store vs GC, including other processes) is
# provided by the SQLite write lock: writers hold it across their whole
# store+insert transaction and the GC file phase holds it while unlinking.
_FILE_LOCK = threading.Lock()


class RawTooLargeError(ValueError):
    """A single raw source exceeds MAX_RAW_SIZE_BYTES."""


def compute_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class MetadataStore:
    def __init__(self, data_dir: Path):
        self.blobs_dir = Path(data_dir) / "metadata_blobs"

    def blob_path(self, sha256: str) -> Path:
        return self.blobs_dir / sha256[:2] / f"{sha256}.bin"

    def store(self, conn, raw: bytes) -> tuple:
        """Returns ``(size, sha256, inline_blob_or_None, blob_sha256_or_None)``.

        The caller persists the result into a metadata sources row together
        with ``raw_size`` and ``raw_sha256``.
        """
        size = len(raw)
        if size > MAX_RAW_SIZE_BYTES:
            raise RawTooLargeError(
                f"raw metadata source is {size} bytes, limit is {MAX_RAW_SIZE_BYTES}")
        sha = compute_sha256(raw)
        if size <= INLINE_THRESHOLD_BYTES:
            return size, sha, raw, None
        with _FILE_LOCK:
            # One atomic statement: the row exists and is active again, even
            # if a concurrent GC had marked it 'deleting' in phase 1.
            conn.execute(
                "INSERT INTO metadata_blobs (sha256, size) VALUES (?, ?) "
                "ON CONFLICT(sha256) DO UPDATE SET status='active'",
                (sha, size))
            path = self.blob_path(sha)
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                # Unique temp file in the target directory, published
                # atomically with os.replace; removed on any error so no
                # junk is left behind.
                fd, tmp_name = tempfile.mkstemp(
                    dir=str(path.parent), prefix=".blob-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(raw)
                    os.replace(tmp_name, path)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
        return size, sha, None, sha

    def load(self, inline, blob_sha256) -> bytes:
        if inline is not None:
            return bytes(inline)
        if blob_sha256 is None:
            raise ValueError("source has neither inline raw nor blob reference")
        path = self.blob_path(blob_sha256)
        if not path.exists():
            raise FileNotFoundError(f"metadata blob file missing: {path}")
        return path.read_bytes()

    def collect_garbage(self, conn, _after_mark=None) -> int:
        """Remove blobs no metadata source references; returns the count.

        Two-phase model (crash safe, audit follow-up 1):

        * Phase 1 (transaction): check the absence of references in both
          sources tables and set ``status='deleting'``, COMMIT.
        * File phase (IMMEDIATE transaction): delete the physical file for
          every still-unreferenced ``deleting`` row; a ``deleting`` row that
          gained a reference in the meantime is reverted to ``active``; then
          sweep orphan blob files that have no ``metadata_blobs`` row (left
          by rolled-back writer transactions). The write lock serializes
          this phase against writer commits.
        * Phase 2 (transaction): delete the rows that are still ``deleting``
          and unreferenced, COMMIT.

        A crash after the file was removed but before phase 2 leaves a
        ``deleting`` row without a file; the next run treats it as a leftover
        and removes the row. A crash between phase 1 and the file phase
        leaves a ``deleting`` row with its file; the next run removes both.

        ``_after_mark`` is a test hook invoked after the phase-1 COMMIT, to
        force a deterministic interleaving with a concurrent writer.
        """
        if conn.in_transaction:
            raise RuntimeError(
                "collect_garbage: caller must not hold an open transaction")

        # Phase 1: mark unreferenced active blobs.
        conn.execute("BEGIN IMMEDIATE")
        try:
            candidates = [row["sha256"] for row in conn.execute(
                "SELECT sha256 FROM metadata_blobs WHERE status='active' "
                "AND NOT EXISTS (SELECT 1 FROM image_metadata_sources s "
                "  WHERE s.blob_sha256 = metadata_blobs.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM video_metadata_sources s "
                "  WHERE s.blob_sha256 = metadata_blobs.sha256)")]
            for sha in candidates:
                conn.execute(
                    "UPDATE metadata_blobs SET status='deleting' WHERE sha256=?",
                    (sha,))
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        if _after_mark is not None:
            _after_mark()

        # File phase: runs in its own IMMEDIATE transaction so the reference
        # re-check and the unlink are serialized against writer commits by
        # the same SQLite write lock a writer holds from BEGIN IMMEDIATE.
        # (A crash inside this transaction rolls the row changes back; the
        # leftover deleting row is recovered by the next run.)
        #
        # No _FILE_LOCK here on purpose: writers hold the write lock across
        # their whole store+insert transaction, and this phase holds it while
        # unlinking, so the DB lock alone serializes the file operations.
        # Taking _FILE_LOCK first (before the write lock) would deadlock
        # AB-BA against a writer that holds the write lock and waits for
        # _FILE_LOCK inside store().
        conn.execute("BEGIN IMMEDIATE")
        try:
            marked = [row["sha256"] for row in conn.execute(
                "SELECT sha256 FROM metadata_blobs WHERE status='deleting'")]
            for sha in marked:
                referenced = conn.execute(
                    "SELECT 1 FROM image_metadata_sources WHERE blob_sha256=? "
                    "UNION ALL SELECT 1 FROM video_metadata_sources WHERE blob_sha256=?",
                    (sha, sha)).fetchone() is not None
                if referenced:
                    conn.execute(
                        "UPDATE metadata_blobs SET status='active' WHERE sha256=?",
                        (sha,))
                    continue
                path = self.blob_path(sha)
                if path.exists():
                    path.unlink()
            # Orphan sweep: blob files without a metadata_blobs row. They
            # arise when a writer transaction rolls back (or the process
            # crashes before COMMIT) after store() published the file. Safe
            # under the write lock: an open writer tx holds the lock until
            # COMMIT, so inside this transaction a file is either paired
            # with a committed row (kept) or is a true orphan (removed).
            # No ref counting required.
            for dirpath, _dirnames, filenames in os.walk(self.blobs_dir):
                for name in filenames:
                    if not name.endswith(".bin"):
                        continue
                    row = conn.execute(
                        "SELECT 1 FROM metadata_blobs WHERE sha256=?",
                        (name[: -len(".bin")],)).fetchone()
                    if row is None:
                        (Path(dirpath) / name).unlink(missing_ok=True)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

        # Phase 2: drop the rows that are still deleting and unreferenced.
        conn.execute("BEGIN IMMEDIATE")
        removed = 0
        try:
            rows = [row["sha256"] for row in conn.execute(
                "SELECT sha256 FROM metadata_blobs WHERE status='deleting' "
                "AND NOT EXISTS (SELECT 1 FROM image_metadata_sources s "
                "  WHERE s.blob_sha256 = metadata_blobs.sha256) "
                "AND NOT EXISTS (SELECT 1 FROM video_metadata_sources s "
                "  WHERE s.blob_sha256 = metadata_blobs.sha256)")]
            for sha in rows:
                conn.execute(
                    "DELETE FROM metadata_blobs WHERE sha256=? AND status='deleting'",
                    (sha,))
                removed += 1
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return removed


def attach_source(conn, store, media, media_id, raw, **source_fields):
    """Store ``raw`` and register the metadata source row atomically.

    The caller must own a single SQLite transaction (e.g. ``with db.tx()``)
    so that the ``metadata_blobs`` row, the source reference and, for large
    raws, the file become visible together. Then GC never observes an
    unreferenced blob that a writer is about to reference: a writer holds the
    write lock from BEGIN IMMEDIATE until COMMIT, and the GC file phase
    re-checks references under the same lock. Returns the new source id.

    Raises ``RuntimeError`` when called without an open transaction, so a
    caller cannot silently reintroduce the store/insert race.
    """
    if not conn.in_transaction:
        raise RuntimeError(
            "attach_source: caller must hold an open transaction "
            "(e.g. `with db.tx() as conn`); otherwise GC can collect the "
            "blob between store() and the source registration")
    size, sha, inline, blob = store.store(conn, raw)
    row = dict(source_fields)
    row[f"{media}_id"] = media_id
    row["raw_size"] = size
    row["raw_sha256"] = sha
    row["raw_inline"] = inline
    row["blob_sha256"] = blob
    row.setdefault("id", uuid.uuid4().hex)
    return insert_metadata_source(conn, media, row)