import uuid
from io import BytesIO

import numpy as np
from PIL import Image

from config import Config
from core.embeddings import EmbeddingClient
from database.db import Database
from services.catalog import CatalogService


def _catalog(tmp_path):
    anchor = tmp_path / "volume"
    root = anchor / "collection"
    root.mkdir(parents=True)
    cfg = Config(data_dir=tmp_path / "data")
    for path in (cfg.data_dir, cfg.thumbs_dir, cfg.logs_dir, cfg.backups_dir):
        path.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    db.init()
    volume_id = uuid.uuid4().hex
    conn = db.conn()
    conn.execute(
        "INSERT INTO volumes (id,anchor,status) VALUES (?,?,'online')",
        (volume_id, str(anchor)),
    )
    ids = []
    for name, color in (("query.png", "white"), ("candidate.png", "black")):
        path = root / name
        Image.new("RGB", (80, 60), color).save(path)
        image_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
            "VALUES (?,?,?,?,?,'ok')",
            (image_id, volume_id, f"collection/{name}", name, ".png"),
        )
        ids.append(image_id)
    return CatalogService(db, cfg), ids, root


def _store_vector(service, image_id, vector):
    from core import embeddings, fingerprints
    path = service.image_file(image_id)
    source_sha = fingerprints.sha256_file(path)
    service.db.conn().execute(
        "INSERT INTO image_embeddings "
        "(id,image_id,model_id,model_revision,backend,vector_dim,vector_dtype,"
        "vector_data,normalized,preprocess_version,prompt_version,source_sha256,stale) "
        "VALUES (?,?,?,?,?,?, 'float32', ?,1,?,?,?,0)",
        (uuid.uuid4().hex, image_id, service.cfg.embedding_model_id,
         service.cfg.embedding_model_revision, service.cfg.embedding_backend,
         service.cfg.embedding_dimension, np.asarray(vector, dtype="<f4").tobytes(),
         embeddings.IMAGE_PREPROCESS_VERSION, embeddings.IMAGE_PROMPT_VERSION, source_sha),
    )


def test_catalog_image_similarity_reuses_vector_and_excludes_query(tmp_path, monkeypatch):
    service, ids, _ = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    candidate = query.copy()
    _store_vector(service, ids[0], query)
    _store_vector(service, ids[1], candidate)

    def no_server(*args, **kwargs):
        raise AssertionError("catalog image search must not call embedding server")
    monkeypatch.setattr(EmbeddingClient, "embed_image", no_server)
    monkeypatch.setattr(EmbeddingClient, "embed_query", no_server)

    result = service.search_similar_image(ids[0], limit=10)
    assert result["query_source"] == "catalog"
    assert result["query_image_id"] == ids[0]
    assert [item["image_id"] for item in result["items"]] == [ids[1]]
    assert result["items"][0]["score"] == 1.0


def test_uploaded_image_similarity_embeds_once_and_does_not_persist_upload(tmp_path, monkeypatch):
    service, ids, _ = _catalog(tmp_path)
    candidate = np.zeros(768, dtype=np.float32)
    candidate[0] = 1.0
    _store_vector(service, ids[1], candidate)
    calls = []

    def fake_embed(self, data):
        calls.append(data)
        vector = np.zeros(768, dtype=np.float32)
        vector[0] = 1.0
        return vector

    monkeypatch.setattr(EmbeddingClient, "embed_image_bytes", fake_embed)
    buffer = BytesIO()
    Image.new("RGB", (20, 10), "white").save(buffer, format="PNG")
    uploaded = buffer.getvalue()

    result = service.search_similar_image_bytes(uploaded, limit=10)
    assert result["query_source"] == "upload"
    assert [item["image_id"] for item in result["items"]] == [ids[1]]
    assert len(calls) == 1
    assert calls[0] == uploaded
    assert service.db.conn().execute(
        "SELECT COUNT(*) AS n FROM image_embeddings"
    ).fetchone()["n"] == 1



def test_image_similarity_api_accepts_raw_image_body(client, monkeypatch):
    captured = {}

    def fake_search(data, limit=24):
        captured["data"] = data
        captured["limit"] = limit
        return {"total": 0, "items": [], "query_source": "upload"}

    monkeypatch.setattr(
        client.app.state.catalog, "search_similar_image_bytes", fake_search
    )
    response = client.post(
        "/api/semantic/by-image?limit=12",
        content=b"fake-image-bytes",
        headers={"content-type": "image/png"},
    )
    assert response.status_code == 200
    assert response.json()["query_source"] == "upload"
    assert captured == {"data": b"fake-image-bytes", "limit": 12}


def test_image_similarity_api_rejects_non_image_content_type(client):
    response = client.post(
        "/api/semantic/by-image",
        content=b"not-an-image",
        headers={"content-type": "text/plain"},
    )
    assert response.status_code == 400
    assert "image/*" in response.json()["message"]


def test_image_similarity_api_validates_limit(client):
    response = client.post(
        "/api/semantic/by-image?limit=201",
        content=b"fake",
        headers={"content-type": "image/png"},
    )
    assert response.status_code == 422


def test_image_similarity_api_offloads_blocking_search(client, monkeypatch):
    captured = {}

    async def fake_threadpool(func, *args, **kwargs):
        captured["func"] = func
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"query_source": "upload", "items": [], "total": 0}

    monkeypatch.setattr("api.routes_embeddings.run_in_threadpool", fake_threadpool)
    response = client.post(
        "/api/semantic/by-image",
        content=b"fake-image",
        headers={"content-type": "image/png"},
    )
    assert response.status_code == 200
    assert captured["func"].__self__ is client.app.state.catalog
    assert captured["func"].__func__ is CatalogService.search_similar_image_bytes
    assert captured["args"] == (b"fake-image",)
    assert captured["kwargs"] == {"limit": 24}
