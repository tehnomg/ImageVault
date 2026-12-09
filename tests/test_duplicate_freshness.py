import uuid

from PIL import Image

from config import Config
from core.fingerprints import compute_fingerprint, store_fingerprint
from database.db import Database
from services.catalog import CatalogService


def _setup(tmp_path):
    anchor = tmp_path / "volume"
    root = anchor / "collection"
    root.mkdir(parents=True)
    data = tmp_path / "data"
    for folder in (data, data / "thumbnails", data / "logs", data / "backups"):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = Config(data_dir=data)
    db = Database(cfg.db_path)
    db.init()
    volume_id = uuid.uuid4().hex
    conn = db.conn()
    conn.execute(
        "INSERT INTO volumes (id, anchor, status) VALUES (?, ?, 'online')",
        (volume_id, str(anchor)),
    )
    return cfg, db, volume_id, root


def test_candidate_search_rejects_stale_source_hashes(tmp_path):
    cfg, db, volume_id, root = _setup(tmp_path)
    source = Image.new("RGB", (160, 120), "white")
    for x in range(20, 120):
        for y in range(15, 90):
            source.putpixel((x, y), (25, 90, 170))
    first_path = root / "first.png"
    second_path = root / "second.jpg"
    source.save(first_path, "PNG")
    source.save(second_path, "JPEG", quality=78)

    ids = [uuid.uuid4().hex, uuid.uuid4().hex]
    conn = db.conn()
    for iid, filename in zip(ids, ("first.png", "second.jpg")):
        conn.execute(
            "INSERT INTO images "
            "(id, volume_id, relative_path, filename, extension, scan_status) "
            "VALUES (?, ?, ?, ?, ?, 'ok')",
            (iid, volume_id, "collection/" + filename, filename,
             "." + filename.rsplit(".", 1)[1]),
        )
        with db.tx() as tx:
            store_fingerprint(tx, iid, compute_fingerprint(root / filename))

    service = CatalogService(db, cfg)
    initial = service.duplicate_candidates()
    assert len(initial["visual_candidates"]) == 1

    Image.new("RGB", (160, 120), "black").save(second_path, "JPEG", quality=78)
    refreshed = service.duplicate_candidates()
    assert refreshed["visual_candidates"] == []
    assert ids[1] in refreshed["stale_images"]
    # The GET candidate search only detects staleness: the stale fingerprint
    # row survives the read and is cleaned up later by the scan, fingerprint
    # or duplicate-confirmation job, never by the read itself.
    assert conn.execute(
        "SELECT COUNT(*) FROM fingerprints WHERE image_id=?", (ids[1],)
    ).fetchone()[0] == 1
