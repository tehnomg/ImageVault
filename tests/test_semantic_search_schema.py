import sqlite3
import struct
import uuid

import pytest

from database.db import Database
from database import repository as repo


def _image(conn):
    volume_id = uuid.uuid4().hex
    image_id = uuid.uuid4().hex
    conn.execute("INSERT INTO volumes (id, anchor) VALUES (?, ?)", (volume_id, "X:/"))
    conn.execute(
        "INSERT INTO images (id, volume_id, relative_path, filename, extension) "
        "VALUES (?, ?, ?, ?, ?)",
        (image_id, volume_id, "demo/test.png", "test.png", ".png"),
    )
    return image_id


def test_semantic_migration_creates_tables_and_ocr_fts(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)
    ocr_id = uuid.uuid4().hex

    conn.execute(
        "INSERT INTO image_ocr (id, image_id, engine, text_content) VALUES (?, ?, ?, ?)",
        (ocr_id, image_id, "test-ocr", "Strata connection error"),
    )
    rows = conn.execute(
        "SELECT image_id FROM image_ocr_fts WHERE image_ocr_fts MATCH ?",
        ("Strata",),
    ).fetchall()
    assert [r["image_id"] for r in rows] == [image_id]

    conn.execute("UPDATE image_ocr SET stale=1 WHERE id=?", (ocr_id,))
    count = conn.execute(
        "SELECT COUNT(*) FROM image_ocr_fts WHERE image_ocr_fts MATCH ?",
        ("Strata",),
    ).fetchone()[0]
    assert count == 0


def test_embedding_vector_blob_length_is_enforced(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)

    conn.execute(
        "INSERT INTO image_embeddings "
        "(id, image_id, model_id, vector_dim, vector_data, "
        "preprocess_version, source_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, image_id, "EmbeddingGemma-2", 2,
         struct.pack("<2f", 0.1, 0.2), "image-v1", "a" * 64),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO image_embeddings "
            "(id, image_id, model_id, vector_dim, vector_data, "
            "preprocess_version, source_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, image_id, "invalid-vector", 2,
             b"bad", "image-v1", "a" * 64),
        )


def test_source_change_marks_derived_results_stale_but_keeps_user_labels(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)

    ai_id, user_id = uuid.uuid4().hex, uuid.uuid4().hex
    conn.execute(
        "INSERT INTO image_classifications "
        "(id, image_id, taxonomy, label, source, model_id) VALUES (?, ?, ?, ?, 'ai', ?)",
        (ai_id, image_id, "image_type", "screenshot", "test-model"),
    )
    conn.execute(
        "INSERT INTO image_classifications "
        "(id, image_id, taxonomy, label, source) VALUES (?, ?, ?, ?, 'user')",
        (user_id, image_id, "image_type", "reference",),
    )
    conn.execute(
        "INSERT INTO image_ocr (id, image_id, engine, text_content) VALUES (?, ?, ?, ?)",
        (uuid.uuid4().hex, image_id, "test-ocr", "sample text"),
    )
    conn.execute(
        "INSERT INTO image_embeddings "
        "(id, image_id, model_id, vector_dim, vector_data, "
        "preprocess_version, source_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, image_id, "test-model", 2,
         struct.pack("<2f", 0.1, 0.2), "image-v1", "b" * 64),
    )

    repo.mark_analyses_stale(conn, image_id)

    assert conn.execute(
        "SELECT stale FROM image_classifications WHERE id=?", (ai_id,)
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT stale FROM image_classifications WHERE id=?", (user_id,)
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT stale FROM image_ocr WHERE image_id=?", (image_id,)
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT stale FROM image_embeddings WHERE image_id=?", (image_id,)
    ).fetchone()[0] == 1
