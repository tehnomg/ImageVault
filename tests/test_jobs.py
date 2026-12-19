import sqlite3
import time
import uuid

from core.job_manager import JobManager
from tests.util import wait_idle


def _noop(payload, ctx):
    return {"ok": True}


def _slow(payload, ctx):
    for _ in range(400):
        ctx.checkpoint()
        time.sleep(0.05)
    return {}


def test_cancel(client):
    jm = client.app.state.jobs
    jm.register("test_slow", _slow)
    jid = jm.create("test_slow", {})
    time.sleep(0.5)
    assert client.post(f"/api/jobs/{jid}/cancel").status_code == 200
    wait_idle(client)
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "cancelled"


def test_pause_resume(client):
    jm = client.app.state.jobs
    jm.register("test_noop", _noop)
    client.post("/api/jobs/pause")
    # Give the worker loop time to observe the pause and park: without
    # this, a worker whose is_paused() check raced the pause commit could
    # claim the job below before it was even created — an existing flake
    # on loaded CI runners (observed on windows-latest, PR #60 run #503).
    time.sleep(0.6)
    jid = jm.create("test_noop", {})
    time.sleep(1.0)
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "pending"
    client.post("/api/jobs/resume")
    wait_idle(client)
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "completed"


def test_crash_recovery(client):
    jm = client.app.state.jobs
    jm.register("test_noop", _noop)
    conn = client.app.state.db.conn()
    jid = uuid.uuid4().hex
    conn.execute("INSERT INTO jobs (id, kind, status, claimed_by) VALUES (?,?, 'running','dead')",
                 (jid, "test_noop"))
    jm.recover_stale()
    wait_idle(client)
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "completed"


def test_unknown_kind_fails_not_hangs(client):
    jid = client.app.state.jobs.create("no_such_kind", {})
    wait_idle(client)
    j = client.get(f"/api/jobs/{jid}").json()
    assert j["status"] == "failed" and "no handler" in j["error"]


def test_worker_recovers_after_transient_claim_error(client, monkeypatch):
    # Stop fixture workers so this test controls exactly one worker thread.
    client.app.state.jobs.stop()
    jm = JobManager(client.app.state.db, workers=1)
    jm.register("test_retry_noop", _noop)

    import core.job_manager as job_manager_module
    real_claim_job = job_manager_module.repo.claim_job
    calls = 0

    def fail_once(conn, worker):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_claim_job(conn, worker)

    monkeypatch.setattr(job_manager_module.repo, "claim_job", fail_once)
    jm.start()
    try:
        jid = jm.create("test_retry_noop", {})
        wait_idle(client)
        job = jm.get(jid)
        assert job["status"] == "completed"
        assert calls >= 2
    finally:
        jm.stop()


def test_heartbeat_watchdog_warns_once_without_changing_running_job(client, caplog):
    import logging
    from core.job_manager import JobManager

    jm = client.app.state.jobs
    conn = client.app.state.db.conn()
    jid = uuid.uuid4().hex
    old = "2000-01-01T00:00:00.000Z"
    conn.execute(
        "INSERT INTO jobs (id, kind, status, claimed_by, started_at, heartbeat_at) "
        "VALUES (?, 'test_hung', 'running', 'worker-test', ?, ?)",
        (jid, old, old),
    )
    caplog.set_level(logging.WARNING, logger="imagevault.jobs")

    jm._check_stalled_jobs()
    jm._check_stalled_jobs()
    assert jm.get(jid)["status"] == "running"
    assert caplog.text.count("has no heartbeat") == 1

    # A fresh heartbeat clears the warning latch, allowing a later stall to warn.
    from database.db import utcnow
    conn.execute("UPDATE jobs SET heartbeat_at=? WHERE id=?", (utcnow(), jid))
    jm._check_stalled_jobs()
    conn.execute("UPDATE jobs SET heartbeat_at=? WHERE id=?", (old, jid))
    jm._check_stalled_jobs()
    assert caplog.text.count("has no heartbeat") == 2


def test_job_manager_stops_heartbeat_watchdog(client):
    jm = client.app.state.jobs
    assert jm._watchdog_thread is not None and jm._watchdog_thread.is_alive()
    assert jm.stop()
    assert not jm._watchdog_thread.is_alive()
