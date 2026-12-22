"""C3a: video discovery/registration in scan_root.

All fixtures are fake byte files in temporary directories; no real media is
decoded, no ffprobe is run and no user library is touched.
"""
import json, os

import pytest
import core.scanner as scanner_mod
import core.video_probe as video_probe_mod
import core.video_poster as video_poster_mod
from tests.util import register_and_scan, rescan

SUPPORTED = [".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi"]


@pytest.fixture(autouse=True)
def _disable_video_jobs(monkeypatch):
    """C3a-тесты проверяют только обнаружение; FFprobe-индексация и генерация
    постеров покрыты отдельно в test_video_probe.py / test_video_poster.py.
    Здесь фиктивные байты не должны доходить до реального ffmpeg: обработчики
    задач нейтрализованы."""
    monkeypatch.setattr(
        video_probe_mod, "probe_root",
        lambda *a, **kw: {"total": 0, "probed": 0, "failed": 0,
                          "unavailable": 0, "skipped_stale": 0, "errors": []})
    monkeypatch.setattr(
        video_poster_mod, "poster_root",
        lambda *a, **kw: {"total": 0, "ready": 0, "failed": 0,
                          "unavailable": 0, "skipped_stale": 0, "errors": []})


def _make_library(root):
    """Create a hermetic library with all six supported extensions plus
    rejected ones (.3gp and unknown)."""
    root.mkdir(parents=True, exist_ok=True)
    for i, ext in enumerate(SUPPORTED):
        (root / f"clip{i}{ext}").write_bytes(b"fake-video-bytes" * (i + 1))
    (root / "phone.3gp").write_bytes(b"fake-3gp")
    (root / "notes.txt").write_bytes(b"plain text")
    return root


def _videos(client):
    return {r["relative_path"]: dict(r) for r in
            client.app.state.db.conn().execute("SELECT * FROM videos")}


def _video(client, rel):
    return client.app.state.db.conn().execute(
        "SELECT * FROM videos WHERE filename=?", (rel,)).fetchone()


def _last_scan_stats(client):
    row = client.app.state.db.conn().execute(
        "SELECT result_json FROM jobs WHERE kind='scan_root' "
        "ORDER BY created_at DESC, id DESC LIMIT 1").fetchone()
    assert row is not None
    return json.loads(row["result_json"])


def test_all_supported_extensions_registered(client, tmp_path):
    lib = _make_library(tmp_path / "library")
    vid, _ = register_and_scan(client, lib)
    rows = _videos(client)
    assert len(rows) == 6
    assert {r["extension"] for r in rows.values()} == set(SUPPORTED)
    # Unsupported extensions must never enter the videos catalog.
    assert "phone.3gp" not in rows
    assert "notes.txt" not in rows
    # Every registered row starts with untouched processing statuses.
    for r in rows.values():
        assert r["index_status"] == "pending"
        assert r["ffprobe_status"] == "pending"
        assert r["poster_status"] == "pending"
        assert r["file_size"] > 0
        assert r["volume_id"] == vid
    stats = _last_scan_stats(client)
    assert stats["videos"] == 6
    assert stats["videos_new"] == 6
    assert stats["videos_changed"] == 0
    assert stats["videos_missing"] == 0
    assert stats["missing_check"] == "complete"


def test_rescan_is_idempotent_and_preserves_statuses(client, tmp_path):
    lib = _make_library(tmp_path / "library")
    vid, _ = register_and_scan(client, lib)
    # Simulate work already done by later stages (C3b/C3c).
    client.app.state.db.conn().execute(
        "UPDATE videos SET index_status='indexed', ffprobe_status='ok', "
        "poster_status='ready', duration_s=12.5 WHERE filename='clip0.mp4'")
    db = client.app.state.db
    jobs_before = db.conn().execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"]
    rescan(client, vid)
    jobs_after = db.conn().execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"]
    # No images in the tree: the only new job is the scan itself.
    assert jobs_after == jobs_before + 1
    stats = _last_scan_stats(client)
    assert stats["videos_new"] == 0
    assert stats["videos_changed"] == 0
    assert stats["videos_missing"] == 0
    row = _video(client, "clip0.mp4")
    assert (row["index_status"], row["ffprobe_status"], row["poster_status"]) == \
        ("indexed", "ok", "ready")
    assert row["duration_s"] == 12.5


def test_changed_file_requeues_for_indexing(client, tmp_path):
    lib = _make_library(tmp_path / "library")
    vid, _ = register_and_scan(client, lib)
    client.app.state.db.conn().execute(
        "UPDATE videos SET index_status='indexed', ffprobe_status='ok', "
        "poster_status='ready' WHERE filename='clip1.m4v'")
    (lib / "clip1.m4v").write_bytes(b"different-and-longer-bytes")
    rescan(client, vid)
    stats = _last_scan_stats(client)
    assert stats["videos_new"] == 0
    assert stats["videos_changed"] == 1
    row = _video(client, "clip1.m4v")
    assert row["index_status"] == "pending"
    assert row["ffprobe_status"] == "pending"
    assert row["poster_status"] == "stale"


def test_deleted_file_marked_missing_after_complete_walk(client, tmp_path):
    lib = _make_library(tmp_path / "library")
    vid, _ = register_and_scan(client, lib)
    (lib / "clip2.mov").unlink()
    rescan(client, vid)
    stats = _last_scan_stats(client)
    assert stats["missing_check"] == "complete"
    assert stats["videos_missing"] == 1
    assert _video(client, "clip2.mov")["index_status"] == "missing"
    # The remaining five files stay untouched.
    others = [r for p, r in _videos(client).items()
              if os.path.basename(p) != "clip2.mov"]
    assert len(others) == 5
    assert all(r["index_status"] == "pending" for r in others)


def test_incomplete_walk_protects_videos_from_missing(client, tmp_path, monkeypatch):
    lib = _make_library(tmp_path / "library")
    sub = lib / "sub"
    sub.mkdir()
    (sub / "deep.mkv").write_bytes(b"fake-deep-video")
    vid, _ = register_and_scan(client, lib)
    (lib / "clip3.mkv").unlink()
    real = os.scandir
    def fake(p):
        if os.path.normcase(str(p)) == os.path.normcase(str(sub)):
            raise PermissionError("denied")
        return real(p)
    monkeypatch.setattr(scanner_mod.os, "scandir", fake)
    jid = rescan(client, vid)
    stats = _last_scan_stats(client)
    assert stats["missing_check"] == "skipped_incomplete_walk"
    assert stats["videos_missing"] == 0
    # A temporarily unavailable directory must never delete catalog rows.
    assert _video(client, "clip3.mkv")["index_status"] == "pending"
    job = client.get(f"/api/jobs/{jid}").json()
    assert job["status"] == "completed"


def test_reappeared_missing_file_is_requeued(client, tmp_path):
    lib = _make_library(tmp_path / "library")
    vid, _ = register_and_scan(client, lib)
    (lib / "clip4.webm").unlink()
    rescan(client, vid)
    assert _video(client, "clip4.webm")["index_status"] == "missing"
    # The file comes back with identical bytes (same size/mtime as before).
    (lib / "clip4.webm").write_bytes(b"fake-video-bytes" * 5)
    rescan(client, vid)
    stats = _last_scan_stats(client)
    assert stats["videos_missing"] == 0
    assert stats["videos_changed"] == 1
    assert _video(client, "clip4.webm")["index_status"] == "pending"


def test_mixed_image_and_video_single_walk(client, tmp_path):
    from PIL import Image
    from tests.make_test_data import build_sample_tree
    lib = build_sample_tree(tmp_path / "library")
    _make_library(lib)
    vid, _ = register_and_scan(client, lib)
    images = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM images WHERE scan_status!='missing'").fetchone()["n"]
    videos = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM videos").fetchone()["n"]
    assert images >= 12  # sample tree images are still discovered
    assert videos == 6
    # Videos never leak into the images catalog.
    leaked = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM images WHERE extension IN "
        "('.mp4','.m4v','.mov','.mkv','.webm','.avi')").fetchone()["n"]
    assert leaked == 0
    stats = _last_scan_stats(client)
    assert stats["files"] >= 12 and stats["videos"] == 6


def test_insert_video_helper_is_key_order_safe(client):
    """insert_video must map values to the right columns for any key order."""
    from database import repository as repo
    conn = client.app.state.db.conn()
    repo.insert_volume(conn, {"id": "vol-order-test", "anchor": "C:/", "label": "t"})
    wanted_id = "v" + "0" * 31
    vid = repo.insert_video(conn, {
        "volume_id": "vol-order-test",
        "relative_path": "lib/clip.mp4",
        "filename": "clip.mp4",
        "extension": ".mp4",
        "file_size": 123,
        "id": wanted_id,  # deliberately NOT the first key
    })
    assert vid == wanted_id
    row = conn.execute("SELECT * FROM videos WHERE id=?", (wanted_id,)).fetchone()
    assert row is not None
    assert row["volume_id"] == "vol-order-test"
    assert row["relative_path"] == "lib/clip.mp4"
    assert row["filename"] == "clip.mp4"
    assert row["extension"] == ".mp4"
    assert row["file_size"] == 123
