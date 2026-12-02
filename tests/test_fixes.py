import json, os, shutil, sys
import pytest
import core.scanner as scanner_mod
from database.db import Database, REQUIRED_TABLES
import database.db as db_module
from tests.util import register_and_scan, find_image, rescan

def test_fresh_database_uses_canonical_schema(tmp_path):
    db = Database(tmp_path / "x.db")
    db.init()
    tables = {
        row["name"] for row in db.conn().execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert REQUIRED_TABLES <= tables
    assert db.conn().execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.conn().execute("PRAGMA user_version").fetchone()[0] == 0
    schema_hash = db.conn().execute(
        "SELECT schema_sha256 FROM schema_state WHERE singleton=1"
    ).fetchone()["schema_sha256"]
    assert len(schema_hash) == 64


def test_online_backup_contains_committed_database_state(tmp_path):
    db = Database(tmp_path / "data" / "imagevault.db")
    db.init()
    db.conn().execute(
        "INSERT INTO volumes (id, anchor, status) VALUES ('backup-test', 'X:/', 'online')"
    )
    destination = tmp_path / "backups" / "snapshot.db"
    db.backup(destination)
    check = Database(destination).conn()
    assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert check.execute(
        "SELECT id FROM volumes WHERE id='backup-test'"
    ).fetchone()["id"] == "backup-test"


def test_database_init_is_idempotent(tmp_path):
    db = Database(tmp_path / "x.db")
    db.init()
    db.init()
    assert db.conn().execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='images'"
    ).fetchone()[0] == 1



def test_schema_change_requires_recreating_disposable_database(tmp_path, monkeypatch):
    db_path = tmp_path / "x.db"
    db = Database(db_path)
    db.init()
    changed_schema = tmp_path / "schema.sql"
    changed_schema.write_bytes(db_module.SCHEMA_FILE.read_bytes() + b"\\n-- changed")
    monkeypatch.setattr(db_module, "SCHEMA_FILE", changed_schema)
    with pytest.raises(RuntimeError, match="schema has changed"):
        Database(db_path).init()


def test_old_incomplete_database_is_rejected_without_mutation(tmp_path):
    db = Database(tmp_path / "old.db")
    conn = db.conn()
    conn.execute("CREATE TABLE volumes (id TEXT PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="does not upgrade old databases"):
        db.init()
    assert [r["name"] for r in conn.execute("PRAGMA table_info(volumes)")] == ["id"]


def test_incomplete_walk_no_missing(client, sample, monkeypatch):
    sub = sample / "sub"
    sub.mkdir()
    shutil.copyfile(sample / "solid.png", sub / "x.png")
    vid, _ = register_and_scan(client, sample)
    real = os.scandir
    def fake(p):
        if os.path.normcase(str(p)) == os.path.normcase(str(sub)):
            raise PermissionError("denied")
        return real(p)
    monkeypatch.setattr(scanner_mod.os, "scandir", fake)
    jid = rescan(client, vid)
    job = client.get(f"/api/jobs/{jid}").json()
    assert json.loads(job["result_json"])["missing_check"] == "skipped_incomplete_walk"
    assert find_image(client, "x.png")["scan_status"] == "ok"

def test_excluded_dir_not_missing(client, sample):
    sub = sample / "sub"
    sub.mkdir()
    shutil.copyfile(sample / "solid.png", sub / "x.png")
    vid, _ = register_and_scan(client, sample)
    (sample / "sub").rename(sample / ".sub")
    rescan(client, vid)
    assert find_image(client, "x.png")["scan_status"] == "ok"

def test_symlink_follow_no_loop(client, sample):
    try:
        os.symlink(sample, sample / "loop", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privileges on this system")
    client.app.state.cfg.follow_symlinks = True
    register_and_scan(client, sample)
    assert client.get("/api/images", params={"page_size": 200}).json()["total"] == 12

def test_symlink_skip_default_no_missing(client, sample):
    vid, _ = register_and_scan(client, sample)
    try:
        os.symlink(sample, sample / "loop", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privileges on this system")
    rescan(client, vid)
    data = client.get("/api/images", params={"page_size": 200}).json()
    assert data["total"] == 12
    assert all(i["scan_status"] != "missing" for i in data["items"])


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitivity")
def test_windows_case_insensitive_roots(client, sample):
    (sample / "Photos").mkdir()
    shutil.copyfile(sample / "solid.png", sample / "Photos" / "p.png")

    volume_response = client.post(
        "/api/volumes",
        json={"path": str(sample)},
    )
    assert volume_response.status_code == 200, volume_response.text

    volume = volume_response.json()
    vid = volume["id"]

    base_rel = os.path.relpath(
        os.path.realpath(sample),
        os.path.realpath(volume["anchor"]),
    ).replace("\\", "/")

    if base_rel == ".":
        base_rel = ""

    photos_rel = f"{base_rel}/Photos".lstrip("/")

    r1 = client.post(
        f"/api/volumes/{vid}/roots",
        json={"relative_path": f"{base_rel}/photos".lstrip("/")},
    )
    r2 = client.post(
        f"/api/volumes/{vid}/roots",
        json={"relative_path": photos_rel.upper()},
    )

    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json()["id"] == r2.json()["id"]

    r = client.post(f"/api/roots/{r1.json()['id']}/scan")
    assert r.status_code == 200, r.text

    from tests.util import wait_idle
    wait_idle(client)

    assert find_image(client, "p.png")["scan_status"] == "ok"


