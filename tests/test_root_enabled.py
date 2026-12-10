from tests.util import register_and_scan, wait_idle


def test_disabled_root_rejects_scan_and_can_be_reenabled(client, sample):
    volume_id, root_id = register_and_scan(client, sample)

    disabled = client.patch(
        f"/api/volumes/roots/{root_id}", json={"enabled": False}
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] == 0

    jobs_before = client.app.state.db.conn().execute(
        "SELECT COUNT(*) FROM jobs"
    ).fetchone()[0]
    rejected = client.post(f"/api/roots/{root_id}/scan")
    assert rejected.status_code == 409
    jobs_after = client.app.state.db.conn().execute(
        "SELECT COUNT(*) FROM jobs"
    ).fetchone()[0]
    assert jobs_after == jobs_before

    skipped = client.app.state.catalog.run_scan({"root_id": root_id}, None)
    assert skipped == {"skipped": "disabled"}

    enabled = client.patch(
        f"/api/volumes/roots/{root_id}", json={"enabled": True}
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] == 1

    queued = client.post(f"/api/roots/{root_id}/scan")
    assert queued.status_code == 200, queued.text
    wait_idle(client)


def test_root_cannot_be_disabled_while_scan_is_active(client, sample, monkeypatch):
    _, root_id = register_and_scan(client, sample)

    monkeypatch.setattr(
        "services.catalog.repo.has_active_scan", lambda conn, rid: True
    )
    response = client.patch(
        f"/api/volumes/roots/{root_id}", json={"enabled": False}
    )
    assert response.status_code == 409
    assert client.app.state.db.conn().execute(
        "SELECT enabled FROM roots WHERE id=?", (root_id,)
    ).fetchone()["enabled"] == 1
