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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from config import load_config
from launcher.registry import LibraryRegistry

log = logging.getLogger("imagevault.manager")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_SCRIPT = PROJECT_ROOT / "app.py"
START_TIMEOUT_SECONDS = 20.0
STOP_TIMEOUT_SECONDS = 30.0
FORCE_STOP_TIMEOUT_SECONDS = 5.0


class ManagerError(RuntimeError):
    pass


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
            kwargs: dict[str, Any] = {
                "cwd": str(PROJECT_ROOT),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True

            process = subprocess.Popen(command, **kwargs)
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                exit_code = process.poll()
                if exit_code is not None:
                    if not self._port_is_available(port):
                        # The port was claimed after our advisory bind check.
                        # Retry on another port; do not misdiagnose this as a DB-lock conflict.
                        last_error = "port was claimed by another process during startup"
                    else:
                        last_error = (
                            f"worker exited during startup (code {exit_code}); "
                            "the library may already be open in another process"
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
        self.process = None
        self.library = None
        self.port = None
        self._token = None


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
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._local_request():
            self._send(403, {"error": "loopback_only"})
            return
        if self.path == "/":
            status = self.manager.status()
            if status.get("running") and status.get("url"):
                self.send_response(303)
                self.send_header("Location", status["url"])
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            page = (PROJECT_ROOT / "web" / "manager.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/health":
            self._send(200, {"ok": True})
        elif self.path == "/libraries":
            self._send(200, {"libraries": self.manager.registry.list_libraries()})
        elif self.path == "/status":
            self._send(200, self.manager.status())
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if not self._local_request():
            self._send(403, {"error": "loopback_only"})
            return
        if self.path not in ("/start", "/switch", "/stop", "/libraries", "/libraries/import"):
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
            elif self.path in ("/libraries", "/libraries/import"):
                name, data_dir = payload.get("name"), payload.get("data_dir")
                if not isinstance(name, str) or not name.strip():
                    raise ManagerError("library name is required")
                if not isinstance(data_dir, str) or not data_dir.strip():
                    raise ManagerError("library data_dir is required")
                path = Path(data_dir).expanduser()
                if not path.is_absolute():
                    raise ManagerError("library data_dir must be an absolute path")
                if self.path == "/libraries/import":
                    if not path.is_dir():
                        raise ManagerError(f"existing library directory is unavailable: {path}")
                    db_path = path / "imagevault.db"
                    if not db_path.is_file():
                        raise ManagerError(
                            f"existing library database was not found: {db_path}"
                        )
                    result = self.manager.registry.register(name, path)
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
        except (ManagerError, ValueError, OSError) as exc:
            self._send(409, {"error": str(exc)})

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("manager API: " + fmt, *args)


def serve(host: str = "127.0.0.1", port: int = 8764,
          registry_dir: Path | None = None) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("the library manager may only bind to loopback")
    registry = LibraryRegistry(registry_dir)
    manager = WorkerManager(registry)
    last_used = registry.last_used()
    if last_used is not None:
        try:
            manager.start(last_used["id"])
        except (ManagerError, OSError, ValueError):
            # Keep the manager available so the user can choose another library.
            log.exception("could not restore the last-used library %s", last_used["id"])
    handler = type("ManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer((host, port), handler)
    log.info("ImageVault library manager listening on http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            manager.stop()
        except ManagerError:
            log.exception("worker could not be stopped during manager shutdown")
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="ImageVault library process manager")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8764)
    parser.add_argument("--registry-dir", type=Path, default=None)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    serve(args.host, args.port, args.registry_dir)


if __name__ == "__main__":
    main()
