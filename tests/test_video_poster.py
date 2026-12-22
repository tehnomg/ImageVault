"""C3c: poster generation lifecycle (hermetic).

FFmpeg, the runtime check and ffprobe are monkeypatched everywhere: no
real subprocess runs and no user library is touched.
"""
import contextlib, hashlib, json, os, sqlite3, time
from pathlib import Path
from types import SimpleNamespace

import pytest
import core.ffmpeg_runtime as rt
from core.ffmpeg_runtime import RuntimeAbsentError
from core import video_poster
from tests.util import register_and_scan, rescan, wait_idle

CANNED = {
    "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264",
                 "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001"}],
    "format": {"duration": "12.5"},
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


def _poster_file(client, video_id):
    return video_poster.poster_path(client.app.state.cfg, video_id)


def _job_of_kind(client, kind):
    row = client.app.state.db.conn().execute(
        "SELECT status, result_json FROM jobs WHERE kind=? "
        "ORDER BY created_at DESC, id DESC LIMIT 1", (kind,)).fetchone()
    assert row is not None
    return row, (json.loads(row["result_json"]) if row["result_json"] else None)


def _no_tmp_orphans(client):
    pdir = client.app.state.cfg.data_dir / "posters"
    if not pdir.exists():
        return []
    return list(pdir.rglob("*.tmp"))


def _patch_ok(monkeypatch):
    monkeypatch.setattr(rt, "require_ok", lambda **kw: SimpleNamespace(
        ffmpeg=Path("ffmpeg.exe"), ffprobe=Path("ffprobe.exe"),
        ffplay=Path("ffplay.exe")))


def _patch_probe_ok(monkeypatch):
    monkeypatch.setattr(rt, "ffprobe_json", lambda p, **kw: dict(CANNED))


def _patch_poster(monkeypatch, fail_for=None, side_effect=None,
                  calls=None, content=b"RIFF-fake-WEBP-payload"):
    """Fake run_tool: creates the poster file at the output path.

    fail_for: substring in the SOURCE path that makes ffmpeg 'fail'.
    side_effect(out, source): hook executed before the returncode decision.
    """
    def fake(exe, args, *, timeout=None):
        out = Path(args[-1])
        source = Path(args[args.index("-i") + 1])
        if calls is not None:
            calls.append(str(out))
        if side_effect is not None:
            side_effect(out, source)
        if fail_for is not None and fail_for in str(source):
            return SimpleNamespace(returncode=1, stderr="fake ffmpeg failure")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(content)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(rt, "run_tool", fake)


# --- the required checks ---------------------------------------------------

def test_success_ready_published_file_and_frame_row(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, content=b"POSTER-OK")
    vid, rid = register_and_scan(client, lib)

    row = _video(client, "a.mp4")
    assert row["poster_status"] == "ready"
    final = _poster_file(client, row["id"])
    assert final.exists() and final.read_bytes() == b"POSTER-OK"
    frames = client.app.state.db.conn().execute(
        "SELECT * FROM video_frames WHERE video_id=?", (row["id"],)).fetchall()
    assert len(frames) == 1
    assert frames[0]["kind"] == "poster" and frames[0]["ts_ms"] == 0
    assert frames[0]["relative_path"] == \
        f"posters/{row['id'][:2]}/{row['id']}.webp"
    job, stats = _job_of_kind(client, "video_poster_root")
    assert job["status"] == "completed" and stats["ready"] == 1
    assert _no_tmp_orphans(client) == []
    # ffprobe was auto-run too and stays untouched by the poster job.
    assert _video(client, "a.mp4")["ffprobe_status"] == "ok"


def test_ready_only_with_existing_published_file(client, tmp_path, monkeypatch):
    """ffmpeg exits 0 but produces no file: the row must NOT become ready."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)

    def silent(exe, args, *, timeout=None):
        return SimpleNamespace(returncode=0, stderr="")  # no output file

    monkeypatch.setattr(rt, "run_tool", silent)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    assert row["poster_status"] == "failed"
    assert not _poster_file(client, row["id"]).exists()


def test_generation_error_keeps_previous_poster(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, content=b"OLD-POSTER")
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    final = _poster_file(client, row["id"])
    assert final.exists() and final.read_bytes() == b"OLD-POSTER"

    # File changes -> scan marks the poster stale and auto-enqueues a job.
    (lib / "a.mp4").write_bytes(b"new-content-bytes")
    _patch_poster(monkeypatch, fail_for="a.mp4")  # regeneration now fails
    rescan(client, vid)
    assert _video(client, "a.mp4")["poster_status"] == "failed"
    # The previous ready poster file is preserved untouched.
    assert final.exists() and final.read_bytes() == b"OLD-POSTER"
    assert _no_tmp_orphans(client) == []


def test_source_vanished_during_generation_not_published(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)

    def vanish_and_write(out, source):
        source.unlink()          # source disappears during generation
        out.write_bytes(b"POSTER-NEVER-PUBLISHED")

    _patch_poster(monkeypatch, side_effect=vanish_and_write)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    job, stats = _job_of_kind(client, "video_poster_root")
    assert job["status"] == "completed"
    assert stats["ready"] == 0 and stats["skipped_stale"] == 1
    assert row["poster_status"] == "pending"  # stays queued, not failed
    assert not _poster_file(client, row["id"]).exists()
    assert _no_tmp_orphans(client) == []  # temp file cleaned up


def test_missing_not_selected(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    calls = []
    _patch_poster(monkeypatch, calls=calls)
    vid, rid = register_and_scan(client, lib)
    assert _video(client, "a.mp4")["poster_status"] == "ready"
    db = client.app.state.db.conn()
    db.execute("UPDATE videos SET index_status='missing', poster_status='pending'")
    calls.clear()
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)
    assert calls == []  # ffmpeg never invoked for a missing row
    row = _video(client, "a.mp4")
    assert row["index_status"] == "missing" and row["poster_status"] == "pending"


def test_ready_not_regenerated_on_plain_scan(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    calls = []
    _patch_poster(monkeypatch, calls=calls)
    vid, rid = register_and_scan(client, lib)
    assert _video(client, "a.mp4")["poster_status"] == "ready"
    n_jobs = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_poster_root'").fetchone()["n"]
    calls.clear()
    rescan(client, vid)  # unchanged: no auto job at all
    n_jobs2 = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_poster_root'").fetchone()["n"]
    assert n_jobs2 == n_jobs
    client.post(f"/api/roots/{rid}/video-poster")  # manual: ready not selected
    wait_idle(client)
    assert calls == []
    job, stats = _job_of_kind(client, "video_poster_root")
    assert stats["total"] == 0


def test_stale_is_auto_processed(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, content=b"POSTER-V1")
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    final = _poster_file(client, row["id"])
    assert final.read_bytes() == b"POSTER-V1"

    (lib / "a.mp4").write_bytes(b"changed-bytes-here")
    _patch_poster(monkeypatch, content=b"POSTER-V2")
    rescan(client, vid)  # scan sets poster stale; auto job regenerates
    row = _video(client, "a.mp4")
    assert row["poster_status"] == "ready"
    assert final.read_bytes() == b"POSTER-V2"  # old poster replaced atomically
    frames = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM video_frames WHERE video_id=?",
        (row["id"],)).fetchone()["n"]
    assert frames == 1  # idempotent: no duplicate frame rows


def test_failed_retried_only_manually(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, fail_for="a.mp4")
    vid, rid = register_and_scan(client, lib)
    assert _video(client, "a.mp4")["poster_status"] == "failed"
    n_before = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_poster_root'").fetchone()["n"]
    rescan(client, vid)  # unchanged: 'failed' must NOT auto-retry
    n_after = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM jobs WHERE kind='video_poster_root'").fetchone()["n"]
    assert n_after == n_before
    _patch_poster(monkeypatch, content=b"RETRIED-OK")
    client.post(f"/api/roots/{rid}/video-poster")  # manual retries 'failed'
    wait_idle(client)
    assert _video(client, "a.mp4")["poster_status"] == "ready"


def test_probe_and_poster_jobs_do_not_disturb_each_other(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4", "b.webm"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    scan_job, scan_stats = _job_of_kind(client, "scan_root")
    assert scan_stats["video_probe_queued"] == 1
    assert scan_stats["video_poster_queued"] == 1
    for name in ("a.mp4", "b.webm"):
        row = _video(client, name)
        assert row["ffprobe_status"] == "ok"
        assert row["poster_status"] == "ready"
        assert row["index_status"] == "pending"  # neither job touches it


def test_runtime_unavailable_parks_and_manual_retries(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    monkeypatch.setattr(rt, "require_ok",
                        lambda **kw: (_ for _ in ()).throw(
                            RuntimeAbsentError("runtime/ffmpeg отсутствует")))
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    job, stats = _job_of_kind(client, "video_poster_root")
    assert job["status"] == "completed"
    assert stats["unavailable"] == 1 and stats["ready"] == 0
    assert "RuntimeAbsentError" in stats["runtime_error"]
    assert _video(client, "a.mp4")["poster_status"] == "unavailable"
    _patch_ok(monkeypatch)
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)
    assert _video(client, "a.mp4")["poster_status"] == "ready"


def test_regeneration_is_idempotent_no_duplicate_frames(client, tmp_path, monkeypatch):
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='pending'")  # force a second run
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)
    frames = client.app.state.db.conn().execute(
        "SELECT COUNT(*) n FROM video_frames WHERE video_id=?",
        (row["id"],)).fetchone()["n"]
    assert frames == 1
    assert _video(client, "a.mp4")["poster_status"] == "ready"
    assert _no_tmp_orphans(client) == []


def test_ffmpeg_args_contain_explicit_webp_format(client, tmp_path, monkeypatch):
    """Дефект 1: формат выходного файла задаётся явно (-f webp), а не
    угадывается по расширению временного файла (.tmp)."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    captured = []

    def fake(exe, args, *, timeout=None):
        captured.append(list(args))
        out = Path(args[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"W")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(rt, "run_tool", fake)
    vid, rid = register_and_scan(client, lib)
    assert len(captured) == 1
    args = captured[0]
    assert args[-1].endswith(".tmp")          # временный файл
    assert "-f" in args                        # явный формат
    assert args[args.index("-f") + 1] == "webp"
    assert args.index("-f") < args.index("-y")  # до пути выходного файла
    assert args[args.index("-ss") + 1] == "0"   # первый кадр
    assert args[args.index("-frames:v") + 1] == "1"


def test_publish_error_sets_failed_status(client, tmp_path, monkeypatch):
    """Дефект 2: ошибка os.replace() должна согласованно отражаться в БД —
    'failed' с диагностикой, а не рассогласование статистики и каталога."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch)  # генерация успешна, временный файл создан
    real_replace = os.replace

    def failing_replace(src, dst, *a, **kw):
        if str(dst).endswith(".webp"):
            raise OSError("publish denied")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(video_poster.os, "replace", failing_replace)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    assert row["poster_status"] == "failed"  # статус БД согласован
    job, stats = _job_of_kind(client, "video_poster_root")
    assert stats["failed"] == 1 and stats["ready"] == 0
    assert stats["errors"] and stats["errors"][0]["filename"] == "a.mp4"
    assert not _poster_file(client, row["id"]).exists()
    assert _no_tmp_orphans(client) == []


def test_unavailable_auto_retried_on_next_scan(client, tmp_path, monkeypatch):
    """Вопрос 4b: после недоступного runtime следующий скан БЕЗ изменений
    файлов автоматически ставит задачи восстановления."""
    lib = _library(tmp_path, ["a.mp4"])
    monkeypatch.setattr(rt, "require_ok",
                        lambda **kw: (_ for _ in ()).throw(
                            RuntimeAbsentError("runtime/ffmpeg отсутствует")))
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    assert row["ffprobe_status"] == "unavailable"
    assert row["poster_status"] == "unavailable"
    # Runtime восстановлен; неизменный скан должен поднять обе задачи.
    _patch_ok(monkeypatch)
    rescan(client, vid)
    row = _video(client, "a.mp4")
    assert row["ffprobe_status"] == "ok"
    assert row["poster_status"] == "ready"
    assert _poster_file(client, row["id"]).exists()


def test_missing_during_generation_not_published(client, tmp_path, monkeypatch):
    """Гонка со статусом missing: сканер мог пометить запись отсутствующей
    во время генерации, не меняя size/mtime. Результат не публикуется,
    старый постер сохраняется, временный файл удаляется."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, content=b"OLD-POSTER")
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    final = _poster_file(client, row["id"])
    assert final.read_bytes() == b"OLD-POSTER"

    # Принудительная повторная обработка; во время генерации запись
    # помечается отсутствующей (как это сделал бы параллельный скан).
    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='pending'")

    def flip_to_missing(out, source):
        client.app.state.db.conn().execute(
            "UPDATE videos SET index_status='missing'")

    _patch_poster(monkeypatch, side_effect=flip_to_missing)
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)
    job, stats = _job_of_kind(client, "video_poster_root")
    assert stats["ready"] == 0 and stats["skipped_stale"] == 1
    r = _video(client, "a.mp4")
    assert r["index_status"] == "missing"
    assert r["poster_status"] == "pending"  # статус не тронут публикацией
    assert final.read_bytes() == b"OLD-POSTER"  # старый постер сохранён
    assert _no_tmp_orphans(client) == []


def test_missing_row_not_marked_failed(client, tmp_path, monkeypatch):
    """Ветка failed не должна переводить запись missing в failed: условный
    UPDATE исключает missing-строки (общий хелпер для обеих веток failed)."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)

    def flip_to_missing(out, source):
        client.app.state.db.conn().execute(
            "UPDATE videos SET index_status='missing'")

    # Генерация падает; параллельно запись помечается отсутствующей.
    _patch_poster(monkeypatch, fail_for="a.mp4", side_effect=flip_to_missing)
    vid, rid = register_and_scan(client, lib)
    r = _video(client, "a.mp4")
    assert r["index_status"] == "missing"
    assert r["poster_status"] == "pending"  # НЕ 'failed'
    job, stats = _job_of_kind(client, "video_poster_root")
    assert stats["failed"] == 0 and stats["skipped_stale"] == 1


def test_mark_unavailable_skips_rows_marked_missing_after_selection(
        client, tmp_path, monkeypatch):
    """Гонка со списком целей: ID собраны, пока запись не missing; затем
    параллельный скан помечает её отсутствующей. Пакетный UPDATE не должен
    выставлять 'unavailable' уже отсутствующей записи."""
    from database import repository as repo
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch)
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    db = client.app.state.db.conn()
    # Состояние «нуждается в постере» (иначе сработал бы лишь guard 'ready').
    db.execute("UPDATE videos SET poster_status='pending' WHERE id=?",
               (row["id"],))
    # Параллельный скан помечает запись отсутствующей ПОСЛЕ сбора целей.
    db.execute("UPDATE videos SET index_status='missing' WHERE id=?",
               (row["id"],))
    stale_ids = [row["id"]]  # список, собранный до пометки missing
    updated = repo.mark_videos_poster_unavailable(db, stale_ids)
    assert updated == 0
    r = _video(client, "a.mp4")
    assert r["index_status"] == "missing"
    assert r["poster_status"] == "pending"  # НЕ 'unavailable'


def test_db_error_inside_tx_preserves_old_poster(client, tmp_path, monkeypatch):
    """Ошибка БД внутри транзакции публикации: os.replace — последняя
    операция, поэтому запись БД откатывается целиком, старый постер не
    тронут, а пакет не прерывается (ошибка одного файла не останавливает
    остальные)."""
    import sqlite3
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, content=b"OLD-POSTER")
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    final = _poster_file(client, row["id"])
    assert final.read_bytes() == b"OLD-POSTER"
    old_sha = hashlib.sha256(final.read_bytes()).hexdigest()

    # Принудительная повторная обработка; на шаге записи frames БД падает.
    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='pending'")

    def boom(*a, **kw):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(video_poster.repo, "upsert_video_poster_frame", boom)
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)
    job, stats = _job_of_kind(client, "video_poster_root")
    assert job["status"] == "completed"  # пакет не прерван
    assert stats["ready"] == 0 and stats["failed"] == 1
    assert stats["errors"] and stats["errors"][0]["filename"] == "a.mp4"
    r = _video(client, "a.mp4")
    assert r["poster_status"] == "failed"
    # Старый постер нетронут: os.replace не выполнялся (откат транзакции).
    assert final.exists()
    assert hashlib.sha256(final.read_bytes()).hexdigest() == old_sha
    assert _no_tmp_orphans(client) == []


def _failing_commit_tx(db):
    """Контекст-менеджер, повторяющий db.tx(), но ПРОВАЛИВАЮЩИЙ COMMIT
    первого вызова (последующие — штатные). Тело `with` (включая
    os.replace) при этом полностью выполняется."""
    calls = {"n": 0}

    @contextlib.contextmanager
    def tx():
        calls["n"] += 1
        conn = db.conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            if calls["n"] == 1:
                raise sqlite3.OperationalError("simulated COMMIT failure")
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    return tx


def test_commit_failure_after_replace_restores_old_poster(client, tmp_path, monkeypatch):
    """Сбой COMMIT после успешного os.replace: транзакция откатилась, но
    файл уже заменён — старый постер восстанавливается из резервной копии,
    БД согласована, сирот нет."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, content=b"OLD-POSTER")
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    final = _poster_file(client, row["id"])
    assert final.read_bytes() == b"OLD-POSTER"

    # Принудительная повторная обработка; первый COMMIT падает ПОСЛЕ
    # выполнения тела `with` (включая os.replace).
    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='pending'")
    _patch_poster(monkeypatch, content=b"NEW-POSTER")
    monkeypatch.setattr(client.app.state.db, "tx",
                        _failing_commit_tx(client.app.state.db))
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)

    job, stats = _job_of_kind(client, "video_poster_root")
    assert job["status"] == "completed"
    assert stats["ready"] == 0 and stats["failed"] == 1
    assert stats["errors"] and stats["errors"][0]["filename"] == "a.mp4"
    # Старый постер восстановлен: диск согласован с откатившейся транзакцией.
    assert final.exists()
    assert final.read_bytes() == b"OLD-POSTER"
    r = _video(client, "a.mp4")
    assert r["poster_status"] == "failed"  # НЕ 'ready': COMMIT не прошёл
    assert r["index_status"] == "pending"
    # Сирот нет: резервная копия потреблена восстановлением.
    pdir = client.app.state.cfg.data_dir / "posters"
    assert list(pdir.rglob("*.tmp")) == []
    assert list(pdir.rglob("*.bak")) == []


def test_commit_failure_without_old_poster_removes_published_file(client, tmp_path, monkeypatch):
    """Сбой COMMIT, когда старого постера не было: только что опубликованный
    файл удаляется — БД его не фиксирует."""
    lib = _library(tmp_path, ["a.mp4"])
    _patch_ok(monkeypatch)
    _patch_probe_ok(monkeypatch)
    _patch_poster(monkeypatch, fail_for="a.mp4")  # первый прогон: файла нет
    vid, rid = register_and_scan(client, lib)
    row = _video(client, "a.mp4")
    final = _poster_file(client, row["id"])
    assert row["poster_status"] == "failed"
    assert not final.exists()

    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='pending'")
    _patch_poster(monkeypatch, content=b"NEW-POSTER")
    monkeypatch.setattr(client.app.state.db, "tx",
                        _failing_commit_tx(client.app.state.db))
    client.post(f"/api/roots/{rid}/video-poster")
    wait_idle(client)

    job, stats = _job_of_kind(client, "video_poster_root")
    assert job["status"] == "completed"
    assert stats["ready"] == 0 and stats["failed"] == 1
    # Старого постера не было: опубликованный файл удалён.
    assert not final.exists()
    r = _video(client, "a.mp4")
    assert r["poster_status"] == "failed"
    pdir = client.app.state.cfg.data_dir / "posters"
    assert list(pdir.rglob("*.tmp")) == []
    assert list(pdir.rglob("*.bak")) == []