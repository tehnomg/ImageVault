from fastapi.testclient import TestClient
from app import create_app
from tests.conftest import make_cfg
from tests.util import register_and_scan, find_image

def test_cookie_flow(tmp_path, sample):
    cfg = make_cfg(tmp_path / "authdata", auth_token="secret")
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/volumes").status_code == 401
        assert c.post("/api/auth/login", json={"token": "bad"}).status_code == 403
        s = c.get("/api/auth/status").json()
        assert s == {"auth_required": True, "authenticated": False}
        r = c.post("/api/auth/login", json={"token": "secret"})
        assert r.status_code == 200 and "iv_session" in c.cookies
        assert c.get("/api/volumes").status_code == 200
        register_and_scan(c, sample)
        img = find_image(c, "solid.png")
        # img-запросы: только cookie, без заголовка Authorization
        assert c.get(f"/api/images/{img['id']}/thumbnail").status_code == 200
        assert c.get(f"/api/images/{img['id']}/original").status_code == 200
        assert c.post("/api/auth/logout").status_code == 200
        assert c.get("/api/volumes").status_code == 401

def test_bearer_and_origin(tmp_path, sample):
    cfg = make_cfg(tmp_path / "authdata2", auth_token="secret")
    with TestClient(create_app(cfg)) as c:
        h = {"Authorization": "Bearer secret"}
        assert c.get("/api/volumes", headers=h).status_code == 200
        assert c.get("/api/volumes", headers={**h, "Origin": "http://evil.example"}).status_code == 403
        assert c.get("/api/volumes", headers={"Authorization": "Bearer wrong"}).status_code == 401

def test_no_auth_localhost(tmp_path):
    cfg = make_cfg(tmp_path / "noauth")
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/volumes").status_code == 200
        assert c.get("/api/auth/status").json() == {"auth_required": False, "authenticated": True}

def test_session_last_seen_is_touched_at_most_once_per_interval(tmp_path, monkeypatch):
    from core.auth import AuthService
    from database.db import Database, utcnow
    from config import Config
    from database import repository as repo

    cfg = make_cfg(tmp_path / "touchdata", auth_token="secret")
    db = Database(cfg.db_path)
    db.init()
    auth = AuthService(db, cfg)
    sid = auth.login("secret")
    assert sid

    calls = 0
    real_touch = repo.touch_session

    def count_touch(conn, session_id):
        nonlocal calls
        calls += 1
        return real_touch(conn, session_id)

    monkeypatch.setattr("core.auth.repo.touch_session", count_touch)

    # A recent activity timestamp must not cause a write on every request.
    db.conn().execute(
        "UPDATE auth_sessions SET last_seen_at=? WHERE id=?", (utcnow(), sid)
    )
    for _ in range(20):
        assert auth.session_valid(sid)
    assert calls == 0

    # An old timestamp is refreshed once; the following requests are read-only.
    db.conn().execute(
        "UPDATE auth_sessions SET last_seen_at=? WHERE id=?",
        ("2000-01-01T00:00:00.000Z", sid),
    )
    for _ in range(20):
        assert auth.session_valid(sid)
    assert calls == 1
