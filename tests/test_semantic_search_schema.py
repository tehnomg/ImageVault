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


def _embedding(conn, image_id, *, prompt_version="", dtype="float32", vector=None):
    vector = vector if vector is not None else struct.pack("<2f", 0.1, 0.2)
    return conn.execute(
        "INSERT INTO image_embeddings "
        "(id, image_id, model_id, vector_dim, vector_dtype, vector_data, "
        "preprocess_version, prompt_version, source_sha256) "
        "VALUES (?, ?, ?, 2, ?, ?, 'image-v1', ?, ?)",
        (uuid.uuid4().hex, image_id, "EmbeddingGemma-2", dtype, vector,
         prompt_version, "a" * 64),
    )


def test_canonical_schema_creates_ocr_fts(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)
    ocr_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO image_ocr (id, image_id, engine, text_content, source_sha256) VALUES (?, ?, ?, ?, ?)",
        (ocr_id, image_id, "test-ocr", "Strata connection error", "a" * 64),
    )
    rows = conn.execute(
        "SELECT image_id FROM image_ocr_fts WHERE image_ocr_fts MATCH ?", ("Strata",)
    ).fetchall()
    assert [r["image_id"] for r in rows] == [image_id]

    conn.execute("UPDATE image_ocr SET stale=1 WHERE id=?", (ocr_id,))
    count = conn.execute(
        "SELECT COUNT(*) FROM image_ocr_fts WHERE image_ocr_fts MATCH ?", ("Strata",)
    ).fetchone()[0]
    assert count == 0


def test_embedding_vector_blob_length_is_enforced(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)
    _embedding(conn, image_id)
    with pytest.raises(sqlite3.IntegrityError):
        _embedding(conn, image_id, vector=b"bad", prompt_version="bad")


def test_prompt_version_is_part_of_embedding_identity(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)
    _embedding(conn, image_id, prompt_version="query-v1")
    _embedding(conn, image_id, prompt_version="query-v2")
    count = conn.execute(
        "SELECT COUNT(*) FROM image_embeddings WHERE image_id=?", (image_id,)
    ).fetchone()[0]
    assert count == 2


def test_int8_is_rejected_until_quantization_metadata_exists(tmp_path):
    db = Database(tmp_path / "imagevault.db")
    db.init()
    conn = db.conn()
    image_id = _image(conn)
    with pytest.raises(sqlite3.IntegrityError):
        _embedding(conn, image_id, dtype="int8", vector=b"\\x01\\x02")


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
        (user_id, image_id, "image_type", "reference"),
    )
    conn.execute(
        "INSERT INTO image_ocr (id, image_id, engine, text_content, source_sha256) VALUES (?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, image_id, "test-ocr", "sample text", "a" * 64),
    )
    _embedding(conn, image_id, prompt_version="source-change")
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
