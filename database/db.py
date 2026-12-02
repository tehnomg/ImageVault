from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("imagevault.db")
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
LEGACY_SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"

# Databases created by the short-lived canonical-schema development build had
# user_version=0 and a fingerprint of schema.sql. Adopt them without rebuilding
# or rewriting catalog data. Accept LF and CRLF fingerprints for Windows checkouts.
REQUIRED_TABLES = {
    "volumes", "roots", "images", "fingerprints", "duplicate_groups",
    "duplicate_members", "analyses", "tags", "tag_synonyms", "image_tags",
    "videos", "video_frames", "video_analyses", "jobs", "file_actions",
    "settings", "auth_sessions", "image_classifications", "image_ocr",
    "image_ocr_fts", "image_embeddings", "duplicate_confirmations",
}

LEGACY_REQUIRED_TABLES = {
    "volumes", "roots", "images", "fingerprints", "duplicate_groups",
    "duplicate_members", "analyses", "tags", "tag_synonyms", "image_tags",
    "videos", "video_frames", "video_analyses", "jobs", "file_actions",
    "settings", "auth_sessions", "image_classifications", "image_ocr",
    "image_ocr_fts", "image_embeddings", "duplicate_confirmations",
    "schema_state",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _migrations() -> list[tuple[int, Path]]:
    out = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        try:
            number = int(path.name.split("_", 1)[0])
        except (ValueError, IndexError) as exc:
            raise RuntimeError(f"invalid migration filename: {path.name}") from exc
        out.append((number, path))
    numbers = [number for number, _ in out]
    if numbers != list(range(1, len(numbers) + 1)):
        raise RuntimeError("migration numbering must be sequential without gaps")
    return out


class Database:
    """One SQLite connection per thread; WAL; short transactions; forward migrations."""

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
        connection = self.conn()
        migrations = _migrations()
        latest = migrations[-1][0] if migrations else 0
        current = connection.execute("PRAGMA user_version").fetchone()[0]

        if current > latest:
            raise RuntimeError(
                f"database schema version {current} is newer than this application "
                f"supports (latest migration: {latest}); refusing to modify it"
            )

        if current == 0:
            existing = {
                row["name"] for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if existing:
                self._adopt_legacy_canonical_database(connection, existing, latest)
                current = latest

        for number, path in migrations:
            if number <= current:
                continue
            sql = path.read_text(encoding="utf-8")
            log.info("applying migration %04d (%s)", number, path.name)
            try:
                connection.executescript(
                    "BEGIN IMMEDIATE;\n" + sql
                    + f"\nPRAGMA user_version={number};\nCOMMIT;"
                )
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                log.exception("migration %04d failed, rolled back", number)
                raise

    @staticmethod
    def _adopt_legacy_canonical_database(connection, existing: set[str], latest: int):
        if "schema_state" not in existing:
            raise RuntimeError(
                "database has user_version=0 but is not empty and has no recognized "
                "legacy schema marker; refusing to guess or recreate it"
            )
        state = connection.execute(
            "SELECT schema_sha256 FROM schema_state WHERE singleton=1"
        ).fetchone()
        if not state or not LEGACY_SCHEMA_FILE.is_file():
            raise RuntimeError(
                "database has an unknown legacy schema fingerprint; refusing to "
                "modify it automatically"
            )
        schema_bytes = LEGACY_SCHEMA_FILE.read_bytes()
        accepted_hashes = {
            hashlib.sha256(schema_bytes).hexdigest(),
            hashlib.sha256(schema_bytes.replace(b"\r\n", b"\n")).hexdigest(),
        }
        if state["schema_sha256"] not in accepted_hashes:
            raise RuntimeError(
                "database has an unknown legacy schema fingerprint; refusing to "
                "modify it automatically"
            )
        missing = LEGACY_REQUIRED_TABLES - existing
        if missing:
            raise RuntimeError(
                "legacy canonical database is incomplete (missing tables: "
                + ", ".join(sorted(missing)) + "); refusing automatic adoption"
            )
        volume_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(volumes)")
        }
        if "identity_warning" not in volume_columns:
            raise RuntimeError(
                "legacy canonical database is missing volumes.identity_warning; "
                "refusing automatic adoption"
            )
        # The fingerprint proves that this database already contains the full
        # schema represented by migrations 0001–0003. Only advance user_version.
        connection.execute(f"PRAGMA user_version={latest}")
        log.info("adopted verified legacy canonical database at schema version %d", latest)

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
