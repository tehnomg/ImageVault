"""C3b: FFprobe video indexing (hermetic).

FFprobe and the runtime check are monkeypatched everywhere: no real
ffprobe run, no dependency on the installed runtime, no user libraries.
"""
import json, threading, time
from pathlib import Path

import pytest
import core.ffmpeg_runtime as rt
from core.ffmpeg_runtime import LaunchError, RuntimeAbsentError
import core.video_poster as video_poster_mod
from tests.util import register_and_scan, rescan, wait_idle


@pytest.fixture(autouse=True)
def _disable_poster_handler(monkeypatch):
    """C3b-тесты проверяют FFprobe-индексацию; генерация постеров (C3c)
    покрыта в test_video_poster.py. Фиктивные байты не должны доходить
    до реального ffmpeg: обработчик задачи нейтрализован."""
    monkeypatch.setattr(
        video_poster_mod, "poster_root",
        lambda *a, **kw: {"total": 0, "ready": 0, "failed": 0,
                          "unavailable": 0, "skipped_stale": 0, "errors": []})

CANNED = {
    "streams": [
        {"index": 0, "codec_type": "video", "codec_name": "h264",
         "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001",
         "bit_rate": "5000000"},
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2,
         "sample_rate": "48000", "bit_rate": "128000",
         "tags": {"language": "rus"}},
        {"index": 2, "codec_type": "audio", "codec_name": "opus", "channels": 1,
         "sample_rate": "48000", "bit_rate": "64000",
         "tags": {"language": "eng"}},
    ],
    "format": {"duration": "12.500000", "bit_rate": "5128000"},
}


def _library(tmp_path, names):
    root = tmp_path / "library"
    root.mkdir(parents=True, exist_ok=True)
    for n in names:
        (root / n).write_bytes(b"fake-video-bytes" * 100)
    return root


def _video(client, filename):
    return client.app.state.db.conn().execute(
        "SELECT * FROM videos WHERE filename=?", (filename,)).fetchone()


def _probe_stats(client):
    row = client.app.state.db.conn().execute(
        "SELECT status, result_json, error FROM jobs WHERE kind='video_probe_root' "
        "ORDER BY created_at DESC, id DESC LIMIT 1").fetchone()
    assert row is not None
    return row, (json.loads(row["result_json"]) if row["result_json"] else None)


def _patch_runtime_ok(monkeypatch):
    monkeypatch.setattr(rt, "require_ok", lambda **kw: None)


def _patch_probe(monkeypatch, data=None, error_for=None, delay=0.0,
                 side_effect=None, calls=None):
    data = data if data is not None else CANNED

    def fake(media_path, *, timeout=None, runtime_dir=None):
        name = str(media_path)
        if calls is not None:
            calls.append(name)
        if delay:
            time.sleep(delay)
        if side_effect is not None:
            side_effect(media_path)
        if error_for is not None and error_for in name:
            raise LaunchError(f"ffprobe: код возврата 1; {name}: Invalid data")
        return data

    monkeypatch.setattr(rt, "ffprobe_json", fake)


# --- pure mapping ---------------------------------------------------------

def test_parse_maps_all_fields():
    from core.video_probe import parse_probe_result
    r = parse_probe_result(CANNED)
    assert r["duration_s"] == 12.5
    assert (r["width"], r["height"]) == (1920, 1080)
    assert abs(r["fps"] - 30000 / 1001) < 1e-9
    assert r["video_codec"] == "h264"
    assert r["audio_codec"] == "aac"
    assert r["bitrate"] == 5128000
    streams = json.loads(r["audio_streams_json"])
    assert len(streams) == 2
    assert streams[0]["codec"] == "aac" and streams[0]["language"] == "rus"
    assert streams[1]["codec"] == "opus" and streams[1]["language"] == "eng"


def test_parse_no_audio_and_bitrate_fallback():
    from core.video_probe import parse_probe_result
    r = parse_probe_result({"streams": [
        {"index": 0, "codec_type": "video", "codec_name": "vp9",
         "width": 640, "height": 360, "avg_frame_rate": "25/1",
         "bit_rate": "900000"}],
        "format": {"duration": "3.0"}})
    assert r["audio_codec"] is None
    assert r["audio_streams_json"] == "[]"
    assert r["bitrate"] == 900000  # fallback to the video stream
    assert r["fps"] == 25.0


def test_parse_bad_and_missing_values_are_null_not_errors():
    from core.video_probe import parse_probe_result
    r = parse_probe_result({"streams": [
        {"index": 0, "codec_type": "video", "codec_name": "av1",
         "avg_frame_rate": "0/0", "r_frame_rate": "N/A"}],
        "format": {"duration": "N/A", "bit_rate": "N/A"}})
    assert r["fps"] is None
    assert r["duration_s"] is None
    assert r["bitrate"] is None
    assert r["width"] is None and r["height"] is None


# --- end-to-end with a patched runtime ------------------------------------

def test_probe_success_writes_only_probe_fields(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_runtime_ok(monkeypatch)
    _patch_probe(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    assert row["ffprobe_status"] == "ok"
    assert row["duration_s"] == 12.5
    assert (row["width"], row["height"]) == (1920, 1080)
    assert abs(row["fps"] - 30000 / 1001) < 1e-9
    assert row["video_codec"] == "h264" and row["audio_codec"] == "aac"
    # index_status/poster_status belong to later stages: a successful probe
    # must not touch them. Reset the row to pending and probe it again.
    client.app.state.db.conn().execute(
        "UPDATE videos SET index_status='indexed', poster_status='ready', "
        "ffprobe_status='pending'")
    jid = client.post(f"/api/roots/{rid}/video-probe").json()["job_id"]
    wait_idle(client)
    job = client.get(f"/api/jobs/{jid}").json()
    assert job["status"] == "completed"
    row = _video(client, "a.mp4")
    assert row["ffprobe_status"] == "ok"
    assert row["index_status"] == "indexed"
    assert row["poster_status"] == "ready"


def test_probe_failure_is_isolated_and_diagnosed(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["good.mp4", "bad.mp4"])
    _patch_runtime_ok(monkeypatch)
    _patch_probe(monkeypatch, error_for="bad.mp4")
    register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed"  # one failure never kills the batch
    assert stats["probed"] == 1 and stats["failed"] == 1
    assert len(stats["errors"]) == 1
    assert stats["errors"][0]["filename"] == "bad.mp4"
    assert "LaunchError" in stats["errors"][0]["error"]
    assert _video(client, "good.mp4")["ffprobe_status"] == "ok"
    assert _video(client, "bad.mp4")["ffprobe_status"] == "failed"


def test_runtime_unavailable_parks_and_manual_probe_retries(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4", "b.webm"])
    monkeypatch.setattr(rt, "require_ok",
                        lambda **kw: (_ for _ in ()).throw(
                            RuntimeAbsentError("runtime/ffmpeg отсутствует")))
    _patch_probe(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed"
    assert stats["unavailable"] == 2 and stats["probed"] == 0
    assert "RuntimeAbsentError" in stats["runtime_error"]
    assert all(_video(client, n)["ffprobe_status"] == "unavailable"
               for n in ("a.mp4", "b.webm"))
    # Runtime restored: the manual endpoint retries 'unavailable'.
    _patch_runtime_ok(monkeypatch)
    client.post(f"/api/roots/{rid}/video-probe")
    wait_idle(client)
    assert all(_video(client, n)["ffprobe_status"] == "ok"
               for n in ("a.mp4", "b.webm"))


def test_failed_is_retried_only_manually(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_runtime_ok(monkeypatch)
    _patch_probe(monkeypatch, error_for="a.mp4")
    vid, rid = register_and_scan(client, lib)
    assert _video(client, "a.mp4")["ffprobe_status"] == "failed"
    n_before = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_probe_root'").fetchone()["n"]
    rescan(client, vid)  # unchanged files must not create a probe job
    n_after = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_probe_root'").fetchone()["n"]
    assert n_after == n_before
    # Manual endpoint retries 'failed' by default (fake probe healthy now).
    _patch_probe(monkeypatch)
    client.post(f"/api/roots/{rid}/video-probe")
    wait_idle(client)
    assert _video(client, "a.mp4")["ffprobe_status"] == "ok"


def test_concurrent_probe_request_is_a_conflict(client, tmp_path, monkeypatch):
    import os
    lib = _library(tmp_path, ["a.mp4"])
    _patch_runtime_ok(monkeypatch)
    gate = threading.Event()
    monkeypatch.setattr(
        rt, "ffprobe_json",
        lambda p, **kw: (gate.wait(10), CANNED)[1])
    # Register volume+root without scanning, then insert one catalog row
    # directly, so the first manual probe blocks on the gate deterministically.
    r = client.post("/api/volumes",
                    json={"path": str(lib), "create_marker": False})
    assert r.status_code == 200, r.text
    vol = r.json()
    vid = vol["id"]
    anchor = vol["anchor"]
    rel_root = os.path.relpath(str(lib), anchor).replace("\\", "/")
    root = client.post(f"/api/volumes/{vid}/roots",
                       json={"relative_path": rel_root}).json()
    src = lib / "a.mp4"
    st = src.stat()
    rel_file = os.path.relpath(str(src), anchor).replace("\\", "/")
    client.app.state.db.conn().execute(
        "INSERT INTO videos (id, volume_id, relative_path, filename, extension,"
        " file_size, mtime_ns) VALUES (?,?,?,?,?,?,?)",
        ("v" + "0" * 31, vid, rel_file, "a.mp4", ".mp4",
         st.st_size, st.st_mtime_ns))
    jid = client.post(f"/api/roots/{root['id']}/video-probe").json()["job_id"]
    # Wait until the worker is inside the blocked ffprobe call.
    for _ in range(100):
        row = client.app.state.db.conn().execute(
            "SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
        if row["status"] == "running":
            break
        time.sleep(0.1)
    resp = client.post(f"/api/roots/{root['id']}/video-probe")
    assert resp.status_code == 409
    gate.set()
    wait_idle(client)
    job = client.get(f"/api/jobs/{jid}").json()
    assert job["status"] == "completed"
    assert _video(client, "a.mp4")["ffprobe_status"] == "ok"


def test_cancel_leaves_unprocessed_rows_in_queue(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4", "b.mp4"])
    _patch_runtime_ok(monkeypatch)
    _patch_probe(monkeypatch, delay=0.6)
    vid, rid = register_and_scan(client, lib)
    assert all(_video(client, n)["ffprobe_status"] == "ok"
               for n in ("a.mp4", "b.mp4"))  # baseline: both processed
    # Reset to pending and run a cancellable manual probe.
    client.app.state.db.conn().execute(
        "UPDATE videos SET ffprobe_status='pending'")
    jid = client.post(f"/api/roots/{rid}/video-probe").json()["job_id"]
    time.sleep(0.2)  # the worker is inside the first ffprobe call
    client.post(f"/api/jobs/{jid}/cancel")
    for _ in range(100):
        job = client.get(f"/api/jobs/{jid}").json()
        if job["status"] in ("cancelled", "failed", "completed"):
            break
        time.sleep(0.1)
    assert job["status"] == "cancelled"
    statuses = {n: _video(client, n)["ffprobe_status"]
                for n in ("a.mp4", "b.mp4")}
    # The finished file may be 'ok'; the interrupted one must stay pending,
    # never 'failed'.
    assert all(s in ("ok", "pending") for s in statuses.values())
    assert "failed" not in statuses.values()


def test_stale_row_during_probe_discards_result(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_runtime_ok(monkeypatch)

    def mutate_row(media_path):
        # Simulate a concurrent rescan that already updated the catalog row.
        client.app.state.db.conn().execute(
            "UPDATE videos SET file_size=file_size+1 WHERE filename='a.mp4'")

    _patch_probe(monkeypatch, side_effect=mutate_row)
    register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    # The stale result must not be written; the row stays queued.
    assert row["ffprobe_status"] == "pending"
    assert row["duration_s"] is None
    job, stats = _probe_stats(client)
    assert stats["skipped_stale"] == 1 and stats["probed"] == 0


def test_unsupported_extensions_are_never_probed(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4", "phone.3gp", "weird.webm_hm"])
    _patch_runtime_ok(monkeypatch)
    calls = []
    _patch_probe(monkeypatch, calls=calls)
    register_and_scan(client, lib)
    videos = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM videos").fetchone()["n"]
    assert videos == 1
    assert len(calls) == 1 and calls[0].endswith("a.mp4")


def test_missing_videos_are_never_probed(client, tmp_path, monkeypatch):
    """index_status='missing' must be excluded in SQL, even with
    ffprobe_status pending/unavailable (regression for defect 1)."""
    lib = _library(tmp_path, ["a.mp4", "b.webm"])
    _patch_runtime_ok(monkeypatch)
    calls = []
    _patch_probe(monkeypatch, calls=calls)
    vid, rid = register_and_scan(client, lib)
    db = client.app.state.db.conn()
    # C3a marks vanished files as missing without touching ffprobe_status.
    db.execute("UPDATE videos SET index_status='missing'")
    db.execute("UPDATE videos SET ffprobe_status='pending' WHERE filename='a.mp4'")
    db.execute("UPDATE videos SET ffprobe_status='unavailable' WHERE filename='b.webm'")
    calls.clear()
    jid = client.post(f"/api/roots/{rid}/video-probe").json()["job_id"]
    wait_idle(client)
    job = client.get(f"/api/jobs/{jid}").json()
    assert job["status"] == "completed"
    assert json.loads(job["result_json"])["total"] == 0
    assert calls == []  # ffprobe was never invoked for missing rows
    assert _video(client, "a.mp4")["ffprobe_status"] == "pending"
    assert _video(client, "b.webm")["ffprobe_status"] == "unavailable"


def test_ffprobe_error_on_vanished_file_does_not_mark_failed(client, tmp_path, monkeypatch):
    """A file that disappears during FFprobe must not get 'failed'
    (regression for defect 2): the row stays queued."""
    lib = _library(tmp_path, ["ghost.mp4"])
    _patch_runtime_ok(monkeypatch)

    def vanish_and_fail(media_path, *, timeout=None, runtime_dir=None):
        Path(media_path).unlink()
        raise LaunchError("ffprobe: код возврата 1; file vanished")

    monkeypatch.setattr(rt, "ffprobe_json", vanish_and_fail)
    vid, rid = register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed"
    assert stats["failed"] == 0
    assert stats["skipped_stale"] == 1
    assert _video(client, "ghost.mp4")["ffprobe_status"] == "pending"


def test_ffprobe_error_on_changed_file_does_not_mark_failed(client, tmp_path, monkeypatch):
    """A file changed during FFprobe (scanner has not updated the row yet)
    must not get 'failed' (regression for defect 2)."""
    lib = _library(tmp_path, ["mut.mp4"])
    _patch_runtime_ok(monkeypatch)

    def mutate_and_fail(media_path, *, timeout=None, runtime_dir=None):
        Path(media_path).write_bytes(b"different-bytes-now")
        raise LaunchError("ffprobe: код возврата 1; corrupted")

    monkeypatch.setattr(rt, "ffprobe_json", mutate_and_fail)
    vid, rid = register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed"
    assert stats["failed"] == 0
    assert stats["skipped_stale"] == 1
    assert _video(client, "mut.mp4")["ffprobe_status"] == "pending"


def test_auto_enqueue_only_for_new_or_changed_videos(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_runtime_ok(monkeypatch)
    _patch_probe(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed" and stats["probed"] == 1
    n_before = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_probe_root'").fetchone()["n"]
    rescan(client, vid)  # unchanged: no new probe job
    n_after = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_probe_root'").fetchone()["n"]
    assert n_after == n_before
    # Changed file: the scan requeues it and the probe runs again.
    (lib / "a.mp4").write_bytes(b"different-bytes-here")
    rescan(client, vid)
    n_after2 = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_probe_root'").fetchone()["n"]
    assert n_after2 == n_before + 1
    assert _video(client, "a.mp4")["ffprobe_status"] == "ok"


def test_missing_after_selection_blocks_success_update(client, tmp_path, monkeypatch):
    """Строка становится missing после выборки FFprobe, но до успешного
    UPDATE: условный UPDATE исключает missing — результат не записывается,
    статус не меняется."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_runtime_ok(monkeypatch)

    def flip_then_canned(media_path, *, timeout=None, runtime_dir=None):
        # Параллельный скан помечает запись отсутствующей во время FFprobe
        # (disk-байты не меняются — срабатывает только missing-guard).
        client.app.state.db.conn().execute(
            "UPDATE videos SET index_status='missing'")
        return dict(CANNED)

    monkeypatch.setattr(rt, "ffprobe_json", flip_then_canned)
    vid, rid = register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed"
    assert stats["probed"] == 0 and stats["skipped_stale"] == 1
    row = _video(client, "a.mp4")
    assert row["index_status"] == "missing"
    assert row["ffprobe_status"] == "pending"  # НЕ 'ok'


def test_missing_after_selection_not_marked_unavailable(client, tmp_path, monkeypatch):
    """Строка становится missing после выборки целей, но до
    mark_videos_unavailable(): пакетный UPDATE не трогает missing-строки."""
    lib = _library(tmp_path, ["a.mp4"])

    def flip_then_fail(**kw):
        # require_ok вызывается ПОСЛЕ выборки целей: помечаем запись
        # отсутствующей и делаем runtime недоступным.
        client.app.state.db.conn().execute(
            "UPDATE videos SET index_status='missing'")
        raise RuntimeAbsentError("runtime down")

    monkeypatch.setattr(rt, "require_ok", flip_then_fail)
    vid, rid = register_and_scan(client, lib)
    job, stats = _probe_stats(client)
    assert job["status"] == "completed"
    assert stats["unavailable"] == 0
    row = _video(client, "a.mp4")
    assert row["index_status"] == "missing"
    assert row["ffprobe_status"] == "pending"  # НЕ 'unavailable'