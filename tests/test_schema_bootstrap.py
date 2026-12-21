"""A0 policy: canonical-schema bootstrap without migrations or legacy adoption.

A fresh database gets schema.sql applied and user_version=SCHEMA_VERSION.
An existing database is verified against SCHEMA_VERSION only; a mismatch (or
missing required tables) is reported with the exact path and an explicit
recreate instruction, and the file is left untouched. Recreation happens only
through the explicit CLI (``python -m database.db recreate --data-dir DIR``).
"""

import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

from core.process_lock import DatabaseInUseError, DatabaseProcessLock
from database.db import (
    Database,
    REQUIRED_TABLES,
    SCHEMA_FILE,
    SCHEMA_VERSION,
    check_database,
    main,
    recreate_database,
)

ROOT = Path(__file__).resolve().parents[1]


def _seed_catalog(connection):
    volume_id = uuid.uuid4().hex
    image_id = uuid.uuid4().hex
    connection.execute(
        "INSERT INTO volumes (id, anchor, status) VALUES (?, ?, 'online')",
        (volume_id, "X:/"),
    )
    connection.execute(
        "INSERT INTO images (id, volume_id, relative_path, filename, extension) "
        "VALUES (?, ?, ?, ?, ?)",
        (image_id, volume_id, "photos/test.png", "test.png", ".png"),
    )
    connection.commit()
    return volume_id, image_id


def _create_database_with_version(path, version, seed=True):
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    connection.execute(f"PRAGMA user_version={version}")
    if seed:
        _seed_catalog(connection)
    connection.commit()
    connection.close()


def test_fresh_database_creates_canonical_schema(tmp_path):
    db = Database(tmp_path / "fresh.db")
    db.init()
    connection = db.conn()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    tables = {
        row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert REQUIRED_TABLES <= tables
    state = connection.execute(
        "SELECT schema_sha256 FROM schema_state WHERE singleton=1"
    ).fetchone()
    assert state is not None and len(state["schema_sha256"]) == 64
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # Idempotent: a second init verifies instead of recreating.
    db.init()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert connection.execute(
        "SELECT COUNT(*) FROM schema_state"
    ).fetchone()[0] == 1


def test_current_version_database_opens_without_mutation(tmp_path):
    path = tmp_path / "imagevault.db"
    volume_id, image_id = None, None
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    volume_id, image_id = _seed_catalog(connection)
    connection.commit()
    connection.close()

    db = Database(path)
    db.init()
    connection = db.conn()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert connection.execute(
        "SELECT filename FROM images WHERE id=?", (image_id,)
    ).fetchone()[0] == "test.png"


def test_stale_version_database_is_reported_and_untouched(tmp_path):
    path = tmp_path / "imagevault.db"
    _create_database_with_version(path, version=SCHEMA_VERSION - 1)

    with pytest.raises(RuntimeError, match="recreate") as excinfo:
        Database(path).init()
    message = str(excinfo.value)
    assert str(path) in message
    assert "python -m database.db recreate" in message

    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
    assert connection.execute("SELECT COUNT(*) FROM images").fetchone()[0] >= 1
    connection.close()


def test_newer_version_database_is_reported_and_untouched(tmp_path):
    path = tmp_path / "newer.db"
    db = Database(path)
    db.init()
    db.conn().execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")

    with pytest.raises(RuntimeError, match="recreate"):
        Database(path).init()

    assert db.conn().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1


def test_incompatible_nonempty_database_is_not_modified(tmp_path):
    path = tmp_path / "unknown.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE unrelated (value TEXT)")
    connection.execute("INSERT INTO unrelated VALUES ('preserve me')")
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="recreate"):
        Database(path).init()

    connection = sqlite3.connect(path)
    assert connection.execute("SELECT value FROM unrelated").fetchone()[0] == "preserve me"
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
    connection.close()


def test_recreate_replaces_only_the_target_database(tmp_path, capsys):
    data_a = tmp_path / "library_a"
    data_b = tmp_path / "library_b"
    data_a.mkdir()
    data_b.mkdir()
    path_a = data_a / "imagevault.db"
    path_b = data_b / "imagevault.db"
    _create_database_with_version(path_a, version=1)
    _create_database_with_version(path_b, version=SCHEMA_VERSION)

    assert recreate_database(data_a, assume_yes=True) == 0
    out = capsys.readouterr().out
    assert str(path_a.resolve()) in out

    connection = sqlite3.connect(path_a)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert connection.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0
    connection.close()

    # The other library is untouched.
    check = sqlite3.connect(path_b)
    assert check.execute("SELECT COUNT(*) FROM images").fetchone()[0] >= 1
    assert check.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    check.close()


def test_recreate_without_confirmation_aborts_untouched(tmp_path, capsys):
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    path = data_dir / "imagevault.db"
    _create_database_with_version(path, version=1)

    assert recreate_database(data_dir, assume_yes=False,
                             confirm=lambda db_path: False) == 1
    out = capsys.readouterr().out
    assert str(path.resolve()) in out
    assert "aborted" in out

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    assert check.execute("SELECT COUNT(*) FROM images").fetchone()[0] >= 1
    check.close()


def test_recreate_default_confirmation_refuses_without_tty(tmp_path, capsys):
    # Under pytest stdin is captured and is not a terminal: the default
    # confirmation must refuse instead of deleting blindly.
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    path = data_dir / "imagevault.db"
    _create_database_with_version(path, version=1)

    assert recreate_database(data_dir) == 1
    out = capsys.readouterr().out
    assert "--yes" in out

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    check.close()


def test_recreate_confirmation_eof_refuses(tmp_path, capsys, monkeypatch):
    class EofStdin:
        def isatty(self):
            return True

        def readline(self):
            raise EOFError

    monkeypatch.setattr(sys, "stdin", EofStdin())
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    path = data_dir / "imagevault.db"
    _create_database_with_version(path, version=1)

    assert recreate_database(data_dir) == 1
    out = capsys.readouterr().out
    assert "--yes" in out

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    check.close()


def test_recreate_confirmation_callback_accepts(tmp_path):
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    path = data_dir / "imagevault.db"
    _create_database_with_version(path, version=1)

    seen = []
    assert recreate_database(
        data_dir, confirm=lambda db_path: seen.append(db_path) or True) == 0
    assert seen == [path.resolve()]

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    check.close()


def test_recreate_respects_process_lock(tmp_path, capsys):
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    path = data_dir / "imagevault.db"
    _create_database_with_version(path, version=1)

    lock = DatabaseProcessLock(path)
    lock.acquire()
    try:
        with pytest.raises(DatabaseInUseError):
            recreate_database(data_dir, assume_yes=True)
    finally:
        lock.release()

    # After release the same recreation succeeds.
    assert recreate_database(data_dir, assume_yes=True) == 0
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    check.close()


def test_check_reports_path_without_mutation(tmp_path, capsys):
    path = tmp_path / "imagevault.db"
    _create_database_with_version(path, version=1)

    assert check_database(tmp_path) == 0
    out = capsys.readouterr().out
    assert str(path.resolve()) in out
    assert "incompatible" in out

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    check.close()


def test_check_reports_missing_database(tmp_path, capsys):
    assert check_database(tmp_path) == 0
    out = capsys.readouterr().out
    assert "missing" in out


def test_check_detects_missing_required_table(tmp_path, capsys):
    """A database with the correct user_version but a missing required table
    must be reported incompatible (audit follow-up: version alone is not
    enough for ``compatible``)."""
    data_dir = tmp_path / "data"
    db = Database(data_dir / "imagevault.db")
    db.init()

    assert check_database(data_dir) == 0
    assert "status: compatible" in capsys.readouterr().out

    db.conn().execute("DROP TABLE metadata_blobs")

    assert check_database(data_dir) == 0
    out = capsys.readouterr().out
    assert "status: incompatible" in out
    assert "metadata_blobs" in out
    # the diagnostic did not modify the database
    check = sqlite3.connect(data_dir / "imagevault.db")
    assert check.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    check.close()


def test_cli_recreate_subcommand(tmp_path, capsys):
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    _create_database_with_version(data_dir / "imagevault.db", version=1)

    assert main(["recreate", "--data-dir", str(data_dir), "--yes"]) == 0
    out = capsys.readouterr().out
    assert str((data_dir / "imagevault.db").resolve()) in out

    connection = sqlite3.connect(data_dir / "imagevault.db")
    assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    connection.close()


def test_cli_recreate_without_yes_refuses(tmp_path, capsys):
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    path = data_dir / "imagevault.db"
    _create_database_with_version(path, version=1)

    assert main(["recreate", "--data-dir", str(data_dir)]) == 1
    out = capsys.readouterr().out
    assert "--yes" in out

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 1
    check.close()