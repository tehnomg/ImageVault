"""GET /api/sample/image — отдача байтов глобального образца для просмотра.

Проверяются: 200 с корректными байтами и Content-Type (MIME определяется
по содержимому изображения, PNG и JPEG), Cache-Control: no-store (как у
/api/images/{iid}/original), 404 при отсутствии образца и при повреждении
хранилища (sample.bin убран), 401 без авторизации при включённом токене —
новый маршрут наследует общий middleware /api и не расширяет доступ.
"""

import io

import pytest
from fastapi.testclient import TestClient

from app import create_app
from core import global_sample
from tests.conftest import make_cfg


@pytest.fixture
def sample_store(tmp_path, monkeypatch):
    """Общий конфиг-каталог вместо %APPDATA%/ImageVault."""
    directory = tmp_path / "shared-registry"
    monkeypatch.setattr(global_sample, "default_registry_dir", lambda: directory)
    return directory


def _png_bytes() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (40, 50, 60)).save(buf, format="JPEG")
    return buf.getvalue()


def test_get_sample_image_png(client, sample_store):
    data = _png_bytes()
    r = client.post("/api/sample?name=p.png", content=data,
                    headers={"Content-Type": "image/png"})
    assert r.status_code == 200
    got = client.get("/api/sample/image")
    assert got.status_code == 200
    assert got.content == data
    assert got.headers["content-type"] == "image/png"
    assert got.headers["cache-control"] == "no-store"


def test_get_sample_image_jpeg(client, sample_store):
    data = _jpeg_bytes()
    client.post("/api/sample?name=p.jpg", content=data,
                headers={"Content-Type": "image/jpeg"})
    got = client.get("/api/sample/image")
    assert got.status_code == 200
    assert got.content == data
    assert got.headers["content-type"] == "image/jpeg"


def test_get_sample_image_404_when_no_sample(client, sample_store):
    assert client.get("/api/sample/image").status_code == 404


def test_get_sample_image_404_when_bin_missing(client, sample_store):
    """Повреждённое хранилище (байты убраны) — честный 404, не 500."""
    client.post("/api/sample?name=p.png", content=_png_bytes(),
                headers={"Content-Type": "image/png"})
    versions = sorted((sample_store / "global_sample").glob("v*/"))
    assert versions
    (versions[-1] / "sample.bin").unlink()
    assert client.get("/api/sample/image").status_code == 404


def test_get_sample_image_replaces_with_new_version(client, sample_store):
    """После переназначения отдаётся байты новой версии, не старой."""
    client.post("/api/sample?name=old.png", content=_png_bytes(),
                headers={"Content-Type": "image/png"})
    new = _jpeg_bytes()
    client.post("/api/sample?name=new.jpg", content=new,
                headers={"Content-Type": "image/jpeg"})
    got = client.get("/api/sample/image")
    assert got.status_code == 200
    assert got.content == new


def test_get_sample_image_requires_auth(tmp_path, sample_store):
    """Тот же middleware, что и у остальных /api: 401 без сессии/токена."""
    cfg = make_cfg(tmp_path / "authimg", auth_token="secret")
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/sample/image").status_code == 401
        r = c.post("/api/auth/login", json={"token": "secret"})
        assert r.status_code == 200 and "iv_session" in c.cookies
        c.post("/api/sample?name=p.png", content=_png_bytes(),
               headers={"Content-Type": "image/png"})
        assert c.get("/api/sample/image").status_code == 200
        c.post("/api/auth/logout")
        assert c.get("/api/sample/image").status_code == 401