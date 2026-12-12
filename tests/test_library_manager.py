import json
import os
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from launcher.manager import ManagerError, WorkerManager
from launcher.registry import LibraryRegistry


def _library(tmp_path, name="Main"):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    item = registry.register(name, data_dir)
    return registry, item, data_dir


def test_manager_refuses_missing_or_offline_library(tmp_path):
    registry, item, data_dir = _library(tmp_path)
    data_dir.rmdir()
    manager = WorkerManager(registry)
    with pytest.raises(ManagerError, match="unavailable"):
        manager.start(item["id"])


def test_manager_refuses_nonempty_library_without_database(tmp_path):
    registry, item, data_dir = _library(tmp_path)
    (data_dir / "config.json").write_text("{}", encoding="utf-8")
    manager = WorkerManager(registry)
    with pytest.raises(ManagerError, match="database is missing"):
        manager.start(item["id"])


def test_manager_switch_stops_old_worker_before_starting_new(tmp_path, monkeypatch):
    registry, first, first_dir = _library(tmp_path, "First")
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second = registry.register("Second", second_dir)
    manager = WorkerManager(registry)

    events = []
    manager.process = _FakeProcess(101)
    manager.library = first
    manager.port = 8765
    manager._stop_unlocked = lambda: (events.append("stopped") or manager._clear_worker() or {"running": False})
    manager._start_unlocked = lambda library_id: (events.append(("started", library_id)) or {"running": True})
    manager.switch(second["id"])
    assert events == ["stopped", ("started", second["id"])]


class _FakeProcess:
    def __init__(self, pid=101):
        self.pid = pid

    def poll(self):
        return None


def test_manager_does_not_replace_a_live_worker_after_failed_stop(tmp_path):
    registry, first, _ = _library(tmp_path, "First")
    manager = WorkerManager(registry)
    manager.process = _NeverExitProcess()
    manager.library = first
    manager.port = 8765
    manager._stop_unlocked = lambda: (_ for _ in ()).throw(
        ManagerError("Worker is still alive after terminate/kill")
    )
    with pytest.raises(ManagerError, match="still alive"):
        manager.switch("another-library")


class _NeverExitProcess:
    pid = 202

    def poll(self):
        return None


def test_worker_shutdown_endpoint_calls_server_shutdown_callback(tmp_path):
    from fastapi.testclient import TestClient
    from app import create_app
    from config import Config

    cfg = Config(data_dir=tmp_path / "worker")
    app = create_app(cfg)
    called = []
    app.state.request_shutdown = lambda: called.append(True)
    with TestClient(app) as client:
        status = client.get("/api/system/manager-status")
        assert status.status_code == 200
        assert status.json()["data_dir"] == str(cfg.data_dir.resolve())
        response = client.post("/api/system/shutdown")
        assert response.status_code == 200
        assert response.json()["status"] == "shutting_down"
    assert called == [True]


def test_manager_launches_and_stops_a_real_worker(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "new-library"
    data_dir.mkdir()
    library = registry.register("New library", data_dir)
    manager = WorkerManager(registry, startup_timeout=30, stop_timeout=10)

    started = manager.start(library["id"])
    assert started["running"] is True
    assert started["library"]["id"] == library["id"]
    assert started["url"].startswith("http://127.0.0.1:")
    assert (data_dir / "imagevault.db").is_file()

    stopped = manager.stop()
    assert stopped == {"running": False}
    assert manager.status()["running"] is False



def test_starting_a_detached_library_reattaches_it(tmp_path):
    registry, library, data_dir = _library(tmp_path, "Detached")
    registry.detach(library["id"])

    manager = WorkerManager(registry, startup_timeout=30, stop_timeout=10)
    started = manager.start(library["id"])
    assert started["running"] is True
    # Инвариант: работающий worker означает подключённое состояние.
    assert registry.get(library["id"])["state"] == "connected"
    manager.stop()
    assert manager.status()["running"] is False


def test_manager_reconciles_exited_worker_before_start(tmp_path, monkeypatch):
    registry, library, _ = _library(tmp_path)
    manager = WorkerManager(registry)
    exited = _ExitedProcess()
    manager.process = exited
    manager.library = library
    manager.port = 8765

    import launcher.manager as manager_module
    from types import SimpleNamespace
    monkeypatch.setattr(manager_module, "load_config", lambda _path: SimpleNamespace(auth_token=None, port=65535))
    monkeypatch.setattr(manager, "_port_is_available", lambda _port: False)
    with pytest.raises(ManagerError, match="No available localhost port"):
        manager.start(library["id"])

    assert manager.process is None


class _ExitedProcess:
    pid = 303
    returncode = 1

    def poll(self):
        return self.returncode


def test_manager_rejects_malformed_and_non_http_origins():
    from launcher.manager import _ManagerHandler

    class Headers(dict):
        pass

    handler = object.__new__(_ManagerHandler)
    handler.headers = Headers({"Host": "127.0.0.1", "Origin": "not-a-url"})
    assert handler._local_request() is False

    handler.headers = Headers({"Host": "127.0.0.1", "Origin": "file://localhost/path"})
    assert handler._local_request() is False

    handler.headers = Headers({"Host": "127.0.0.1", "Origin": "http://localhost:8764"})
    assert handler._local_request() is True



def test_manager_retries_when_port_is_claimed_after_availability_check(tmp_path, monkeypatch):
    import launcher.manager as manager_module
    from types import SimpleNamespace

    registry, library, data_dir = _library(tmp_path)
    manager = WorkerManager(registry)
    processes = iter([_ExitedProcess(), _FakeProcess(404)])
    availability = iter([True, False, True])

    monkeypatch.setattr(
        manager_module, "load_config",
        lambda _path: SimpleNamespace(auth_token=None, port=65534),
    )
    monkeypatch.setattr(manager_module.subprocess, "Popen", lambda *args, **kwargs: next(processes))
    monkeypatch.setattr(manager, "_port_is_available", lambda _port: next(availability))
    monkeypatch.setattr(manager, "_worker_status", lambda _port: {"data_dir": str(data_dir)})

    result = manager.start(library["id"])

    assert result["running"] is True
    assert result["port"] == 65535
    assert result["pid"] == 404



def test_manager_http_api_allows_loopback_ui_and_creates_library(tmp_path):
    import json
    from http.server import ThreadingHTTPServer
    from launcher.manager import _ManagerHandler

    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    origin = "http://127.0.0.1:8765"
    try:
        preflight = urllib.request.Request(
            base + "/libraries", method="OPTIONS",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "content-type"},
        )
        with urllib.request.urlopen(preflight, timeout=2) as response:
            assert response.status == 204
            assert response.headers["Access-Control-Allow-Origin"] == origin
            assert "POST" in response.headers["Access-Control-Allow-Methods"]

        data_dir = tmp_path / "created-library"
        request = urllib.request.Request(
            base + "/libraries",
            data=json.dumps({"name": "Archive", "data_dir": str(data_dir)}).encode(),
            headers={"Origin": origin, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            payload = json.loads(response.read())
            assert response.headers["Access-Control-Allow-Origin"] == origin
        assert payload["name"] == "Archive"
        assert data_dir.is_dir()
        assert registry.get(payload["id"])["data_dir"] == str(data_dir.resolve())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_registry_create_validates_before_creating_directory(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    first_dir = tmp_path / "first"
    first = registry.create("Archive", first_dir)
    assert first_dir.is_dir()

    invalid_name_dir = tmp_path / "invalid-name"
    with pytest.raises(ValueError, match="name must not be empty"):
        registry.create("   ", invalid_name_dir)
    assert not invalid_name_dir.exists()

    duplicate_name_dir = tmp_path / "duplicate-name"
    with pytest.raises(ValueError, match="already registered"):
        registry.create("archive", duplicate_name_dir)
    assert not duplicate_name_dir.exists()
    assert registry.get(first["id"]) is not None


def test_manager_create_api_rejects_relative_and_nonempty_paths(tmp_path):
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from launcher.manager import _ManagerHandler

    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        cases = [
            {"name": "Relative", "data_dir": "relative/library"},
        ]
        occupied = tmp_path / "occupied"
        occupied.mkdir()
        (occupied / "keep.txt").write_text("do not adopt", encoding="utf-8")
        cases.append({"name": "Occupied", "data_dir": str(occupied)})

        for payload in cases:
            request = urllib.request.Request(
                base + "/libraries",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(HTTPError) as error:
                urllib.request.urlopen(request, timeout=2)
            assert error.value.code == 409

        assert not (tmp_path / "relative" / "library").exists()
        assert (occupied / "keep.txt").read_text(encoding="utf-8") == "do not adopt"
        assert registry.list_libraries() == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_manager_root_serves_recovery_ui_when_no_worker_is_active(tmp_path):
    from http.server import ThreadingHTTPServer
    from launcher.manager import _ManagerHandler

    manager = WorkerManager(LibraryRegistry(tmp_path / "settings"))
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=2) as response:
            page = response.read().decode("utf-8")
            assert response.status == 200
            assert "Выберите библиотеку" in page
            assert "Создать и открыть" in page
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_manager_import_api_registers_existing_database_without_modifying_it(tmp_path):
    from http.server import ThreadingHTTPServer
    from launcher.manager import _ManagerHandler

    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    data_dir = tmp_path / "existing-library"
    data_dir.mkdir()
    db_path = data_dir / "imagevault.db"
    original_db = b"existing database bytes - registration must not touch"
    db_path.write_bytes(original_db)
    try:
        request = urllib.request.Request(
            base + "/libraries/import",
            data=json.dumps({"name": "Existing", "data_dir": str(data_dir)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            payload = json.loads(response.read())
            assert response.status == 200
        assert payload["name"] == "Existing"
        assert payload["data_dir"] == str(data_dir.resolve())
        assert registry.get(payload["id"])["data_dir"] == str(data_dir.resolve())
        assert db_path.read_bytes() == original_db
        assert sorted(path.name for path in data_dir.iterdir()) == ["imagevault.db"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_manager_import_api_rejects_missing_database_and_unavailable_directory(tmp_path):
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from launcher.manager import _ManagerHandler

    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    no_db = tmp_path / "no-database"
    no_db.mkdir()
    (no_db / "keep.txt").write_text("preserve", encoding="utf-8")
    missing = tmp_path / "offline-library"
    cases = [
        {"name": "No DB", "data_dir": str(no_db)},
        {"name": "Offline", "data_dir": str(missing)},
    ]
    try:
        for payload in cases:
            request = urllib.request.Request(
                base + "/libraries/import",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(HTTPError) as error:
                urllib.request.urlopen(request, timeout=2)
            assert error.value.code == 409
        assert registry.list_libraries() == []
        assert (no_db / "keep.txt").read_text(encoding="utf-8") == "preserve"
        assert not missing.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_manager_recovery_ui_exposes_existing_library_import(tmp_path):
    from http.server import ThreadingHTTPServer
    from launcher.manager import _ManagerHandler

    manager = WorkerManager(LibraryRegistry(tmp_path / "settings"))
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=2) as response:
            page = response.read().decode("utf-8")
            assert "Подключить существующую библиотеку" in page
            assert 'call("/libraries/import"' in page
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
