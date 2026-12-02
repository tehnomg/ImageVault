import json
import uuid

from config import Config
from core import embeddings
from core.embeddings import EmbeddingClient
from database.db import Database
from database import repository as repo
from services.catalog import CatalogService
from services.scan_pipeline import run_scan_with_auto_embeddings


class FakeContext:
    def checkpoint(self):
        return None

    def progress(self, value, message=None):
        return None


def make_catalog(tmp_path):
    anchor = tmp_path / "volume"
    (anchor / "collection").mkdir(parents=True)
    cfg = Config(data_dir=tmp_path / "data")
    for path in (cfg.data_dir, cfg.thumbs_dir, cfg.logs_dir, cfg.backups_dir):
        path.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    db.init()
    conn = db.conn()
    volume_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO volumes (id,anchor,status) VALUES (?,?,'online')",
        (volume_id, str(anchor)),
    )
    root_id = repo.insert_root(conn, volume_id, "collection")
    return CatalogService(db, cfg), root_id, volume_id


def add_image(conn, volume_id, relative_path, *, current_embedding=False, stale=False, cfg=None):
    image_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
        "VALUES (?,?,?,?,?,'ok')",
        (image_id, volume_id, relative_path, relative_path.rsplit("/", 1)[-1], ".jpg"),
    )
    if current_embedding:
        conn.execute(
            "INSERT INTO image_embeddings "
            "(id,image_id,model_id,model_revision,backend,vector_dim,vector_dtype,"
            "vector_data,normalized,preprocess_version,prompt_version,source_sha256,stale) "
            "VALUES (?,?,?,?,?,768,'float32',?,1,?,?,?,?)",
            (
                uuid.uuid4().hex, image_id, cfg.embedding_model_id,
                cfg.embedding_model_revision, cfg.embedding_backend, bytes(768 * 4),
                embeddings.IMAGE_PREPROCESS_VERSION, embeddings.IMAGE_PROMPT_VERSION,
                "a" * 64, int(stale),
            ),
        )
    return image_id


def test_scan_queues_only_images_missing_current_embedding(tmp_path, monkeypatch):
    catalog, root_id, volume_id = make_catalog(tmp_path)
    conn = catalog.db.conn()
    current_id = add_image(
        conn, volume_id, "collection/current.jpg",
        current_embedding=True, cfg=catalog.cfg,
    )
    stale_id = add_image(
        conn, volume_id, "collection/stale.jpg",
        current_embedding=True, stale=True, cfg=catalog.cfg,
    )
    missing_id = add_image(conn, volume_id, "collection/missing.jpg", cfg=catalog.cfg)
    add_image(conn, volume_id, "outside/outside.jpg", cfg=catalog.cfg)

    monkeypatch.setattr(catalog, "run_scan", lambda payload, ctx: {"files": 3})
    result = run_scan_with_auto_embeddings(
        catalog, {"root_id": root_id}, FakeContext()
    )

    jobs = conn.execute(
        "SELECT kind,payload_json FROM jobs ORDER BY created_at,id"
    ).fetchall()
    assert result["files"] == 3
    assert result["embedding_queued"] == 2
    assert result["embedding_jobs"] == 1
    assert len(jobs) == 1 and jobs[0]["kind"] == "embedding_images"
    queued = json.loads(jobs[0]["payload_json"])["image_ids"]
    assert set(queued) == {stale_id, missing_id}
    assert current_id not in queued


def test_scan_does_not_queue_when_all_images_are_current(tmp_path, monkeypatch):
    catalog, root_id, volume_id = make_catalog(tmp_path)
    add_image(
        catalog.db.conn(), volume_id, "collection/current.jpg",
        current_embedding=True, cfg=catalog.cfg,
    )
    monkeypatch.setattr(catalog, "run_scan", lambda payload, ctx: {"files": 1})

    result = run_scan_with_auto_embeddings(
        catalog, {"root_id": root_id}, FakeContext()
    )

    assert result["embedding_queued"] == 0
    assert result["embedding_jobs"] == 0
    assert catalog.db.conn().execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_scan_splits_large_embedding_backlog_into_bounded_jobs(tmp_path, monkeypatch):
    catalog, root_id, volume_id = make_catalog(tmp_path)
    conn = catalog.db.conn()
    for index in range(501):
        add_image(conn, volume_id, f"collection/{index:04}.jpg", cfg=catalog.cfg)
    monkeypatch.setattr(catalog, "run_scan", lambda payload, ctx: {"files": 501})

    result = run_scan_with_auto_embeddings(
        catalog, {"root_id": root_id}, FakeContext()
    )

    payloads = [
        json.loads(row["payload_json"])["image_ids"]
        for row in conn.execute("SELECT payload_json FROM jobs")
    ]
    assert result["embedding_queued"] == 501
    assert result["embedding_jobs"] == 2
    assert sorted(map(len, payloads)) == [1, 500]
