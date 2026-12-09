import uuid

import numpy as np
from PIL import Image

from config import Config
from core.embeddings import EmbeddingClient
from database.db import Database
from services.catalog import CatalogService


class FakeContext:
    def checkpoint(self):
        return None

    def progress(self, value, message=None):
        return None


def test_embedding_job_caches_vectors_and_semantic_search_checks_freshness(tmp_path, monkeypatch):
    anchor = tmp_path / "volume"
    root = anchor / "collection"
    root.mkdir(parents=True)
    source = root / "car.png"
    Image.new("RGB", (160, 90), "white").save(source)

    cfg = Config(data_dir=tmp_path / "data")
    for path in (cfg.data_dir, cfg.thumbs_dir, cfg.logs_dir, cfg.backups_dir):
        path.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    db.init()

    volume_id, image_id = uuid.uuid4().hex, uuid.uuid4().hex
    conn = db.conn()
    conn.execute(
        "INSERT INTO volumes (id,anchor,status) VALUES (?,?,'online')",
        (volume_id, str(anchor)),
    )
    conn.execute(
        "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
        "VALUES (?,?,?,?,?,'ok')",
        (image_id, volume_id, "collection/car.png", "car.png", ".png"),
    )

    calls = []
    def fake_image(self, path):
        calls.append(path)
        vector = np.zeros(768, dtype=np.float32)
        vector[0] = 1.0
        return vector

    def fake_query(self, query):
        vector = np.zeros(768, dtype=np.float32)
        vector[0] = 1.0
        return vector

    monkeypatch.setattr(EmbeddingClient, "embed_image", fake_image)
    monkeypatch.setattr(EmbeddingClient, "embed_query", fake_query)

    service = CatalogService(db, cfg)
    assert service.request_embedding_images([image_id])
    first = service.run_embedding_images(
        {"image_ids": [image_id]}, FakeContext()
    )
    assert first["processed"] == 1
    assert len(calls) == 1

    results = service.search_semantic("a vehicle")
    assert results["total"] == 1
    assert results["items"][0]["image_id"] == image_id
    assert results["items"][0]["score"] == 1.0
    assert results["items"][0]["source_verified"] is True

    second = service.run_embedding_images(
        {"image_ids": [image_id]}, FakeContext()
    )
    assert second["unchanged"] == 1
    assert len(calls) == 1

    Image.new("RGB", (160, 90), "black").save(source)
    stale = service.search_semantic("a vehicle")
    assert stale["total"] == 0
    assert conn.execute(
        "SELECT stale FROM image_embeddings WHERE image_id=?", (image_id,)
    ).fetchone()["stale"] == 1
