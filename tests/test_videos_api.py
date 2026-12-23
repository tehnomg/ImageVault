"""C3d: Video Inspector — read-only API (hermetic).

Фиктивные байты вместо реальных медиа; обработчики FFprobe/постеров
нейтрализованы (покрыты в test_video_probe.py / test_video_poster.py).
Проверяются: список с флагом фактической доступности, карточка, отдача
постера и оригинала, включая Range-запросы для HTML5-плеера.
"""
import pytest
import core.video_probe as video_probe_mod
import core.video_poster as video_poster_mod
from tests.util import register_and_scan, wait_idle


@pytest.fixture(autouse=True)
def _disable_video_jobs(monkeypatch):
    """C3d-тесты проверяют только API поверх каталога; FFprobe-индексация и
    генерация постеров покрыты отдельно. Фиктивные байты не должны доходить
    до реального ffmpeg: обработчики задач нейтрализованы."""
    monkeypatch.setattr(
        video_probe_mod, "probe_root",
        lambda *a, **kw: {"total": 0, "probed": 0, "failed": 0,
                          "unavailable": 0, "skipped_stale": 0, "errors": []})
    monkeypatch.setattr(
        video_poster_mod, "poster_root",
        lambda *a, **kw: {"total": 0, "ready": 0, "failed": 0,
                          "unavailable": 0, "skipped_stale": 0, "errors": []})


def _library(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "a.mp4").write_bytes(b"A" * 500)
    (root / "b.mkv").write_bytes(b"B" * 500)
    sub = root / "clips"
    sub.mkdir()
    (sub / "nested.mov").write_bytes(b"C" * 500)
    return root


def _video_row(client, filename):
    return client.app.state.db.conn().execute(
        "SELECT * FROM videos WHERE filename=?", (filename,)).fetchone()


def _items(client, **params):
    r = client.get("/api/videos", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_list_videos_basic(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    data = _items(client)
    assert data["total"] == 3
    by_name = {i["filename"]: i for i in data["items"]}
    a = by_name["a.mp4"]
    assert a["volume_id"] == vid
    assert a["volume_status"] == "online"
    # Решение E: доступность — фактический is_file(), а не index_status.
    assert a["available"] is True
    assert a["index_status"] == "pending"  # probe нейтрализован
    assert a["poster_status"] == "pending"
    assert a["ffprobe_status"] == "pending"
    # Локальный якорь тома наружу не отдаётся.
    assert "volume_anchor" not in a


def test_list_videos_prefix_filter(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    root_rel = None
    roots = client.get(f"/api/volumes/{vid}/roots").json()["items"]
    root_rel = roots[0]["relative_path"]
    data = _items(client, prefix=(root_rel + "/clips") if root_rel else "clips")
    assert data["total"] == 1
    assert data["items"][0]["filename"] == "nested.mov"


def test_list_videos_pagination(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    p1 = _items(client, page=1, page_size=2)
    p2 = _items(client, page=2, page_size=2)
    assert p1["total"] == 3 and len(p1["items"]) == 2
    assert len(p2["items"]) == 1
    ids1 = {i["id"] for i in p1["items"]}
    ids2 = {i["id"] for i in p2["items"]}
    assert not (ids1 & ids2)


def test_availability_offline_volume(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    client.app.state.db.conn().execute(
        "UPDATE volumes SET status='offline' WHERE id=?", (vid,))
    a = next(i for i in _items(client)["items"] if i["filename"] == "a.mp4")
    # Фактический доступ при offline-томе невозможен.
    assert a["available"] is False
    r = client.get(f"/api/videos/{row['id']}/original")
    assert r.status_code == 409  # ServiceError("offline")


def test_availability_missing_file_actual_access(client, tmp_path):
    """Том online, но конкретный файл исчез: available=False по фактическому
    доступу, даже пока каталог об этом не знает (решение E)."""
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    (lib / "a.mp4").unlink()
    a = next(i for i in _items(client)["items"] if i["filename"] == "a.mp4")
    assert a["available"] is False
    assert a["index_status"] == "pending"  # статус каталога — не источник доступности
    r = client.get(f"/api/videos/{row['id']}/original")
    assert r.status_code == 404
    # Второй файл (на диске есть) остаётся доступным.
    b = next(i for i in _items(client)["items"] if i["filename"] == "b.mkv")
    assert b["available"] is True


def test_get_video_card(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    # Часть метаданных появляется после FFprobe; API отдаёт что есть.
    client.app.state.db.conn().execute(
        "UPDATE videos SET duration_s=12.5, width=1920, height=1080, "
        "video_codec='h264' WHERE id=?", (row["id"],))
    r = client.get(f"/api/videos/{row['id']}")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["id"] == row["id"]
    assert data["duration_s"] == 12.5
    assert (data["width"], data["height"]) == (1920, 1080)
    assert data["video_codec"] == "h264"
    assert "volume_anchor" not in data


def test_get_video_404(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    r = client.get("/api/videos/deadbeef")
    assert r.status_code == 404


def test_poster_endpoint(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    url = f"/api/videos/{row['id']}/poster"
    # Постера нет: 404 (не блокирует просмотр оригинала — решение C3d #3).
    assert client.get(url).status_code == 404
    # Имитация готового постера C3c.
    dst = video_poster_mod.poster_path(client.app.state.cfg, row["id"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"WEBP-BYTES")
    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='ready' WHERE id=?", (row["id"],))
    r = client.get(url)
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"
    assert r.content == b"WEBP-BYTES"
    assert "max-age=86400" in r.headers.get("cache-control", "")


def test_poster_file_exists_but_status_not_ready_404(client, tmp_path):
    """Урок C3c: при сбое генерации старый постер может сохраняться на
    диске, пока статус — 'failed'/'stale'. Такой файл не выдаётся за
    актуальный: API возвращает 404, пока статус не станет 'ready'."""
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    url = f"/api/videos/{row['id']}/poster"
    # Физический файл постера существует.
    dst = video_poster_mod.poster_path(client.app.state.cfg, row["id"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"STALE-POSTER")
    # Статусы кроме 'ready' — 404 несмотря на наличие файла.
    for status in ("failed", "stale", "pending", "unavailable"):
        client.app.state.db.conn().execute(
            "UPDATE videos SET poster_status=? WHERE id=?", (status, row["id"]))
        assert client.get(url).status_code == 404, status
    # 'ready' — файл отдаётся.
    client.app.state.db.conn().execute(
        "UPDATE videos SET poster_status='ready' WHERE id=?", (row["id"],))
    r = client.get(url)
    assert r.status_code == 200
    assert r.content == b"STALE-POSTER"


def test_original_endpoint(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    r = client.get(f"/api/videos/{row['id']}/original")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "video/mp4"
    assert r.content == b"A" * 500
    assert r.headers.get("cache-control") == "no-store"
    # Ресурс для потокового воспроизведения: inline, а не attachment
    # (значение по умолчанию у FileResponse); имя файла сохранено.
    cd = r.headers.get("content-disposition", "")
    assert "inline" in cd, cd
    assert "attachment" not in cd, cd
    assert "a.mp4" in cd, cd
    # mkv — другой media-type.
    row_b = _video_row(client, "b.mkv")
    r2 = client.get(f"/api/videos/{row_b['id']}/original")
    assert r2.headers["content-type"] == "video/x-matroska"


def test_original_range_request(client, tmp_path):
    """Интеграционная проверка Range (требование C3d #1): HTML5-плеер
    перемотку делает Range-запросами; ждём 206 Partial Content."""
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    url = f"/api/videos/{row['id']}/original"
    r = client.get(url, headers={"Range": "bytes=100-199"})
    assert r.status_code == 206
    assert r.headers["content-range"] == "bytes 100-199/500"
    assert len(r.content) == 100
    assert r.content == b"A" * 100
    # Частичный ответ сохраняет inline-диспозицию и имя файла.
    cd = r.headers.get("content-disposition", "")
    assert "inline" in cd and "a.mp4" in cd, cd
    # Открытый конец диапазона.
    r2 = client.get(url, headers={"Range": "bytes=450-"})
    assert r2.status_code == 206
    assert r2.headers["content-range"] == "bytes 450-499/500"
    assert len(r2.content) == 50


def test_original_offline_volume_409(client, tmp_path):
    lib = _library(tmp_path)
    vid, rid = register_and_scan(client, lib)
    row = _video_row(client, "a.mp4")
    client.app.state.db.conn().execute(
        "UPDATE volumes SET status='offline' WHERE id=?", (vid,))
    r = client.get(f"/api/videos/{row['id']}/original")
    assert r.status_code == 409