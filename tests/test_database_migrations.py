import hashlib
import sqlite3
import struct
import uuid
from pathlib import Path

import pytest

from database.db import Database


ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"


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
    return volume_id, image_id


def _create_v2_database(path):
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(
        (MIGRATIONS / "0001_initial.sql").read_text(encoding="utf-8")
        + "\nPRAGMA user_version=1;"
    )
    connection.executescript(
        (MIGRATIONS / "0002_auth_sessions.sql").read_text(encoding="utf-8")
        + "\nPRAGMA user_version=2;"
    )
    volume_id, image_id = _seed_catalog(connection)
    connection.execute(
        "INSERT INTO fingerprints (image_id, sha256) VALUES (?, ?)",
        (image_id, "a" * 64),
    )
    connection.execute(
        "INSERT INTO settings (key, value_json) VALUES ('pilot', '{\"kept\":true}')"
    )
    connection.commit()
    connection.close()
    return volume_id, image_id



def test_fresh_database_applies_all_migrations(tmp_path):
    db = Database(tmp_path / "fresh.db")
    db.init()
    connection = db.conn()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    volume_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(volumes)")
    }
    assert "identity_warning" in volume_columns
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='image_embeddings'"
    ).fetchone()[0] == 1
    db.init()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3

def test_v2_database_upgrades_to_v3_without_losing_catalog_data(tmp_path):
    path = tmp_path / "imagevault.db"
    volume_id, image_id = _create_v2_database(path)

    db = Database(path)
    db.init()
    connection = db.conn()

    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    assert connection.execute(
        "SELECT anchor FROM volumes WHERE id=?", (volume_id,)
    ).fetchone()[0] == "X:/"
    assert connection.execute(
        "SELECT filename FROM images WHERE id=?", (image_id,)
    ).fetchone()[0] == "test.png"
    assert connection.execute(
        "SELECT sha256 FROM fingerprints WHERE image_id=?", (image_id,)
    ).fetchone()[0] == "a" * 64
    assert connection.execute(
        "SELECT value_json FROM settings WHERE key='pilot'"
    ).fetchone()[0] == '{"kept":true}'
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {"image_classifications", "image_ocr", "image_ocr_fts",
            "image_embeddings", "duplicate_confirmations"} <= tables
    db.init()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3


def test_legacy_canonical_database_is_adopted_without_rewriting_derived_data(tmp_path):
    path = tmp_path / "legacy.db"
    schema_path = ROOT / "database" / "schema.sql"
    schema_bytes = schema_path.read_bytes()
    schema_hash = hashlib.sha256(schema_bytes).hexdigest()
    schema = schema_bytes.decode("utf-8")

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(schema)
    connection.execute(
        "INSERT INTO schema_state (singleton, schema_sha256) VALUES (1, ?)",
        (schema_hash,),
    )
    _, image_id = _seed_catalog(connection)
    connection.execute(
        "INSERT INTO image_ocr "
        "(id, image_id, engine, text_content, source_sha256) VALUES (?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, image_id, "tesseract", "legacy OCR text", "b" * 64),
    )
    connection.execute(
        "INSERT INTO image_embeddings "
        "(id, image_id, model_id, vector_dim, vector_data, preprocess_version, source_sha256) "
        "VALUES (?, ?, ?, 2, ?, ?, ?)",
        (uuid.uuid4().hex, image_id, "EmbeddingGemma-2",
         struct.pack("<2f", 0.25, 0.75), "rgb-exif-v1", "c" * 64),
    )
    connection.execute(
        "INSERT INTO image_classifications "
        "(id, image_id, taxonomy, label, source) VALUES (?, ?, ?, ?, 'user')",
        (uuid.uuid4().hex, image_id, "topic", "kept-label"),
    )
    connection.commit()
    connection.close()

    db = Database(path)
    db.init()
    connection = db.conn()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    assert connection.execute(
        "SELECT text_content FROM image_ocr WHERE image_id=?", (image_id,)
    ).fetchone()[0] == "legacy OCR text"
    assert connection.execute(
        "SELECT vector_data FROM image_embeddings WHERE image_id=?", (image_id,)
    ).fetchone()[0] == struct.pack("<2f", 0.25, 0.75)
    assert connection.execute(
        "SELECT label FROM image_classifications WHERE image_id=?", (image_id,)
    ).fetchone()[0] == "kept-label"
    assert connection.execute(
        "SELECT COUNT(*) FROM image_ocr_fts WHERE image_ocr_fts MATCH 'legacy'"
    ).fetchone()[0] == 1


def test_unknown_nonempty_unversioned_database_is_not_modified(tmp_path):
    path = tmp_path / "unknown.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE unrelated (value TEXT)")
    connection.execute("INSERT INTO unrelated VALUES ('preserve me')")
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="refusing to guess"):
        Database(path).init()

    connection = sqlite3.connect(path)
    assert connection.execute("SELECT value FROM unrelated").fetchone()[0] == "preserve me"
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
    connection.close()


def test_v1_database_upgrades_through_all_forward_migrations(tmp_path):
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(
        (MIGRATIONS / "0001_initial.sql").read_text(encoding="utf-8")
        + "\\nPRAGMA user_version=1;"
    )
    volume_id, image_id = _seed_catalog(connection)
    connection.execute(
        "INSERT INTO fingerprints (image_id, sha256) VALUES (?, ?)",
        (image_id, "d" * 64),
    )
    connection.commit()
    connection.close()

    db = Database(path)
    db.init()
    connection = db.conn()

    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    assert connection.execute(
        "SELECT anchor FROM volumes WHERE id=?", (volume_id,)
    ).fetchone()[0] == "X:/"
    assert connection.execute(
        "SELECT sha256 FROM fingerprints WHERE image_id=?", (image_id,)
    ).fetchone()[0] == "d" * 64
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='auth_sessions'"
    ).fetchone()[0] == 1
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='image_embeddings'"
    ).fetchone()[0] == 1


def test_failed_migration_rolls_back_and_can_be_retried(tmp_path, monkeypatch):
    import database.db as db_module

    migration_dir = tmp_path / "migrations"
    migration_dir.mkdir()
    (migration_dir / "0001_initial.sql").write_text(
        "CREATE TABLE baseline (value TEXT);", encoding="utf-8"
    )
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", migration_dir)

    path = tmp_path / "rollback.db"
    db = Database(path)
    db.init()
    connection = db.conn()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

    migration_path = migration_dir / "0002_broken.sql"
    migration_path.write_text(
        "CREATE TABLE transient (value TEXT);\\n"
        "THIS IS INTENTIONALLY INVALID SQL;\\n",
        encoding="utf-8",
    )
    with pytest.raises(sqlite3.OperationalError):
        db.migrate()

    assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='transient'"
    ).fetchone()[0] == 0

    migration_path.write_text(
        "CREATE TABLE recovered (value TEXT);", encoding="utf-8"
    )
    db.migrate()
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='recovered'"
    ).fetchone()[0] == 1
