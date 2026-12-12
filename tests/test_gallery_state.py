import json
import os
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import create_app
from database import repository as repo
from tests.conftest import make_cfg
from tests.util import register_and_scan, find_image

GALLERY_DEFAULTS = {
    "version": 1, "volume_id": None, "root_id": None, "prefix": "",
    "view_mode": "all", "order": "name", "direction": "asc",
    "status": "", "q": "", "active_tab": "volumes", "anchor_image_id": None,
    "anchor_offset_px": 0, "updated_at": None,
}


def _register_volume_only(client, path):
    """Register volume and root without scanning; enough for state tests."""
    r = client.post("/api/volumes", json={"path": str(path), "create_marker": False})
    assert r.status_code == 200, r.text
    volume = r.json()
    vid = volume["id"]
    rel = os.path.relpath(os.path.realpath(path),
                          os.path.realpath(volume["anchor"])).replace("\\", "/")
    if rel == ".":
        rel = ""
    r = client.post(f"/api/volumes/{vid}/roots", json={"relative_path": rel})
    assert r.status_code == 200, r.text
    return vid, r.json()["id"]


def test_gallery_state_defaults_on_first_read(client):
    r = client.get("/api/gallery/state")
    assert r.status_code == 200, r.text
    assert r.json() == GALLERY_DEFAULTS


def test_gallery_state_save_and_read_roundtrip(client, sample):
    vid, rid = register_and_scan(client, sample)
    image = find_image(client, "solid.png")
    payload = {
        "version": 1, "volume_id": vid, "root_id": rid,
        "prefix": "", "view_mode": "folders", "order": "created",
        "direction": "desc", "status": "ok", "q": "solid",
        "anchor_image_id": image["id"], "anchor_offset_px": 12.5,
    }
    r = client.put("/api/gallery/state", json=payload)
    assert r.status_code == 200, r.text
    saved = r.json()
    for key, value in payload.items():
        assert saved[key] == value
    assert saved["updated_at"]  # stamped by the server
    r = client.get("/api/gallery/state")
    assert r.status_code == 200, r.text
    assert r.json() == saved


def test_gallery_state_empty_object_saves_defaults(client):
    r = client.put("/api/gallery/state", json={})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["updated_at"]
    assert {k: v for k, v in saved.items() if k != "updated_at"} == {
        k: v for k, v in GALLERY_DEFAULTS.items() if k != "updated_at"}


def test_gallery_state_partial_update_keeps_other_fields(client, sample):
    vid, rid = register_and_scan(client, sample)
    r = client.put("/api/gallery/state", json={
        "volume_id": vid, "root_id": rid, "view_mode": "folders",
        "order": "mtime", "direction": "desc",
    })
    assert r.status_code == 200, r.text
    before = client.get("/api/gallery/state").json()

    r = client.put("/api/gallery/state", json={"direction": "asc", "q": "grad"})
    assert r.status_code == 200, r.text
    after = r.json()
    assert after["direction"] == "asc"
    assert after["q"] == "grad"
    for key in ("version", "volume_id", "root_id", "view_mode", "order",
                "status", "anchor_image_id", "anchor_offset_px"):
        assert after[key] == before[key], key


@pytest.mark.parametrize("field,value", [
    ("version", 2),
    ("version", "1"),
    ("version", True),
    ("view_mode", "grid"),
    ("view_mode", []),
    ("order", "random"),
    ("direction", "up"),
    ("status", "broken"),
    ("q", "x" * 201),
    ("q", 5),
    ("anchor_offset_px", "12"),
    ("anchor_offset_px", True),
    ("volume_id", 7),
    ("volume_id", ""),
    ("root_id", 7),
    ("anchor_image_id", 7),
    ("prefix", 42),
    ("active_tab", "bogus"),
    ("active_tab", 7),
    ("bogus", 1),
])
def test_gallery_state_rejects_bad_field(client, field, value):
    r = client.put("/api/gallery/state", json={field: value})
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["error"] == "bad_request"
    assert body["message"]


@pytest.mark.parametrize("offset", [float("nan"), float("inf"), float("-inf")])
def test_gallery_state_rejects_non_finite_offset(client, offset):
    # httpx refuses to serialize NaN/Infinity via json=, so send the body raw;
    # the JSON parsers on both ends accept the non-standard tokens.
    body = json.dumps({"anchor_offset_px": offset})
    r = client.put("/api/gallery/state", content=body,
                   headers={"content-type": "application/json"})
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "bad_request"


@pytest.mark.parametrize("order", ["name", "mtime", "size", "created", "scanned"])
def test_gallery_state_accepts_supported_orders(client, order):
    r = client.put("/api/gallery/state", json={"order": order})
    assert r.status_code == 200, r.text
    assert client.get("/api/gallery/state").json()["order"] == order


@pytest.mark.parametrize("status", ["", "ok", "corrupt", "missing"])
def test_gallery_state_accepts_supported_statuses(client, status):
    r = client.put("/api/gallery/state", json={"status": status})
    assert r.status_code == 200, r.text
    assert client.get("/api/gallery/state").json()["status"] == status


@pytest.mark.parametrize("view_mode", ["all", "folders"])
def test_gallery_state_accepts_view_modes(client, view_mode):
    r = client.put("/api/gallery/state", json={"view_mode": view_mode})
    assert r.status_code == 200, r.text
    assert client.get("/api/gallery/state").json()["view_mode"] == view_mode


@pytest.mark.parametrize("tab", ["volumes", "gallery", "jobs"])
def test_gallery_state_accepts_supported_tabs(client, tab):
    r = client.put("/api/gallery/state", json={"active_tab": tab})
    assert r.status_code == 200, r.text
    assert client.get("/api/gallery/state").json()["active_tab"] == tab


def test_gallery_state_active_tab_partial_update_keeps_it(client):
    # Partial update without the field preserves the saved tab: this is how
    # the client omits active_tab before restore completes, so that the
    # default value does not overwrite the tab saved in the library.
    r = client.put("/api/gallery/state", json={"active_tab": "jobs", "q": "grad"})
    assert r.status_code == 200, r.text
    r = client.put("/api/gallery/state", json={"order": "mtime"})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["active_tab"] == "jobs"
    assert saved["order"] == "mtime"
    assert saved["q"] == "grad"


def test_gallery_state_legacy_blob_without_active_tab(client):
    # State saved by an old client: no active_tab field at all. Reading
    # fills in the default, while the rest of the old state is preserved.
    db = client.app.state.db
    legacy = {k: v for k, v in GALLERY_DEFAULTS.items()
              if k not in ("active_tab", "updated_at")}
    legacy["order"] = "mtime"
    repo.set_gallery_state(db.conn(), legacy)
    state = client.get("/api/gallery/state").json()
    assert state["active_tab"] == "volumes"
    assert state["order"] == "mtime"


def test_gallery_state_active_tab_is_per_library(tmp_path):
    # The active tab is part of each library's own state: A leaves on one
    # tab, B on another, and each keeps its own even after partial updates.
    cfg_a = make_cfg(tmp_path / "data-a")
    cfg_b = make_cfg(tmp_path / "data-b")
    with TestClient(create_app(cfg_a)) as ca, TestClient(create_app(cfg_b)) as cb:
        r = ca.put("/api/gallery/state", json={"active_tab": "gallery"})
        assert r.status_code == 200, r.text
        r = cb.put("/api/gallery/state", json={"active_tab": "jobs"})
        assert r.status_code == 200, r.text

        assert ca.get("/api/gallery/state").json()["active_tab"] == "gallery"
        assert cb.get("/api/gallery/state").json()["active_tab"] == "jobs"

        # Partial updates in each library do not affect the tab.
        r = ca.put("/api/gallery/state", json={"q": "grad"})
        assert r.status_code == 200, r.text
        r = cb.put("/api/gallery/state", json={"order": "mtime"})
        assert r.status_code == 200, r.text

        assert ca.get("/api/gallery/state").json()["active_tab"] == "gallery"
        assert cb.get("/api/gallery/state").json()["active_tab"] == "jobs"


def test_gallery_state_accepts_boundary_q(client):
    r = client.put("/api/gallery/state", json={"q": "x" * 200})
    assert r.status_code == 200, r.text
    assert client.get("/api/gallery/state").json()["q"] == "x" * 200


def test_gallery_state_rejects_non_object_body(client):
    r = client.put("/api/gallery/state", json=[1, 2])
    assert r.status_code == 422


def test_gallery_state_unknown_volume_and_root(client, sample):
    r = client.put("/api/gallery/state", json={"volume_id": "no-such-volume"})
    assert r.status_code == 404, r.text
    assert r.json()["error"] == "not_found"

    r = client.put("/api/gallery/state", json={"root_id": "no-such-root"})
    assert r.status_code == 404, r.text
    assert r.json()["error"] == "not_found"


def test_gallery_state_rejects_root_from_other_volume(client, sample):
    vid, rid = register_and_scan(client, sample)
    # On Windows two folders on the same drive share one volume, so create a
    # second volume directly in the repository to get a truly foreign root.
    db = client.app.state.db
    with db.tx() as tx:
        vid2 = repo.insert_volume(tx, {"id": "foreign-volume"})
        rid2 = repo.insert_root(tx, vid2, "elsewhere")

    # Root of another volume combined with this volume.
    r = client.put("/api/gallery/state",
                   json={"volume_id": vid, "root_id": rid2})
    assert r.status_code == 400, r.text
    # Root without a volume at all.
    r = client.put("/api/gallery/state", json={"root_id": rid2})
    assert r.status_code == 400, r.text
    # Neither failure may have stored anything.
    state = client.get("/api/gallery/state").json()
    assert state["volume_id"] is None and state["root_id"] is None

    # A consistent foreign pair is accepted.
    r = client.put("/api/gallery/state",
                   json={"volume_id": vid2, "root_id": rid2})
    assert r.status_code == 200, r.text
    state = client.get("/api/gallery/state").json()
    assert state["volume_id"] == vid2 and state["root_id"] == rid2


def test_gallery_state_failed_save_preserves_previous(client, sample):
    vid, rid = register_and_scan(client, sample)
    r = client.put("/api/gallery/state", json={"volume_id": vid, "order": "mtime"})
    assert r.status_code == 200, r.text
    before = client.get("/api/gallery/state").json()

    r = client.put("/api/gallery/state", json={"order": "size", "view_mode": "bogus"})
    assert r.status_code == 400, r.text

    after = client.get("/api/gallery/state").json()
    assert after == before


def test_gallery_state_updated_at_is_server_set(client):
    t0 = time.time()
    r = client.put("/api/gallery/state",
                   json={"updated_at": "1999-01-01T00:00:00.000Z"})
    assert r.status_code == 200, r.text
    saved = r.json()["updated_at"]
    assert saved != "1999-01-01T00:00:00.000Z"
    parsed = datetime.strptime(saved, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=timezone.utc)
    assert parsed.timestamp() >= t0 - 5


def test_gallery_state_is_per_library(tmp_path, sample):
    cfg_a = make_cfg(tmp_path / "data-a")
    cfg_b = make_cfg(tmp_path / "data-b")
    with TestClient(create_app(cfg_a)) as ca, TestClient(create_app(cfg_b)) as cb:
        vid_a, rid_a = _register_volume_only(ca, sample)
        vid_b, rid_b = _register_volume_only(cb, sample)

        r = ca.put("/api/gallery/state", json={
            "volume_id": vid_a, "root_id": rid_a, "order": "size"})
        assert r.status_code == 200, r.text
        r = cb.put("/api/gallery/state", json={
            "volume_id": vid_b, "order": "mtime", "view_mode": "folders"})
        assert r.status_code == 200, r.text

        a = ca.get("/api/gallery/state").json()
        b = cb.get("/api/gallery/state").json()
        assert a["volume_id"] == vid_a and a["root_id"] == rid_a
        assert a["order"] == "size" and a["view_mode"] == "all"
        assert b["volume_id"] == vid_b and b["root_id"] is None
        assert b["order"] == "mtime" and b["view_mode"] == "folders"


def test_gallery_state_coexists_with_other_settings(client, sample):
    db = client.app.state.db
    repo.set_setting(db.conn(), "queue_paused", True)

    r = client.put("/api/gallery/state", json={"order": "created"})
    assert r.status_code == 200, r.text

    assert repo.get_setting(db.conn(), "queue_paused") is True
    state = client.get("/api/gallery/state").json()
    assert state["order"] == "created"

    repo.set_setting(db.conn(), "queue_paused", False)
    assert repo.get_setting(db.conn(), "queue_paused") is False
    assert client.get("/api/gallery/state").json()["order"] == "created"
    assert repo.get_setting(db.conn(), "gallery_state_v1") == client.get(
        "/api/gallery/state").json()