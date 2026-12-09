import uuid

from PIL import Image

from config import Config
from core.fingerprints import sha256_file
from database.db import Database
from services.catalog import CatalogService


class FakeContext:
    def __init__(self):
        self.progress_values = []

    def checkpoint(self):
        return None

    def progress(self, value, message=None):
        self.progress_values.append((value, message))


def test_fingerprint_root_job_is_incremental_and_updates_changed_source(tmp_path):
    anchor = tmp_path / "volume"
    root_dir = anchor / "collection"
    root_dir.mkdir(parents=True)
    source = root_dir / "sample.png"
    Image.new("RGB", (64, 48), "red").save(source)

    data_dir = tmp_path / "data"
    for folder in (data_dir, data_dir / "thumbnails", data_dir / "logs", data_dir / "backups"):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = Config(data_dir=data_dir)
    db = Database(cfg.db_path)
    db.init()

    volume_id, root_id, image_id = (uuid.uuid4().hex for _ in range(3))
    conn = db.conn()
    conn.execute(
        "INSERT INTO volumes (id, anchor, status) VALUES (?, ?, 'online')",
        (volume_id, str(anchor)),
    )
    conn.execute(
        "INSERT INTO roots (id, volume_id, relative_path) VALUES (?, ?, ?)",
        (root_id, volume_id, "collection"),
    )
    conn.execute(
        "INSERT INTO images "
        "(id, volume_id, relative_path, filename, extension, scan_status) "
        "VALUES (?, ?, ?, ?, ?, 'ok')",
        (image_id, volume_id, "collection/sample.png", "sample.png", ".png"),
    )

    service = CatalogService(db, cfg)
    first = service.run_fingerprint_root({"root_id": root_id}, FakeContext())
    assert first == {"total": 1, "computed": 1, "unchanged": 0, "failed": 0}
    original_hash = conn.execute(
        "SELECT sha256 FROM fingerprints WHERE image_id=?", (image_id,)
    ).fetchone()["sha256"]
    assert original_hash == sha256_file(source)

    second = service.run_fingerprint_root({"root_id": root_id}, FakeContext())
    assert second == {"total": 1, "computed": 0, "unchanged": 1, "failed": 0}

    Image.new("RGB", (64, 48), "blue").save(source)
    third = service.run_fingerprint_root({"root_id": root_id}, FakeContext())
    assert third == {"total": 1, "computed": 1, "unchanged": 0, "failed": 0}
    updated_hash = conn.execute(
        "SELECT sha256 FROM fingerprints WHERE image_id=?", (image_id,)
    ).fetchone()["sha256"]
    assert updated_hash != original_hash
