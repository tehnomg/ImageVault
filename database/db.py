from __future__ import annotations

import argparse
import hashlib
import logging
import sqlite3
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from core.process_lock import DatabaseProcessLock

log = logging.getLogger("imagevault.db")

SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"

# Diagnostic marker of the canonical schema state (database/schema.sql).
# There are no migrations and no legacy adoption: a database whose
# user_version differs from SCHEMA_VERSION (or that is missing required
# tables) is reported as incompatible and left untouched until it is
# recreated explicitly, e.g. `python -m database.db recreate --data-dir DIR`.
# Bump this value whenever schema.sql changes.
SCHEMA_VERSION = 5

# Tables that the canonical schema must contain for a database to be usable.
REQUIRED_TABLES = {
    "volumes", "roots", "images", "fingerprints", "duplicate_groups",
    "duplicate_members", "analyses", "tags", "tag_synonyms", "image_tags",
    "videos", "video_frames", "video_analyses", "jobs", "file_actions",
    "settings", "auth_sessions", "image_classifications", "image_ocr",
    "image_ocr_fts", "image_embeddings", "duplicate_confirmations",
    "schema_state",
    "metadata_blobs",
    "image_metadata_sources", "video_metadata_sources",
    "image_metadata", "video_metadata",
    "image_metadata_conflicts", "video_metadata_conflicts",
    "metadata_fts",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _db_files(db_path: Path) -> list[Path]:
    """The database file plus its WAL/SHM sidecar files."""
    return [db_path,
            db_path.with_name(db_path.name + "-wal"),
            db_path.with_name(db_path.name + "-shm")]


class Database:
    """One SQLite connection per thread; WAL; short transactions;
    canonical-schema bootstrap without migrations."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()

    def conn(self) -> sqlite3.Connection:
        connection = getattr(self._local, "c", None)
        if connection is None:
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA synchronous=NORMAL")
            self._local.c = connection
        return connection

    def init(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn().execute("PRAGMA journal_mode=WAL")
        self.migrate()
        self._check_integrity()

    def migrate(self):
        """Bootstrap the canonical schema or verify an existing database.

        No migrations, no legacy adoption. A database that is empty of
        canonical tables gets the canonical schema applied. A database whose
        user_version differs from SCHEMA_VERSION, or that is missing required
        tables, is reported as incompatible and left untouched until it is
        recreated explicitly (``python -m database.db recreate --data-dir DIR``).
        """
        connection = self.conn()
        current = connection.execute("PRAGMA user_version").fetchone()[0]
        existing = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }

        if not existing:
            sql = SCHEMA_FILE.read_text(encoding="utf-8")
            log.info("creating canonical database at %s (schema version %d)",
                     self.path, SCHEMA_VERSION)
            try:
                connection.executescript(
                    "BEGIN IMMEDIATE;\n" + sql
                    + f"\nPRAGMA user_version={SCHEMA_VERSION};\nCOMMIT;"
                )
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                log.exception("canonical schema bootstrap failed, rolled back")
                raise
            connection.execute(
                "INSERT INTO schema_state (singleton, schema_sha256) VALUES (1, ?)",
                (hashlib.sha256(SCHEMA_FILE.read_bytes()).hexdigest(),),
            )
            return

        missing = REQUIRED_TABLES - existing
        if current != SCHEMA_VERSION or missing:
            details = ""
            if missing:
                details = "; missing tables: " + ", ".join(sorted(missing))
            raise RuntimeError(
                f"database {self.path} is incompatible with this application: "
                f"schema version on disk is {current}, expected {SCHEMA_VERSION}"
                f"{details}. Nothing was modified. Recreate it explicitly with: "
                f"python -m database.db recreate --data-dir <dir> "
                f"(target file: {self.path})"
            )
        log.debug("database %s verified at schema version %d", self.path, current)

    def _check_integrity(self):
        connection = self.conn()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"ImageVault database integrity check failed: {integrity}")
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise RuntimeError(
                f"ImageVault database contains {len(foreign_key_errors)} foreign-key violation(s)"
            )

    @contextmanager
    def tx(self):
        connection = self.conn()
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    def backup(self, dest: Path):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(dest)
        try:
            self.conn().backup(target)
        finally:
            target.close()


# ---------------------------------------------------------------------------
# Explicit CLI: diagnostic check and explicit recreation of ONE database.
# `python -m database.db check --data-dir DIR`
# `python -m database.db recreate --data-dir DIR`
# ---------------------------------------------------------------------------

def _target_path(data_dir: Path) -> Path:
    return (Path(data_dir) / "imagevault.db").resolve()


def check_database(data_dir: Path) -> int:
    """Print the exact database path, its on-disk schema version and whether
    all required tables are present. Read-only."""
    db_path = _target_path(data_dir)
    print(f"database path: {db_path}")
    if not db_path.exists():
        print("status: missing")
        return 0
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        existing = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
    finally:
        connection.close()
    missing = REQUIRED_TABLES - existing
    print(f"schema version on disk: {version}")
    print(f"tables on disk: {len(existing)}")
    print(f"required tables: {len(REQUIRED_TABLES)}, missing: {len(missing)}")
    if missing:
        print("missing tables: " + ", ".join(sorted(missing)))
    if version == SCHEMA_VERSION and not missing:
        print("status: compatible")
    else:
        print("status: incompatible (recreate explicitly if needed)")
    return 0


def recreate_database(data_dir: Path, assume_yes: bool = False, confirm=None) -> int:
    """Show the exact target path, replace that single database (and its
    WAL/SHM sidecars) with a freshly created canonical one, and verify it.

    Deletion is guarded twice: an explicit confirmation (interactive prompt
    or ``--yes`` / ``assume_yes=True``) and the exclusive
    :class:`DatabaseProcessLock`, so a running ImageVault instance that
    still owns the database blocks the recreation. The target path is
    validated before anything is removed. Returns a process exit code.
    """
    db_path = _target_path(data_dir)
    print(f"database path: {db_path}")

    # Validate the target before any deletion.
    if db_path.exists():
        if not db_path.is_file():
            print(f"error: {db_path} exists but is not a regular file; "
                  "nothing was modified")
            return 2
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        print(f"current schema version on disk: {version}")

    if not assume_yes:
        if confirm is None:
            confirm = _default_confirm
        if not confirm(db_path):
            print("aborted: nothing was modified")
            return 1

    lock = DatabaseProcessLock(db_path)
    lock.acquire()  # DatabaseInUseError if another instance owns the database
    try:
        for path in _db_files(db_path):
            if path.exists():
                path.unlink()
                print(f"removed: {path}")
        Database(db_path).init()
    finally:
        lock.release()
    print(f"recreated: {db_path}")
    return 0


def _default_confirm(db_path: Path) -> bool:
    """Interactive confirmation; refuses when stdin is not a terminal
    or when the terminal delivers no answer (EOF)."""
    if not sys.stdin.isatty():
        print("refusing to delete without confirmation; "
              "pass --yes or run interactively")
        return False
    try:
        answer = input(f"Type 'yes' to recreate {db_path}: ")
    except EOFError:
        print("no confirmation received; pass --yes to confirm "
              "non-interactively")
        return False
    return answer.strip().lower() == "yes"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m database.db",
        description="ImageVault database maintenance (no migrations).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    recreate_parser = None
    for name in ("check", "recreate"):
        p = sub.add_parser(name)
        p.add_argument("--data-dir", required=True, type=Path,
                       help="directory containing imagevault.db (one library)")
        if name == "recreate":
            recreate_parser = p
    recreate_parser.add_argument(
        "--yes", action="store_true",
        help="skip the interactive confirmation prompt")
    args = parser.parse_args(argv)
    if args.command == "check":
        return check_database(args.data_dir)
    return recreate_database(args.data_dir, assume_yes=args.yes)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))