import uuid

from PIL import Image, ImageDraw

from config import Config
from core.fingerprints import compute_fingerprint, store_fingerprint
from database.db import Database
from services.catalog import CatalogService


class FakeContext:
    def checkpoint(self):
        return None

    def progress(self, value, message=None):
        return None


def _pattern():
    image = Image.new("RGB", (320, 240), "white")
    draw = ImageDraw.Draw(image)
    for x in range(12, 300, 24):
        for y in range(12, 220, 24):
            draw.rectangle((x, y, x + 10, y + 10),
                           fill=((x * 3) % 255, (y * 5) % 255, (x + y) % 255))
    draw.ellipse((70, 50, 250, 190), outline="black", width=5)
    return image


def test_root_confirmation_job_persists_pairwise_result_and_reuses_it(tmp_path):
    anchor = tmp_path / "volume"
    root = anchor / "collection"
    root.mkdir(parents=True)
    data = tmp_path / "data"
    for folder in (data, data / "thumbnails", data / "logs", data / "backups"):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = Config(data_dir=data)
    db = Database(cfg.db_path)
    db.init()

    volume_id, root_id = uuid.uuid4().hex, uuid.uuid4().hex
    conn = db.conn()
    conn.execute("INSERT INTO volumes (id,anchor,status) VALUES (?,?,'online')",
                 (volume_id, str(anchor)))
    conn.execute("INSERT INTO roots (id,volume_id,relative_path) VALUES (?,?,?)",
                 (root_id, volume_id, "collection"))

    original = _pattern()
    original.save(root / "original.png")
    original.save(root / "reencoded.jpg", quality=86)
    ids = sorted([uuid.uuid4().hex, uuid.uuid4().hex])
    for iid, filename in zip(ids, ("original.png", "reencoded.jpg")):
        conn.execute(
            "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
            "VALUES (?,?,?,?,?,'ok')",
            (iid, volume_id, "collection/" + filename, filename,
             "." + filename.rsplit(".", 1)[1]),
        )
        with db.tx() as tx:
            store_fingerprint(tx, iid, compute_fingerprint(root / filename))

    service = CatalogService(db, cfg)
    candidates = service.duplicate_candidates()
    assert len(candidates["visual_candidates"]) == 1

    first = service.run_duplicate_confirmation_root({"root_id": root_id}, FakeContext())
    assert first["confirmed"] == 1
    stored = conn.execute("SELECT * FROM duplicate_confirmations").fetchone()
    assert stored["outcome"] == "confirmed"
    assert stored["left_image_id"] == ids[0]
    assert stored["right_image_id"] == ids[1]

    visible = service.duplicate_candidates()["visual_candidates"][0]
    assert visible["confirmed"] is True
    assert visible["confirmation"]["outcome"] == "confirmed"

    second = service.run_duplicate_confirmation_root({"root_id": root_id}, FakeContext())
    assert second["unchanged"] == 1
    assert conn.execute("SELECT COUNT(*) FROM duplicate_confirmations").fetchone()[0] == 1
