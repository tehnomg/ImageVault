from __future__ import annotations
import json, logging, os, threading
from datetime import datetime, timezone
from database import repository as repo

log = logging.getLogger("imagevault.jobs")
CLAIM_RETRY_INITIAL = 0.25
CLAIM_RETRY_MAX = 5.0
HEARTBEAT_STALE_SECONDS = 600
WATCHDOG_INTERVAL_SECONDS = 30

class JobCancelled(Exception):
    pass

class JobContext:
    def __init__(self, db, job_id: str):
        self.db, self.job_id = db, job_id

    def checkpoint(self):
        conn = self.db.conn()
        if repo.job_cancel_requested(conn, self.job_id):
            raise JobCancelled()
        repo.job_heartbeat(conn, self.job_id)

    def progress(self, value: float | None, msg: str | None = None):
        conn = self.db.conn()
        repo.job_progress(conn, self.job_id, value, msg)
        if repo.job_cancel_requested(conn, self.job_id):
            raise JobCancelled()

class JobManager:
    """Персистентная очередь SQLite; heartbeat watchdog только диагностирует зависания."""
    def __init__(self, db, workers: int = 2):
        if type(workers) is not int or not 1 <= workers <= 16:
            raise ValueError("workers must be an integer from 1 to 16")
        self.db = db
        self.workers = workers
        self._handlers: dict = {}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._watchdog_thread: threading.Thread | None = None
        self._warned_stalled: set[str] = set()
        self._watchdog_state_lock = threading.Lock()

    def register(self, kind: str, fn):
        self._handlers[kind] = fn

    def start(self):
        self.recover_stale()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="iv-job-watchdog", daemon=True
        )
        self._watchdog_thread.start()
        for i in range(self.workers):
            t = threading.Thread(target=self._loop, args=(f"pid{os.getpid()}-t{i}",),
                                 name=f"iv-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=5)
        workers_stopped = all(not t.is_alive() for t in self._threads)
        watchdog_stopped = (
            self._watchdog_thread is None or not self._watchdog_thread.is_alive()
        )
        return workers_stopped and watchdog_stopped

    def recover_stale(self):
        # Called only after DatabaseProcessLock ownership has been acquired.
        self.db.conn().execute(
            "UPDATE jobs SET status='pending', claimed_by=NULL, started_at=NULL "
            "WHERE status='running'")

    def _check_stalled_jobs(self) -> None:
        now = datetime.now(timezone.utc)
        rows = self.db.conn().execute(
            "SELECT id, kind, claimed_by, heartbeat_at, started_at "
            "FROM jobs WHERE status='running'"
        ).fetchall()
        overdue: set[str] = set()
        with self._watchdog_state_lock:
            for row in rows:
                stamp = row["heartbeat_at"] or row["started_at"]
                if not stamp:
                    continue
                try:
                    heartbeat = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    age = max(0.0, (now - heartbeat).total_seconds())
                except (TypeError, ValueError):
                    log.warning("job %s (%s) has an invalid heartbeat timestamp", row["id"], row["kind"])
                    continue
                if age < HEARTBEAT_STALE_SECONDS:
                    continue
                jid = row["id"]
                overdue.add(jid)
                if jid not in self._warned_stalled:
                    self._warned_stalled.add(jid)
                    log.warning(
                        "job %s (%s, worker=%s) has no heartbeat for %.0fs; "
                        "leaving it running because its handler may still be active",
                        jid, row["kind"], row["claimed_by"], age,
                    )
            # A fresh heartbeat clears the warning latch; a later stall can warn again.
            self._warned_stalled.intersection_update(overdue)

    def _watchdog_loop(self):
        while not self._stop.is_set():
            try:
                self._check_stalled_jobs()
            except Exception:
                log.exception("job heartbeat watchdog failed; will retry")
            self._stop.wait(WATCHDOG_INTERVAL_SECONDS)

    def create(self, kind, payload, priority=0) -> str:
        return repo.create_job(self.db.conn(), kind, payload, priority)

    def get(self, jid): return repo.get_job(self.db.conn(), jid)
    def list(self, status=None, limit=100): return repo.list_jobs(self.db.conn(), status, limit)

    def request_cancel(self, jid):
        with self.db.tx() as conn:
            job = repo.get_job(conn, jid)
            if not job:
                return False
            conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (jid,))
            if job["status"] == "pending":
                repo.finish_job(conn, jid, "cancelled")
        return True

    def pause(self): repo.set_setting(self.db.conn(), "queue_paused", True)
    def resume(self): repo.set_setting(self.db.conn(), "queue_paused", False)
    def is_paused(self) -> bool: return bool(repo.get_setting(self.db.conn(), "queue_paused", False))

    def _loop(self, worker: str):
        retry_delay = CLAIM_RETRY_INITIAL
        while not self._stop.is_set():
            try:
                if self.is_paused():
                    self._stop.wait(0.5)
                    continue
                # Resolve the thread-local connection inside the retry boundary:
                # connection creation and claim_job can both fail transiently.
                conn = self.db.conn()
                job = repo.claim_job(conn, worker)
            except Exception:
                log.exception(
                    "worker %s failed while polling job queue; retrying in %.2fs",
                    worker, retry_delay,
                )
                self._stop.wait(retry_delay)
                retry_delay = min(retry_delay * 2, CLAIM_RETRY_MAX)
                continue

            # Any successful queue poll (including an empty queue) resets backoff.
            retry_delay = CLAIM_RETRY_INITIAL
            if job is None:
                self._stop.wait(0.4)
                continue
            jid, kind = job["id"], job["kind"]
            ctx = JobContext(self.db, jid)
            handler = self._handlers.get(kind)
            try:
                if handler is None:
                    raise RuntimeError(f"no handler registered for job kind '{kind}'")
                result = handler(json.loads(job["payload_json"]), ctx)
                repo.finish_job(conn, jid, "completed", result=result)
            except JobCancelled:
                repo.finish_job(conn, jid, "cancelled")
                log.info("job %s (%s) cancelled", jid, kind)
            except Exception as e:
                log.exception("job %s (%s) failed", jid, kind)
                repo.finish_job(conn, jid, "failed", error=f"{type(e).__name__}: {e}")
