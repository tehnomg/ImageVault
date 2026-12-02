from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("imagevault.db")
SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"

REQUIRED_TABLES = {
    "volumes", "roots", "images", "fingerprints", "duplicate_groups",
    "duplicate_members", "analyses", "tags", "tag_synonyms", "image_tags",
    "videos", "video_frames", "video_analyses", "jobs", "file_actions",
    "settings", "auth_sessions", "image_classifications", "image_ocr",
    "image_embeddings", "duplicate_confirmations", "schema_state",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Database:
    """One SQLite connection per thread; WAL and short write transactions.

    Development uses one canonical fresh schema. There is deliberately no
    in-place migration framework while the catalog is disposable.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        return c

    def init(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        c = self.conn()
        c.execute("PRAGMA journal_mode=WAL")
        existing = {
            row["name"] for row in c.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if not existing:
            if not SCHEMA_FILE.is_file():
                raise RuntimeError(f"canonical database schema not found: {SCHEMA_FILE}")
            log.info("creating fresh ImageVault database from %s", SCHEMA_FILE)
            schema_bytes = SCHEMA_FILE.read_bytes()
            schema_hash = hashlib.sha256(schema_bytes).hexdigest()
            try:
                c.executescript("BEGIN IMMEDIATE;\n" +
                                schema_bytes.decode("utf-8") +
                                "\nCOMMIT;")
                c.execute(
                    "INSERT INTO schema_state (singleton, schema_sha256) VALUES (1, ?)",
                    (schema_hash,),
                )
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        else:
            missing = REQUIRED_TABLES - existing
            if missing:
                raise RuntimeError(
                    "ImageVault database is not based on the current canonical schema "
                    f"(missing tables: {', '.join(sorted(missing))}). "
                    "This development build does not upgrade old databases. "
                    "Stop ImageVault and recreate the disposable database."
                )
            schema_state = c.execute(
                "SELECT schema_sha256 FROM schema_state WHERE singleton=1"
            ).fetchone()
            current_hash = hashlib.sha256(SCHEMA_FILE.read_bytes()).hexdigest()
            if not schema_state or schema_state["schema_sha256"] != current_hash:
                raise RuntimeError(
                    "The canonical database schema has changed since this database "
                    "was created. This development build does not migrate databases; "
                    "stop ImageVault and recreate the disposable database."
                )
            columns = {
                row["name"] for row in c.execute("PRAGMA table_info(volumes)")
            }
            if "identity_warning" not in columns:
                raise RuntimeError(
                    "ImageVault database has an outdated volumes table. "
                    "Stop ImageVault and recreate the disposable development database."
                )

        integrity = c.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"ImageVault database integrity check failed: {integrity}")
        fk_errors = c.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise RuntimeError(
                f"ImageVault database contains {len(fk_errors)} foreign-key violation(s)"
            )

    def backup(self, dest: Path):
        """Create a consistent online SQLite backup, including committed WAL data."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(dest)
        try:
            self.conn().backup(target)
        finally:
            target.close()

    @contextmanager
    def tx(self):
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
