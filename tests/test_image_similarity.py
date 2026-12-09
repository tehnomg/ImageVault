import uuid
from io import BytesIO
from types import SimpleNamespace

import numpy as np
from PIL import Image

from config import Config
from core.embeddings import EmbeddingClient
from database.db import Database
from services.catalog import CatalogService
from core import fingerprints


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


def _store_vector(service, image_id, vector, dtype="float32"):
    from core import embeddings, fingerprints
    path = service.image_file(image_id)
    source_sha = fingerprints.sha256_file(path)
    numpy_dtype = "<f4" if dtype == "float32" else "<f2"
    service.db.conn().execute(
        "INSERT INTO image_embeddings "
        "(id,image_id,model_id,model_revision,backend,vector_dim,vector_dtype,"
        "vector_data,normalized,preprocess_version,prompt_version,source_sha256,stale) "
        "VALUES (?,?,?,?,?,?,?,?,1,?,?,?,0)",
        (uuid.uuid4().hex, image_id, service.cfg.embedding_model_id,
         service.cfg.embedding_model_revision, service.cfg.embedding_backend,
         service.cfg.embedding_dimension, dtype, np.asarray(vector, dtype=numpy_dtype).tobytes(),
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



def test_float16_vectors_are_promoted_before_norm(tmp_path):
    service, ids, _ = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    candidate = np.full(768, 0.1, dtype=np.float16)
    candidate[0] = 1.0
    _store_vector(service, ids[0], query)
    _store_vector(service, ids[1], candidate, dtype="float16")

    result = service.search_similar_image(ids[0], limit=10)
    expected = float(
        np.asarray(candidate, dtype=np.float32)[0]
        / np.linalg.norm(np.asarray(candidate, dtype=np.float32))
    )
    assert len(result["items"]) == 1
    assert np.isclose(result["items"][0]["score"], expected, rtol=0, atol=1e-7)


def test_search_marks_stale_analysis_without_deleting_fingerprint_or_membership(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[0], query)
    _store_vector(service, ids[1], query)

    candidate_path = root / "candidate.png"
    Image.new("RGB", (80, 60), "red").save(candidate_path)

    conn = service.db.conn()
    conn.execute(
        "INSERT INTO fingerprints (image_id,sha256) VALUES (?,?)",
        (ids[1], "previous-source-hash"),
    )
    group_id = uuid.uuid4().hex
    conn.execute("INSERT INTO duplicate_groups (id,kind) VALUES (?, 'byte')", (group_id,))
    conn.execute(
        "INSERT INTO duplicate_members (group_id,image_id) VALUES (?,?)",
        (group_id, ids[1]),
    )

    result = service.search_similar_image(ids[0], limit=10)
    assert result["items"] == []
    assert conn.execute(
        "SELECT 1 FROM fingerprints WHERE image_id=?", (ids[1],)
    ).fetchone()
    assert conn.execute(
        "SELECT 1 FROM duplicate_members WHERE group_id=? AND image_id=?",
        (group_id, ids[1]),
    ).fetchone()
    assert conn.execute(
        "SELECT stale FROM image_embeddings WHERE image_id=?", (ids[1],)
    ).fetchone()["stale"] == 1


def test_search_reports_when_verification_window_truncates_results(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[0], query)

    conn = service.db.conn()
    volume_id = conn.execute(
        "SELECT volume_id FROM images WHERE id=?", (ids[0],)
    ).fetchone()["volume_id"]
    for index in range(4):
        name = f"stale-{index}.png"
        path = root / name
        Image.new("RGB", (80, 60), "white").save(path)
        image_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
            "VALUES (?,?,?,?,?,'ok')",
            (image_id, volume_id, f"collection/{name}", name, ".png"),
        )
        _store_vector(service, image_id, query)
        Image.new("RGB", (80, 60), "red").save(path)

    low_score = query.copy()
    low_score[0] = 0.5
    low_score[1] = np.sqrt(0.75)
    _store_vector(service, ids[1], low_score)

    result = service._search_embedding_vector(query, limit=1, exclude_image_id=ids[0])
    assert result["items"] == []
    assert result["candidate_vectors"] == 5
    assert result["candidate_window"] == 4
    assert result["sources_checked"] == 4
    assert result["verification_window_exhausted"] is True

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


def test_similarity_ties_are_ordered_by_image_id(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    candidate_ids = []
    conn = service.db.conn()
    volume_id = conn.execute(
        "SELECT volume_id FROM images WHERE id=?", (ids[0],)
    ).fetchone()["volume_id"]
    for index in range(6):
        name = f"tie-{index}.png"
        Image.new("RGB", (80, 60), "black").save(root / name)
        image_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
            "VALUES (?,?,?,?,?,'ok')",
            (image_id, volume_id, f"collection/{name}", name, ".png"),
        )
        _store_vector(service, image_id, query)
        candidate_ids.append(image_id)

    result = service._search_embedding_vector(
        query, limit=1, exclude_image_id=ids[0]
    )
    assert result["items"][0]["image_id"] == min(candidate_ids)


def test_verification_window_reports_capacity_and_actual_checks(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[1], query)

    result = service._search_embedding_vector(
        query, limit=1, exclude_image_id=ids[0]
    )
    assert result["candidate_window"] == 1
    assert result["sources_checked"] == 1
    assert result["verification_window_exhausted"] is False


def test_fingerprint_job_restores_matching_embedding_after_temporary_volume_loss(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[0], query)
    _store_vector(service, ids[1], query)

    conn = service.db.conn()
    candidate_path = root / "candidate.png"
    original_bytes = candidate_path.read_bytes()
    fingerprint = fingerprints.compute_fingerprint(candidate_path)
    fingerprints.store_fingerprint(conn, ids[1], fingerprint)
    volume_id = conn.execute(
        "SELECT volume_id FROM images WHERE id=?", (ids[1],)
    ).fetchone()["volume_id"]
    root_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO roots (id,volume_id,relative_path) VALUES (?,?,?)",
        (root_id, volume_id, "collection"),
    )

    candidate_path.unlink()
    # Simulate a stale embedding left by an earlier version/search path. The
    # fingerprint job must still be able to restore it after the volume returns.
    conn.execute(
        "UPDATE image_embeddings SET stale=1 WHERE image_id=?", (ids[1],)
    )
    result = service.search_similar_image(ids[0], limit=10)
    assert result["items"] == []

    candidate_path.write_bytes(original_bytes)
    stats = service.run_fingerprint_root(
        {"root_id": root_id},
        SimpleNamespace(checkpoint=lambda: None, progress=lambda *args: None),
    )
    assert stats["unchanged"] == 1
    assert conn.execute(
        "SELECT stale FROM image_embeddings WHERE image_id=?", (ids[1],)
    ).fetchone()["stale"] == 0




def test_unavailable_source_does_not_invalidate_content_derived_data(tmp_path, monkeypatch):
    from pathlib import Path

    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[0], query)
    _store_vector(service, ids[1], query)

    conn = service.db.conn()
    candidate_path = root / "candidate.png"
    source_sha = fingerprints.sha256_file(candidate_path)
    conn.execute(
        "INSERT INTO image_ocr "
        "(id,image_id,engine,text_content,source_sha256) VALUES (?,?,?,?,?)",
        (uuid.uuid4().hex, ids[1], "tesseract", "качели", source_sha),
    )
    left_id, right_id = sorted(ids)
    left_path = service.image_file(left_id)
    right_path = service.image_file(right_id)
    conn.execute(
        "INSERT INTO duplicate_confirmations "
        "(id,left_image_id,right_image_id,left_sha256,right_sha256,outcome,method,"
        "confidence,algorithm_version,stale) VALUES (?,?,?,?,?,'confirmed','manual',"
        "1.0,1,0)",
        (uuid.uuid4().hex, left_id, right_id,
         fingerprints.sha256_file(left_path), fingerprints.sha256_file(right_path)),
    )

    original_is_file = Path.is_file
    def unavailable(self):
        if self == candidate_path:
            return False
        return original_is_file(self)
    monkeypatch.setattr(Path, "is_file", unavailable)

    result = service.search_similar_image(ids[0], limit=10)
    assert result["items"] == []
    assert conn.execute(
        "SELECT stale FROM image_embeddings WHERE image_id=?", (ids[1],)
    ).fetchone()["stale"] == 0
    assert conn.execute(
        "SELECT stale FROM image_ocr WHERE image_id=?", (ids[1],)
    ).fetchone()["stale"] == 0
    assert conn.execute(
        "SELECT stale FROM duplicate_confirmations WHERE left_image_id=? "
        "AND right_image_id=?", (left_id, right_id)
    ).fetchone()["stale"] == 0
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM image_ocr_fts WHERE image_id=?", (ids[1],)
    ).fetchone()["n"] == 1


def test_full_candidate_window_does_not_report_exhaustion(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[1], query)

    conn = service.db.conn()
    volume_id = conn.execute(
        "SELECT volume_id FROM images WHERE id=?", (ids[0],)
    ).fetchone()["volume_id"]
    for index in range(3):
        name = f"valid-{index}.png"
        Image.new("RGB", (80, 60), "black").save(root / name)
        image_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
            "VALUES (?,?,?,?,?,'ok')",
            (image_id, volume_id, f"collection/{name}", name, ".png"),
        )
        _store_vector(service, image_id, query)

    result = service._search_embedding_vector(
        query, limit=1, exclude_image_id=ids[0]
    )
    assert result["candidate_vectors"] == 4
    assert result["candidate_window"] == 4
    # Search stops after collecting the requested page (limit=1).
    assert result["sources_checked"] == 1
    assert result["verification_window_exhausted"] is False



def test_unavailable_candidates_filling_window_report_truncation(tmp_path):
    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[0], query)

    conn = service.db.conn()
    volume_id = conn.execute(
        "SELECT volume_id FROM images WHERE id=?", (ids[0],)
    ).fetchone()["volume_id"]

    # Four lexicographically first candidates are unavailable. A live fifth
    # candidate exists, but falls outside the bounded verification window.
    for index in range(4):
        image_id = f"{index + 1:032x}"
        name = f"unavailable-{index}.png"
        path = root / name
        Image.new("RGB", (80, 60), "black").save(path)
        conn.execute(
            "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
            "VALUES (?,?,?,?,?,'ok')",
            (image_id, volume_id, f"collection/{name}", name, ".png"),
        )
        _store_vector(service, image_id, query)
        path.unlink()

    live_id = "f" * 32
    live_name = "live-outside-window.png"
    Image.new("RGB", (80, 60), "black").save(root / live_name)
    conn.execute(
        "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
        "VALUES (?,?,?,?,?,'ok')",
        (live_id, volume_id, f"collection/{live_name}", live_name, ".png"),
    )
    _store_vector(service, live_id, query)

    result = service._search_embedding_vector(
        query, limit=1, exclude_image_id=ids[0]
    )
    assert result["candidate_vectors"] == 5
    assert result["candidate_window"] == 4
    assert result["sources_checked"] == 4
    assert result["items"] == []
    assert result["verification_window_exhausted"] is True


def test_oserror_while_checking_source_does_not_invalidate_content_data(
    tmp_path, monkeypatch
):
    from pathlib import Path

    service, ids, root = _catalog(tmp_path)
    query = np.zeros(768, dtype=np.float32)
    query[0] = 1.0
    _store_vector(service, ids[0], query)
    _store_vector(service, ids[1], query)

    candidate_path = root / "candidate.png"
    original_is_file = Path.is_file

    def inaccessible(self):
        if self == candidate_path:
            raise PermissionError("simulated temporary access denial")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", inaccessible)
    result = service.search_similar_image(ids[0], limit=10)

    assert result["items"] == []
    assert service.db.conn().execute(
        "SELECT stale FROM image_embeddings WHERE image_id=?", (ids[1],)
    ).fetchone()["stale"] == 0
