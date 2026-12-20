from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from config import load_config
from core.process_lock import classify_lock_owner, lock_owner_pid, pid_alive_fail_closed
from launcher.delete import delete_refusal
from launcher.home import (
    default_library_home,
    ensure_home,
    program_default_library_home,
    validate_library_location,
)
from launcher.registry import LibraryRegistry
from launcher.settings import (
    clear_library_home,
    get_library_home,
    set_library_home,
    settings_path,
)
from launcher.sizes import LibrarySizeService, SizeLockedError

log = logging.getLogger("imagevault.manager")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_SCRIPT = PROJECT_ROOT / "app.py"
START_TIMEOUT_SECONDS = 20.0
STOP_TIMEOUT_SECONDS = 30.0
FORCE_STOP_TIMEOUT_SECONDS = 5.0
MANAGER_SERVICE = "imagevault-manager"
# Non-zero, distinct exit code: the manager port is held by a foreign process.
PORT_BUSY_EXIT_CODE = 71
# A second launch that finds the lock held may be racing the first manager's
# last-library restore (lock taken before the port is opened). Wait this long
# for /health to appear before declaring the first manager stuck.
MANAGER_JOIN_WAIT_SECONDS = 30.0
MANAGER_JOIN_POLL_SECONDS = 0.5
# Stage 2 (PR B): while a worker runs, its job queue is polled this often;
# a newly completed scan triggers a background size recomputation.
SCAN_WATCH_INTERVAL_SECONDS = 10.0
SCAN_KINDS = ("scan_root",)


class ManagerError(RuntimeError):
    pass


class LibrarySafetyError(ManagerError):
    """The requested operation is refused by the server-side safety rules.

    Mapped to HTTP 422 with kind="safety": the operation is well-formed
    but the location/content is not removable.
    """


class ManagerLock:
    """Single-instance guard for the library manager.

    An exclusive byte-range lock on ``manager.lock`` in the registry
    directory. The OS releases the lock when the owning process dies, so a
    held lock means the owner process is alive. The lock file also stores
    the owner pid for diagnostics; liveness is decided by probing the port
    (``probe_manager``), not by the pid or the lock file alone.
    """

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.path = self.directory / "manager.lock"
        self._file = None

    @staticmethod
    def owner_pid(path: Path) -> int | None:
        return lock_owner_pid(Path(path))

    def acquire(self) -> bool:
        """Try to become the single manager; False if another one holds it."""
        self.directory.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Keep byte zero intact on Windows: it is the byte-range lock.
            handle.seek(1)
            handle.truncate()
            handle.write(f"pid={os.getpid()}\n".encode("ascii"))
            handle.flush()
        except OSError:
            handle.close()
            return False
        self._file = handle
        return True

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def probe_manager(host: str, port: int, *, timeout: float = 1.5) -> dict | None:
    """Return the health payload of a manager listening at host:port.

    Any other HTTP service, or no answer, yields None. This is the proof of
    a live manager: the lock file alone is not.
    """
    request = urllib.request.Request(f"http://{host}:{port}/health")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError):
        return None
    if isinstance(data, dict) and data.get("service") == MANAGER_SERVICE:
        return data
    return None


def fetch_manager_status(host: str, port: int, *, timeout: float = 2.0) -> dict | None:
    request = urllib.request.Request(f"http://{host}:{port}/status")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pid_alive(pid: int | None) -> bool:
    """Liveness check for a pid. A pid or a lock file alone proves nothing."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x0400, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return exit_code.value == 259  # STILL_ACTIVE (advisory on Windows)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _open_in_file_manager(path: Path) -> None:
    """Open ``path`` in Windows Explorer with it selected (PR #60 final review, point 3).

    The reveal-and-delete flow is Windows-only by design: Explorer's
    Recycle Bin is what makes the manual deletion restorable, and the
    ``/select`` highlight is the Windows affordance. POSIX does not
    launch ``xdg-open`` — it raises a clear "Windows only" error instead,
    so no POSIX user is promised a Recycle Bin that does not exist
    there. Raises OSError when the file manager cannot be launched —
    the caller reports it.
    """
    if os.name != "nt":
        raise OSError(
            "открытие папки в файловом менеджере доступно только в Windows: "
            f"{path}"
        )
    subprocess.Popen(["explorer.exe", '/select,"{}"'.format(path)])


class ExclusiveAddressUseError(ManagerError):
    """The platform refused the exclusive-address guard.

    Raised instead of silently continuing: a manager without the guard can
    share its port with a second instance, so the user must be told.
    """


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """HTTP server that fails instead of silently sharing its port.

    Python's default SO_REUSEADDR on Windows lets a second manager bind a
    port that is already listening, producing two "owners" of 8764. With
    SO_EXCLUSIVEADDRUSE the second bind fails with OSError, which serve()
    turns into a clear error message.

    allow_reuse_address is forced off: the base HTTPServer enables
    SO_REUSEADDR in TCPServer.server_bind(), and on Windows re-enabling it
    next to SO_EXCLUSIVEADDRUSE is exactly the ambiguity we remove.
    A failure to set the option propagates as ExclusiveAddressUseError —
    the server must not claim the guard works when it does not.
    """

    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self) -> None:
        if os.name == "nt":
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is None:
                raise ExclusiveAddressUseError(
                    "socket.SO_EXCLUSIVEADDRUSE отсутствует в этом Python; "
                    "защита порта менеджера от второго экземпляра не может быть включена"
                )
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            except OSError as exc:
                raise ExclusiveAddressUseError(
                    f"Windows отклонил SO_EXCLUSIVEADDRUSE ({exc}); "
                    "защита порта менеджера от второго экземпляра не может быть включена"
                ) from exc
        super().server_bind()


class WorkerManager:
    """Owns at most one worker and never starts a replacement before exit."""

    def __init__(
        self,
        registry: LibraryRegistry | None = None,
        *,
        python_executable: str | None = None,
        startup_timeout: float = START_TIMEOUT_SECONDS,
        stop_timeout: float = STOP_TIMEOUT_SECONDS,
    ):
        self.registry = registry or LibraryRegistry()
        self.python_executable = python_executable or sys.executable
        self.startup_timeout = startup_timeout
        self.stop_timeout = stop_timeout
        self.process: subprocess.Popen | None = None
        self.library: dict | None = None
        self.port: int | None = None
        self._token: str | None = None
        self._operation_lock = threading.RLock()
        # PR A (size metrics stage 1): in-memory size cache; the library
        # lock hooks arrive in stage 2 (PR B).
        self.size_service = LibrarySizeService()
        # Stage 2 (PR B): scan-completion watcher (see _start_scan_watch).
        self._scan_stop = threading.Event()
        self._scan_watch_thread: threading.Thread | None = None

    @staticmethod
    def _validate_library_directory(data_dir: Path) -> None:
        # Never let a missing/offline registered volume become a new empty DB.
        if not data_dir.is_dir():
            raise ManagerError(f"Library directory is unavailable: {data_dir}")
        db_path = data_dir / "imagevault.db"
        if not db_path.exists() and any(data_dir.iterdir()):
            raise ManagerError(
                f"Library database is missing from a non-empty directory: {db_path}"
            )

    @staticmethod
    def _port_is_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                return False
            return True

    def _request(self, port: int, path: str, *, method: str = "GET") -> dict | None:
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=2.0) as response:
                return json.loads(response.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError):
            return None

    def _worker_status(self, port: int) -> dict | None:
        return self._request(port, "/api/system/manager-status")

    @staticmethod
    def _startup_failure_message(exit_code: int, data_dir: Path, stderr_path: Path) -> str:
        """Build an actionable message for a worker that died during startup.

        Exit code 0 is NOT proof of success: uvicorn exits 0 even when the
        lifespan fails. Distinguish a database lock conflict (the owner pid
        is stored in the lock file) from other failures, and append the tail
        of the captured worker stderr.
        """
        owner = lock_owner_pid(Path(data_dir) / "imagevault.db.lock")
        if owner is not None and not pid_alive(owner):
            owner = None  # stale lock file: the owner process is gone
        tail = ""
        try:
            raw = stderr_path.read_bytes()[-2000:]
            tail = raw.decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        if owner is not None:
            message = (
                f"Библиотека уже открыта другим процессом ImageVault (pid {owner}). "
                f"Остановите его или выберите другую библиотеку. "
                f"(worker exited with code {exit_code})"
            )
        elif exit_code == 0:
            message = (
                "Worker завершился при запуске (код 0) без видимой причины; "
                "см. журнал worker-stderr."
            )
        else:
            message = f"Worker не запустился (код {exit_code}); см. журнал worker-stderr."
        if tail:
            message = f"{message} Последнее из stderr: {tail[-600:]}"
        return message

    def start(self, library_id: str) -> dict:
        with self._operation_lock:
            return self._start_unlocked(library_id)

    def _start_unlocked(self, library_id: str) -> dict:
        if self.process is not None and self.process.poll() is not None:
            # Reconcile a worker that exited outside the normal stop path.
            log.warning("Previously managed worker exited (pid=%s, code=%s)", self.process.pid, self.process.returncode)
            self._clear_worker()
        if self.process is not None and self.process.poll() is None:
            if self.library and self.library["id"] == library_id:
                status = self._worker_status(self.port) if self.port else None
                if status:
                    return self.status()
            raise ManagerError("A worker is already running; use switch or stop first.")

        library = self.registry.get(library_id)
        if library is None:
            raise ManagerError(f"Unknown library id: {library_id}")
        if library.get("state", "connected") == "detached":
            # Opening a detached library reattaches it: the invariant is
            # that a running worker implies a connected state.
            library = self.registry.reattach(library_id)
            log.info(
                "Reattached detached library on open: %s (id=%s)",
                library.get("name"), library_id,
            )
        data_dir = Path(library["data_dir"])
        self._validate_library_directory(data_dir)

        # Read the existing config without creating or adopting a missing library.
        cfg = load_config(data_dir)
        self._token = cfg.auth_token
        log.info("Starting library %s from %s (preferred port %s)", library_id, data_dir, cfg.port)
        preferred_port = cfg.port
        last_error = "worker did not become ready"
        for port in range(preferred_port, 65536):
            if not self._port_is_available(port):
                continue
            command = [
                self.python_executable, str(APP_SCRIPT),
                "--host", "127.0.0.1", "--port", str(port),
                "--data-dir", str(data_dir),
            ]
            # Capture worker stderr into a per-library log instead of hiding
            # it in DEVNULL: startup failures (lock conflicts, bad data
            # directory) are only visible there.
            stderr_path = data_dir / "logs" / "worker-stderr.log"
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_handle = stderr_path.open("ab")
            kwargs: dict[str, Any] = {
                "cwd": str(PROJECT_ROOT),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": stderr_handle,
            }
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True

            process = subprocess.Popen(command, **kwargs)
            # The child keeps its own duplicate of the handle; the parent no
            # longer needs it open.
            stderr_handle.close()
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                exit_code = process.poll()
                if exit_code is not None:
                    if not self._port_is_available(port):
                        # The port was claimed after our advisory bind check.
                        # Retry on another port; do not misdiagnose this as a DB-lock conflict.
                        last_error = "port was claimed by another process during startup"
                    else:
                        last_error = self._startup_failure_message(
                            exit_code, data_dir, stderr_path
                        )
                    break
                status = self._worker_status(port)
                if status is not None:
                    actual_dir = os.path.normcase(
                        str(Path(status.get("data_dir", "")).resolve())
                    )
                    expected_dir = os.path.normcase(str(data_dir.resolve()))
                    if actual_dir != expected_dir:
                        last_error = "port responded, but it belongs to a different library"
                        break
                    self.process, self.library, self.port = process, library, port
                    self.registry.mark_used(library_id)
                    log.info("Worker started: library=%s pid=%s port=%s", library_id, process.pid, port)
                    self._start_scan_watch()
                    return self.status()
                time.sleep(0.2)
            else:
                last_error = "worker startup timed out"
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=FORCE_STOP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=FORCE_STOP_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        raise ManagerError(
                            "Worker could not be stopped after failed startup; "
                            "refusing to start another process."
                        )
            if "different library" in last_error or "port was claimed" in last_error:
                continue
            # A lock conflict or other startup failure is not fixed by changing ports.
            raise ManagerError(last_error)

        raise ManagerError(f"No available localhost port from {preferred_port}: {last_error}")

    def stop(self) -> dict:
        with self._operation_lock:
            return self._stop_unlocked()

    def _stop_unlocked(self) -> dict:
        process = self.process
        if process is None:
            return {"running": False}
        if process.poll() is not None:
            log.info("Worker already exited: pid=%s code=%s", process.pid, process.returncode)
            self._clear_worker()
            return {"running": False}

        log.info("Stopping worker: library=%s pid=%s", self.library.get("id") if self.library else None, process.pid)
        if self.port is not None:
            self._request(self.port, "/api/system/shutdown", method="POST")
        try:
            process.wait(timeout=self.stop_timeout)
        except subprocess.TimeoutExpired:
            log.warning("Worker did not stop gracefully; terminating pid=%s", process.pid)
            process.terminate()
            try:
                process.wait(timeout=FORCE_STOP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=FORCE_STOP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired as exc:
                    # Keep the process handle and prohibit a replacement.
                    raise ManagerError(
                        "Worker is still alive after terminate/kill; "
                        "the library remains unavailable for switching."
                    ) from exc
        log.info("Worker stopped: pid=%s", process.pid)
        self._clear_worker()
        return {"running": False}

    def switch(self, library_id: str) -> dict:
        with self._operation_lock:
            if self.process is not None and self.process.poll() is None:
                if self.library and self.library["id"] == library_id:
                    return self.status()
                self._stop_unlocked()
            return self._start_unlocked(library_id)

    def detach(self, library_id: str) -> dict:
        """Mark a library detached; its files and registry entry stay.

        An active library's worker is stopped FIRST and the state changes
        only after the worker confirms shutdown: a detached library must
        never keep a running worker. A failed stop leaves the state
        untouched and surfaces as an error.
        """
        with self._operation_lock:
            if self.registry.get(library_id) is None:
                raise ManagerError(f"Unknown library id: {library_id}")
            if (
                self.process is not None
                and self.process.poll() is None
                and self.library
                and self.library["id"] == library_id
            ):
                # Stops the worker; raises ManagerError (state untouched)
                # when the worker survives terminate/kill.
                self._stop_unlocked()
            try:
                item = self.registry.detach(library_id)
            except KeyError:
                raise ManagerError(f"Unknown library id: {library_id}") from None
            log.info("Detached library from the registry: %s (id=%s)", item.get("name"), library_id)
            return {"detached": True, "library": item}

    def unregister(self, library_id: str) -> dict:
        """Remove the registry entry, keeping every file on disk (PR #60).

        An active library's worker owned by this manager is stopped first;
        a failed stop aborts the operation with the registry untouched.
        Foreign processes are never terminated. Reconnecting the library
        afterwards stays possible through the existing import flow.
        """
        with self._operation_lock:
            if self.registry.get(library_id) is None:
                raise ManagerError(f"Unknown library id: {library_id}")
            # Stage 2 (PR B): the library is locked for size work for the
            # whole operation; a running background walk is cancelled.
            self.size_service.lock(library_id)
            try:
                if (
                    self.process is not None
                    and self.process.poll() is None
                    and self.library
                    and self.library["id"] == library_id
                ):
                    # Stops the worker; raises ManagerError (registry untouched)
                    # when the worker survives terminate/kill.
                    self._stop_unlocked()
                try:
                    item = self.registry.forget(library_id)
                except KeyError:
                    raise ManagerError(f"Unknown library id: {library_id}") from None
                log.info(
                    "Unregistered library from the registry: %s (id=%s), files kept",
                    item.get("name"), library_id,
                )
                return {"unregistered": True, "files_kept": True, "library": item}
            finally:
                self.size_service.unlock(library_id)

    def open_folder(self, library_id: str, confirm_name: str) -> dict:
        """Reveal-and-delete flow (PR #60, re-scoped by owner review).

        Fixed order: validate -> stop owned worker -> foreign DB lock
        check -> open the folder in the system file manager.

        ImageVault does NOT delete files and does NOT touch the registry
        entry here: the user removes the folder themselves (the Windows
        Recycle Bin keeps it restorable) and unregisters the entry
        separately afterwards. The path comes exclusively from the
        trusted registry record; the client never supplies it. A foreign
        live DB-lock owner refuses the whole action and surfaces its pid.
        """
        with self._operation_lock:
            library = self.registry.get(library_id)
            if library is None:
                raise ManagerError(f"Unknown library id: {library_id}")
            # Stage 2 (PR B): the library is locked for size work for the
            # whole operation; a running background walk is cancelled.
            self.size_service.lock(library_id)
            try:
                return self._open_folder_unlocked(library_id, library,
                                                  confirm_name)
            finally:
                self.size_service.unlock(library_id)

    def _open_folder_unlocked(self, library_id: str, library: dict,
                              confirm_name: str) -> dict:
        if not isinstance(confirm_name, str) or confirm_name != library["name"]:
            # Exact match, no normalisation (PR #60 review C): the
            # handler already rejects blank values; here surrounding
            # whitespace counts as a mismatch.
            raise ManagerError(
                f"confirm_name must be exactly the library name: {library['name']!r}"
            )
        data_dir = Path(library["data_dir"])  # trusted registry path only
        other_dirs = [
            Path(item["data_dir"])
            for item in self.registry.list_libraries()
            if item["id"] != library_id
        ]
        # Safety and eligibility are verified BEFORE the worker is
        # stopped or anything is opened; a refusal changes nothing.
        refusal = delete_refusal(data_dir, other_dirs)
        if refusal is not None:
            raise LibrarySafetyError(refusal)
        # Stop the worker this manager owns; a failed stop aborts.
        if (
            self.process is not None
            and self.process.poll() is None
            and self.library
            and self.library["id"] == library_id
        ):
            self._stop_unlocked()
        # Fail-closed foreign DB lock check (PR #60 review A): an
        # undecidable lock state refuses instead of assuming the
        # owner is gone.
        lock_state, lock_pid = classify_lock_owner(data_dir / "imagevault.db.lock")
        if lock_state in ("unreadable", "empty", "invalid"):
            raise ManagerError(
                f"Состояние lock-файла базы данных не удалось достоверно "
                f"определить ({lock_state}); действие запрещено до выяснения."
            )
        # Every detected owner goes through the fail-closed liveness
        # check (final review, point 2): the manager's own pid in the
        # lock is NOT an exception — the manager and its worker are
        # different processes, so a manager pid proves nothing about
        # the worker's lock.
        if lock_state == "owner":
            liveness = pid_alive_fail_closed(lock_pid)
            if liveness == "alive":
                raise ManagerError(
                    f"Каталог библиотеки занят другим процессом ImageVault "
                    f"(pid {lock_pid}). Остановите его и повторите."
                )
            if liveness == "unknown":
                raise ManagerError(
                    f"Состояние процесса-владельца базы данных (pid {lock_pid}) "
                    "не удалось достоверно определить; действие запрещено до выяснения."
                )
            # "dead": stale lock file — the action may proceed.
        try:
            _open_in_file_manager(data_dir)
        except OSError as exc:
            raise ManagerError(
                f"Не удалось открыть папку в файловом менеджере: {exc}. "
                f"Путь: {data_dir}. Запись в реестре не изменена."
            ) from exc
        log.info(
            "Opened library %s at %s in the file manager for manual "
            "deletion (id=%s); registry entry kept",
            library.get("name"), data_dir, library_id,
        )
        return {
            "opened": True,
            "files_kept": True,
            "library": library,
            "path": str(data_dir),
        }

    def status(self) -> dict:
        with self._operation_lock:
            return self._status_unlocked()

    def _status_unlocked(self) -> dict:
        running = self.process is not None and self.process.poll() is None
        return {
            "running": running,
            "pid": self.process.pid if running and self.process else None,
            "library": self.library,
            "port": self.port if running else None,
            "url": f"http://127.0.0.1:{self.port}/" if running and self.port else None,
        }

    def _clear_worker(self) -> None:
        self._stop_scan_watch()
        self.process = None
        self.library = None
        self.port = None
        self._token = None

    # ------------------------------------------- scan watcher (stage 2, PR B)

    def _start_scan_watch(self) -> None:
        """Start polling the worker's job queue while it runs; a newly
        completed scan triggers a background size recomputation so the
        metrics never present pre-scan data as current."""
        self._scan_stop = threading.Event()
        thread = threading.Thread(target=self._scan_watch_loop,
                                  name="iv-size-scan-watch", daemon=True)
        thread.start()
        self._scan_watch_thread = thread

    def _stop_scan_watch(self) -> None:
        stop = getattr(self, "_scan_stop", None)
        if stop is not None:
            stop.set()
        thread = getattr(self, "_scan_watch_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._scan_watch_thread = None

    def _scan_watch_loop(self) -> None:
        seen: deque = deque(maxlen=500)
        seen_set: set[str] = set()
        seeded = False
        while not self._scan_stop.wait(SCAN_WATCH_INTERVAL_SECONDS):
            process, port, library = self.process, self.port, self.library
            if process is None or port is None or process.poll() is not None:
                continue
            payload = self._request(port, "/api/jobs?status=completed&limit=50")
            if payload is None:
                continue
            for job in payload.get("items") or []:
                if job.get("kind") not in SCAN_KINDS:
                    continue
                jid = job.get("id")
                if not jid or jid in seen_set:
                    continue
                seen_set.add(jid)
                seen.append(jid)
                # The first observation only seeds the seen-set: scans
                # that completed before this watcher started must not
                # cause a recomputation storm on manager start.
                if not seeded or library is None:
                    continue
                try:
                    self.size_service.start_recompute(
                        library["id"], Path(library["data_dir"])
                    )
                except (SizeLockedError, ManagerError, OSError) as exc:
                    log.warning("size recompute after scan failed: %s", exc)
            seeded = True


class _ManagerHandler(BaseHTTPRequestHandler):
    manager: WorkerManager

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = self.headers.get("Origin")
        if origin and self._local_request():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _local_request(self) -> bool:
        host = (self.headers.get("Host", "").split(":", 1)[0]).strip("[]").lower()
        if host not in ("127.0.0.1", "localhost"):
            return False
        origin = self.headers.get("Origin")
        if origin:
            from urllib.parse import urlparse
            parsed = urlparse(origin)
            if parsed.scheme not in ("http", "https") or parsed.hostname not in (
                "127.0.0.1", "localhost", "::1"
            ):
                return False
        # Origin-less clients (for example, curl) are allowed when Host is loopback.
        return True

    def do_OPTIONS(self) -> None:
        if not self._local_request():
            self._send(403, {"error": "loopback_only"})
            return
        self.send_response(204)
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._local_request():
            self._send(403, {"error": "loopback_only"})
            return
        if self.path == "/":
            # The manager has a stable address: its root route always serves
            # the manager UI, even while a worker is running. The gallery is
            # reached through /gallery (or the worker's own port).
            page = (PROJECT_ROOT / "web" / "manager.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/gallery":
            status = self.manager.status()
            if status.get("running") and status.get("url"):
                self.send_response(303)
                self.send_header("Location", status["url"])
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            page = (
                "<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\">"
                "<title>ImageVault — библиотека не открыта</title>"
                "<body style=\"font:14px 'Segoe UI',sans-serif;background:#121214;color:#d8d8dc;"
                "display:grid;place-items:center;min-height:100vh;margin:0\">"
                "<main style=\"text-align:center\"><h2>Библиотека сейчас не открыта</h2>"
                "<p>Выберите библиотеку в менеджере и откройте её.</p>"
                "<p><a style=\"color:#4da3ff\" href=\"/\">Вернуться к менеджеру библиотек</a></p>"
                "</main></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/health":
            self._send(200, {"ok": True, "service": MANAGER_SERVICE, "pid": os.getpid()})
        elif self.path == "/libraries":
            # №59: home_dir — стандартный домашний каталог библиотек; UI
            # использует его как значение по умолчанию при создании.
            self._send(200, {
                "libraries": self.manager.registry.list_libraries(),
                "home_dir": str(default_library_home()),
            })
        elif self.path == "/settings":
            # Этап 1: настройки корневого контейнера. Действующий путь —
            # settings.json > IMAGEVAULT_LIBRARY_HOME > вычисляемый
            # стандартный путь от каталога программы (launcher.home).
            self._send(200, {
                "library_home": str(default_library_home()),
                "is_custom": get_library_home() is not None,
                "standard_home": str(program_default_library_home()),
                "settings_file": str(settings_path()),
            })
        elif urlparse(self.path).path == "/libraries/size":
            # PR A (size metrics stage 1): memory-only snapshot of the size
            # metrics for one library. Safe for the regular UI poll: it
            # never touches the filesystem.
            query = parse_qs(urlparse(self.path).query)
            library_id = (query.get("library_id") or [""])[0].strip()
            if not library_id:
                self._send(409, {"error": "library_id is required"})
                return
            if self.manager.registry.get(library_id) is None:
                self._send(409, {"error": f"Unknown library id: {library_id}"})
                return
            self._send(200, self.manager.size_service.snapshot(library_id))
        elif self.path == "/status":
            self._send(200, self.manager.status())
        elif self.path == "/pick-folder":
            self._send(200, self._pick_folder())
        else:
            self._send(404, {"error": "not_found"})

    @staticmethod
    def _pick_folder() -> dict:
        """Native Windows folder picker. Falls back to manual path entry."""
        result: dict = {}

        def run():
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                try:
                    path = filedialog.askdirectory(title="Выберите папку библиотеки ImageVault")
                finally:
                    root.destroy()
                result["data_dir"] = path or None
            except Exception as exc:  # headless or no tkinter: manual entry
                result["error"] = f"диалог выбора папки недоступен: {exc}"

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout=300.0)
        if thread.is_alive():
            return {"data_dir": None, "error": "диалог выбора папки не ответил вовремя"}
        if result.get("data_dir"):
            return {"data_dir": result["data_dir"]}
        return {"data_dir": None, "error": result.get("error") or "папка не выбрана"}

    def do_POST(self) -> None:
        if not self._local_request():
            self._send(403, {"error": "loopback_only"})
            return
        if self.path not in ("/start", "/switch", "/stop", "/libraries",
                             "/libraries/import", "/libraries/detach",
                             "/libraries/unregister", "/libraries/open-folder",
                             "/libraries/size/db", "/libraries/size/full"):
            self._send(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 16_384:
                raise ManagerError("request body is too large")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ManagerError("request body must be a JSON object")
            if self.path == "/stop":
                result = self.manager.stop()
            elif self.path == "/libraries/detach":
                library_id = payload.get("library_id")
                if not isinstance(library_id, str) or not library_id.strip():
                    raise ManagerError("library_id is required")
                result = self.manager.detach(library_id.strip())
            elif self.path == "/libraries/unregister":
                library_id = payload.get("library_id")
                if not isinstance(library_id, str) or not library_id.strip():
                    raise ManagerError("library_id is required")
                result = self.manager.unregister(library_id.strip())
            elif self.path == "/libraries/open-folder":
                library_id = payload.get("library_id")
                if not isinstance(library_id, str) or not library_id.strip():
                    raise ManagerError("library_id is required")
                confirm_name = payload.get("confirm_name")
                if not isinstance(confirm_name, str) or not confirm_name.strip():
                    raise ManagerError(
                        "confirm_name is required: type the exact library name"
                    )
                result = self.manager.open_folder(library_id.strip(), confirm_name)
            elif self.path == "/libraries/size/db":
                # PR A (size metrics stage 1): synchronous stat of the three
                # SQLite files; the manager never opens the database.
                library_id = payload.get("library_id")
                if not isinstance(library_id, str) or not library_id.strip():
                    raise ManagerError("library_id is required")
                library = self.manager.registry.get(library_id.strip())
                if library is None:
                    raise ManagerError(f"Unknown library id: {library_id.strip()}")
                block = self.manager.size_service.measure_db(
                    library_id.strip(), Path(library["data_dir"])
                )
                result = {"db": block}
            elif self.path == "/libraries/size/full":
                # Stage 2 (PR B): background source+full recomputation.
                # Nothing lengthy runs in this request: the computation
                # is registered and returns immediately; the UI reads
                # the result from the memory-only GET /libraries/size.
                library_id = payload.get("library_id")
                if not isinstance(library_id, str) or not library_id.strip():
                    raise ManagerError("library_id is required")
                library = self.manager.registry.get(library_id.strip())
                if library is None:
                    raise ManagerError(f"Unknown library id: {library_id.strip()}")
                self.manager.size_service.start_recompute(
                    library_id.strip(), Path(library["data_dir"])
                )
                result = self.manager.size_service.snapshot(library_id.strip())
            elif self.path in ("/libraries", "/libraries/import"):
                name, data_dir = payload.get("name"), payload.get("data_dir")
                if not isinstance(name, str) or not name.strip():
                    raise ManagerError("library name is required")
                if not isinstance(data_dir, str) or not data_dir.strip():
                    raise ManagerError("library data_dir is required")
                path = Path(data_dir).expanduser()
                if not path.is_absolute():
                    raise ManagerError("library data_dir must be an absolute path")
                # №59: контейнер ImageVault.lib сам по себе не библиотека, а
                # вложенность внутри контейнера — ровно один уровень. Проверка
                # серверная: клиенту не доверяем. ValueError → 409 ниже.
                validate_library_location(path, default_library_home())
                if self.path == "/libraries/import":
                    if not path.is_dir():
                        raise ManagerError(f"existing library directory is unavailable: {path}")
                    db_path = path / "imagevault.db"
                    if not db_path.is_file():
                        raise ManagerError(
                            f"existing library database was not found: {db_path}"
                        )
                    result = self.manager.registry.import_library(name, path)
                    log.info(
                        "Registered existing library %s at %s (id=%s)",
                        result["name"], result["data_dir"], result["id"],
                    )
                else:
                    if path.exists() and (not path.is_dir() or any(path.iterdir())):
                        raise ManagerError("new library directory must be empty")
                    result = self.manager.registry.create(name, path)
                    log.info(
                        "Created library %s at %s (id=%s)",
                        result["name"], result["data_dir"], result["id"],
                    )
            else:
                library_id = payload.get("library_id")
                if not isinstance(library_id, str) or not library_id.strip():
                    raise ManagerError("library_id is required")
                result = (
                    self.manager.start(library_id)
                    if self.path == "/start"
                    else self.manager.switch(library_id)
                )
            self._send(200, result)
        # PR #60: safety refusals are reported with a distinct status/kind.
        except LibrarySafetyError as exc:
            self._send(422, {"error": str(exc), "kind": "safety"})
        # PR A: a library locked by open_folder/unregister refuses size work
        # with a distinct kind (single library-state semantics during the
        # operation, owner decision 19.12.2026).
        except SizeLockedError as exc:
            self._send(409, {
                "error": (
                    "Библиотека обрабатывается операцией open_folder/unregister; "
                    f"расчёт размера недоступен (id {exc.library_id})."
                ),
                "kind": "size_locked",
            })
        except (ManagerError, ValueError, OSError) as exc:
            self._send(409, {"error": str(exc)})

    def do_PUT(self) -> None:
        # Этап 1: смена корневого контейнера библиотек.
        # {"library_home": "<абсолютный путь>"} — сохранить пользовательский
        # путь; {"library_home": null} — «восстановить стандартный путь».
        # Существующие библиотеки не затрагиваются: реестр хранит
        # абсолютные data_dir, перенос данных не выполняется.
        if not self._local_request():
            self._send(403, {"error": "loopback_only"})
            return
        if self.path != "/settings":
            self._send(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 16_384:
                raise ManagerError("request body is too large")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ManagerError("request body must be a JSON object")
            if "library_home" not in payload:
                raise ManagerError(
                    "library_home is required: absolute path or null"
                )
            value = payload["library_home"]
            if value is None:
                clear_library_home()
                log.info("Library home container setting cleared (standard path restored)")
            else:
                if not isinstance(value, str) or not value.strip():
                    raise ManagerError(
                        "путь контейнера должен быть абсолютным или null "
                        "(«восстановить стандартный путь»)"
                    )
                path = Path(value.strip()).expanduser()
                if not path.is_absolute():
                    raise ManagerError(
                        f"путь контейнера должен быть абсолютным: {value.strip()!r}"
                    )
                if path.exists() and not path.is_dir():
                    raise ManagerError(
                        f"путь контейнера не является каталогом: {path}"
                    )
                # Проверка допустимости и возможности использования: каталог
                # создаётся и проверяется на запись. Молча на системный диск
                # не переключается (спецификация этапа 1, п. 2.6).
                ensure_home(path)
                set_library_home(path)
                log.info("Library home container set to %s", path)
            self._send(200, {
                "library_home": str(default_library_home()),
                "is_custom": get_library_home() is not None,
            })
        except (ManagerError, ValueError, OSError, RuntimeError) as exc:
            self._send(409, {"error": str(exc)})

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("manager API: " + fmt, *args)


def restore_last_library(manager: WorkerManager,
                         registry: LibraryRegistry) -> Exception | None:
    """Restore the last-used library at manager start.

    Returns the failure (if any) without raising: a missing/offline/locked
    last library must keep the manager available so the user can pick
    another one. An empty registry yields None without starting anything.
    """
    last_used = registry.last_used()
    if last_used is None:
        return None
    if last_used.get("state", "connected") != "connected":
        # A detached last-used library is not restored automatically;
        # the user picks another one in the manager UI.
        log.info("Last-used library %s is detached; skipping restore", last_used["id"])
        return None
    try:
        manager.start(last_used["id"])
        return None
    except (ManagerError, OSError, ValueError) as exc:
        log.exception("could not restore the last-used library %s", last_used["id"])
        return exc


def _attach_to_running_manager(host: str, port: int, *, open_browser: bool) -> None:
    """Join an already-running manager: report it, open the browser, return."""
    owner = probe_manager(host, port) or {}
    status = fetch_manager_status(host, port) or {}
    target = "/gallery" if status.get("running") else "/"
    log.info(
        "ImageVault manager is already running (pid=%s); opening %s%s",
        owner.get("pid"), host, target,
    )
    if open_browser:
        webbrowser.open(f"http://{host}:{port}{target}")


def serve(host: str = "127.0.0.1", port: int = 8764,
          registry_dir: Path | None = None, *, open_browser: bool = True) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("the library manager may only bind to loopback")
    # №59: домашний каталог библиотек создаётся при запуске менеджера
    # (идемпотентно). Галерея без менеджера эту логику не дублирует.
    # Этап 1: недоступность каталога (например, Program Files без прав на
    # запись) не останавливает менеджер — библиотеки берутся из реестра по
    # своим абсолютным data_dir, а путь контейнера меняется через UI
    # (PUT /settings). Понятная ошибка уходит в журнал.
    try:
        ensure_home()
    except RuntimeError as exc:
        log.error("Каталог контейнера библиотек недоступен: %s", exc)
    registry = LibraryRegistry(registry_dir)
    lock = ManagerLock(registry.directory)

    # Single-instance guard: probe the port first, then take the lock.
    if probe_manager(host, port) is not None:
        _attach_to_running_manager(host, port, open_browser=open_browser)
        return
    if not lock.acquire():
        owner = ManagerLock.owner_pid(lock.path)
        if owner is not None and pid_alive(owner):
            # The first manager may still be restoring its last library and
            # has not opened the port yet (it holds the lock from the very
            # start). Wait for /health instead of reporting a false failure,
            # and never start a second worker in this window.
            deadline = time.monotonic() + MANAGER_JOIN_WAIT_SECONDS
            while time.monotonic() < deadline:
                if probe_manager(host, port) is not None:
                    _attach_to_running_manager(host, port, open_browser=open_browser)
                    return
                time.sleep(MANAGER_JOIN_POLL_SECONDS)
            raise SystemExit(
                f"Менеджер библиотек запускается (pid {owner}), но за "
                f"{int(MANAGER_JOIN_WAIT_SECONDS)} с не открыл порт {port}. "
                "Возможно, восстановление последней библиотеки зависло — "
                "дождитесь его или завершите процесс с этим pid."
            )
        raise SystemExit(
            f"Менеджер библиотек занят процессом (pid {owner}) на порту {port}, "
            "но процесс не отвечает и блокировку не освободил."
        )

    manager = WorkerManager(registry)
    server = None
    try:
        restore_error = restore_last_library(manager, registry)
        handler = type("ManagerHandler", (_ManagerHandler,), {"manager": manager})
        try:
            server = _ExclusiveHTTPServer((host, port), handler)
        except ExclusiveAddressUseError as exc:
            raise SystemExit(str(exc)) from exc
        except OSError as exc:
            raise SystemExit(
                f"Порт {port} занят другим процессом (не менеджером ImageVault): {exc}. "
                "Освободите порт или завершите конфликтующую программу."
            ) from exc
        log.info("ImageVault library manager listening on http://%s:%s", host, port)
        if open_browser:
            # Regular relaunch: go straight to the restored gallery. First
            # run or a failed restore: show the manager UI instead.
            if restore_error is None and registry.last_used() is not None:
                webbrowser.open(f"http://{host}:{port}/gallery")
            else:
                webbrowser.open(f"http://{host}:{port}/")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            manager.stop()
        except ManagerError:
            log.exception("worker could not be stopped during manager shutdown")
        if server is not None:
            server.server_close()
        lock.release()


def main() -> None:
    parser = argparse.ArgumentParser(description="ImageVault library process manager")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8764)
    parser.add_argument("--registry-dir", type=Path, default=None)
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open a browser window on start")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    serve(args.host, args.port, args.registry_dir, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
