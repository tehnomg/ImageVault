import uuid

from PIL import Image

from config import Config
from core import ocr
from core.ocr import OCRResult
from database.db import Database
from services.catalog import CatalogService


class FakeContext:
    def checkpoint(self):
        return None

    def progress(self, value, message=None):
        return None


def test_selected_image_ocr_job_indexes_text_exports_and_reuses_cached_result(tmp_path, monkeypatch):
    anchor = tmp_path / "volume"
    root = anchor / "collection"
    root.mkdir(parents=True)
    source = root / "screen.png"
    Image.new("RGB", (160, 90), "white").save(source)

    cfg = Config(data_dir=tmp_path / "data")
    for path in (cfg.data_dir, cfg.thumbs_dir, cfg.logs_dir, cfg.backups_dir):
        path.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    db.init()

    volume_id, root_id, image_id = (uuid.uuid4().hex for _ in range(3))
    conn = db.conn()
    conn.execute(
        "INSERT INTO volumes (id,anchor,status) VALUES (?,?,'online')",
        (volume_id, str(anchor)),
    )
    conn.execute(
        "INSERT INTO roots (id,volume_id,relative_path) VALUES (?,?,?)",
        (root_id, volume_id, "collection"),
    )
    conn.execute(
        "INSERT INTO images (id,volume_id,relative_path,filename,extension,scan_status) "
        "VALUES (?,?,?,?,?,'ok')",
        (image_id, volume_id, "collection/screen.png", "screen.png", ".png"),
    )

    monkeypatch.setattr(
        ocr, "tesseract_info",
        lambda command, languages: {
            "executable": "tesseract-test", "version": "tesseract v5.test",
            "languages": ["rus", "eng"],
        },
    )
    calls = []

    def fake_recognize(path, **kwargs):
        calls.append(path)
        return OCRResult("Strata connection failed", 0.93, 3)

    monkeypatch.setattr(ocr, "recognize_image", fake_recognize)

    service = CatalogService(db, cfg)
    job_id = service.request_ocr_images([image_id, image_id])
    assert job_id
    first = service.run_ocr_images(
        {"image_ids": [image_id], "languages": "rus+eng"}, FakeContext()
    )
    assert first["processed"] == 1
    assert first["characters"] == len("Strata connection failed")
    assert len(calls) == 1

    results = service.search_ocr("Strata connection")
    assert results["total"] == 1
    assert results["items"][0]["image_id"] == image_id
    assert results["items"][0]["source_verified"] is True

    exported = service.export_ocr_text([image_id])
    assert "screen.png" in exported
    assert "Strata connection failed" in exported
    assert "verified" in exported

    second = service.run_ocr_images(
        {"image_ids": [image_id], "languages": "rus+eng"}, FakeContext()
    )
    assert second["unchanged"] == 1
    assert len(calls) == 1

    Image.new("RGB", (160, 90), "black").save(source)
    stale = service.search_ocr("Strata")
    assert stale["total"] == 0
    assert conn.execute(
        "SELECT stale FROM image_ocr WHERE image_id=?", (image_id,)
    ).fetchone()["stale"] == 1


def test_ocr_status_route_reports_missing_optional_engine(client, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ocr.OCRUnavailableError("Tesseract missing")

    monkeypatch.setattr("api.routes_ocr.ocr.tesseract_info", unavailable)
    response = client.get("/api/ocr/status")
    assert response.status_code == 200
    assert response.json() == {"available": False, "error": "Tesseract missing"}
