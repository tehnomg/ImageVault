"""Integration checks for library switching (A -> B -> A).

Models the manager's switch at the API level on temporary databases:
save the old library's state -> its worker stops -> another worker starts
on the same library and must read that library's own state. Also covers
the pagehide variant of the switching defect: a state payload produced by
one library's page arriving at the OTHER library's worker must be rejected
without polluting the second library.
"""

from fastapi.testclient import TestClient

from app import create_app
from tests.conftest import make_cfg
from tests.util import register_and_scan, find_image
from tests.test_gallery_state import GALLERY_DEFAULTS, _register_volume_only


def _state_payload(vid, rid, image_id, **overrides):
    payload = {
        "version": 1, "volume_id": vid, "root_id": rid, "prefix": "",
        "view_mode": "folders", "order": "size", "direction": "desc",
        "status": "ok", "q": "sample", "anchor_image_id": image_id,
        "anchor_offset_px": 17.5,
    }
    payload.update(overrides)
    return payload


def test_switch_a_b_a_restores_each_library_own_state(tmp_path, sample):
    cfg_a = make_cfg(tmp_path / "data-a")
    cfg_b = make_cfg(tmp_path / "data-b")

    # Library A: full state with a real anchor.
    with TestClient(create_app(cfg_a)) as ca:
        vid_a, rid_a = register_and_scan(ca, sample)
        image_a = find_image(ca, "solid.png")
        r = ca.put("/api/gallery/state",
                   json=_state_payload(vid_a, rid_a, image_a["id"]))
        assert r.status_code == 200, r.text

    # Library B: deliberately different settings.
    with TestClient(create_app(cfg_b)) as cb:
        vid_b, rid_b = register_and_scan(cb, sample)
        image_b = find_image(cb, "solid.png")
        r = cb.put("/api/gallery/state",
                   json=_state_payload(vid_b, None, image_b["id"],
                                       view_mode="all", order="created",
                                       direction="asc", status="", q="other"))
        assert r.status_code == 200, r.text

        a = ca.get("/api/gallery/state").json()
        b = cb.get("/api/gallery/state").json()

    # "Switch away from A": both workers stop (clients close).
    assert a["volume_id"] == vid_a and a["root_id"] == rid_a
    assert b["volume_id"] == vid_b and b["root_id"] is None
    assert b["q"] == "other" and b["order"] == "created"

    # "Switch back to A", then to B: each restarted worker reads its own DB.
    with TestClient(create_app(cfg_a)) as ca2:
        a2 = ca2.get("/api/gallery/state").json()
    with TestClient(create_app(cfg_b)) as cb2:
        b2 = cb2.get("/api/gallery/state").json()

    for key, value in _state_payload(vid_a, rid_a, image_a["id"]).items():
        assert a2[key] == value, f"library A lost {key} after the switch"
    for key, value in _state_payload(vid_b, None, image_b["id"],
                                     view_mode="all", order="created",
                                     direction="asc", status="", q="other").items():
        assert b2[key] == value, f"library B lost {key} after the switch"
    assert a2["updated_at"] and b2["updated_at"]


def test_last_change_before_switch_survives_worker_restart(tmp_path, sample):
    # Two consecutive saves with no debounce in between (the first change
    # happened moments before the switch): the last state must win and
    # survive the worker restart.
    cfg = make_cfg(tmp_path / "data-a")
    with TestClient(create_app(cfg)) as c1:
        vid, rid = register_and_scan(c1, sample)
        image = find_image(c1, "solid.png")
        r = c1.put("/api/gallery/state",
                   json=_state_payload(vid, rid, image["id"], q="first"))
        assert r.status_code == 200, r.text
        r = c1.put("/api/gallery/state",
                   json=_state_payload(vid, rid, image["id"],
                                       q="second", anchor_offset_px=3))
        assert r.status_code == 200, r.text

    with TestClient(create_app(cfg)) as c2:
        state = c2.get("/api/gallery/state").json()
    assert state["q"] == "second"
    assert state["anchor_offset_px"] == 3
    assert state["anchor_image_id"] == image["id"]


def test_stray_pagehide_put_from_other_library_is_rejected(tmp_path, sample):
    # The pagehide keepalive of a switch/creation flow can reach the NEW
    # worker on the same port. It carries the OLD library's volume and must
    # be rejected without touching the new library's state.
    cfg_a = make_cfg(tmp_path / "data-a")
    cfg_b = make_cfg(tmp_path / "data-b")
    with TestClient(create_app(cfg_a)) as ca:
        vid_a, rid_a = _register_volume_only(ca, sample)
        r = ca.put("/api/gallery/state",
                   json=_state_payload(vid_a, rid_a, "img-from-a", q="from-a"))
        assert r.status_code == 200, r.text

    with TestClient(create_app(cfg_b)) as cb:
        vid_b, _ = _register_volume_only(cb, sample)
        r = cb.put("/api/gallery/state",
                   json=_state_payload(vid_a, rid_a, "img-from-a", q="from-a"))
        assert r.status_code == 404, r.text
        assert r.json()["error"] == "not_found"

        # Library B was not polluted: its state is still the default.
        assert cb.get("/api/gallery/state").json() == GALLERY_DEFAULTS

        # B's own state still round-trips after the stray PUT.
        r = cb.put("/api/gallery/state",
                   json=_state_payload(vid_b, None, "img-b", q="from-b"))
        assert r.status_code == 200, r.text
        assert cb.get("/api/gallery/state").json()["q"] == "from-b"