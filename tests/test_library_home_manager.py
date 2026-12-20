"""Задача №59 (этап 1): домашний каталог в HTTP-API менеджера.

Проверяют серверную валидацию (клиенту не доверяем): контейнер
ImageVault.lib не регистрируется как библиотека, вложенность внутри
него — ровно один уровень; GET /libraries отдаёт home_dir; serve()
создаёт домашний каталог при запуске. Окружение изолировано через
IMAGEVAULT_LIBRARY_HOME во временной области pytest.
"""

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from launcher.home import HOME_ENV_VAR
from launcher.manager import WorkerManager, _ManagerHandler, serve
from launcher.registry import LibraryRegistry


def _start_manager_server(tmp_path, monkeypatch, manager=None):
    """Поднимает тестовый сервер менеджера на случайном loopback-порту."""
    home = tmp_path / "ImageVault.lib"
    monkeypatch.setenv(HOME_ENV_VAR, str(home))
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    registry = manager.registry if manager else LibraryRegistry(tmp_path / "settings")
    manager = manager or WorkerManager(registry)
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, registry, home


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _post(base, path, payload):
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return urllib.request.urlopen(request, timeout=5)


def test_libraries_endpoint_reports_home_dir(tmp_path, monkeypatch):
    server, thread, _registry, home = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(base + "/libraries", timeout=2) as response:
            payload = json.loads(response.read())
        assert payload["home_dir"] == str(home)
        assert isinstance(payload["libraries"], list)
    finally:
        _stop(server, thread)


def test_create_api_rejects_container_and_deep_paths(tmp_path, monkeypatch):
    server, thread, registry, home = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        # Контейнер сам по себе — не библиотека.
        with pytest.raises(HTTPError) as container_error:
            _post(base, "/libraries", {"name": "Container", "data_dir": str(home)})
        assert container_error.value.code == 409
        assert "контейнер" in container_error.value.read().decode("utf-8")

        # Внутри контейнера — только один уровень вложенности.
        deep = home / "work" / "project"
        with pytest.raises(HTTPError) as deep_error:
            _post(base, "/libraries", {"name": "Deep", "data_dir": str(deep)})
        assert deep_error.value.code == 409

        # Отвергнутые пути не создаются на диске.
        assert not (home / "work").exists()

        # Непосредственный дочерний каталог — разрешён.
        with _post(base, "/libraries",
                   {"name": "Archive", "data_dir": str(home / "Archive")}) as response:
            created = json.loads(response.read())
        assert (home / "Archive").is_dir()
        assert registry.get(created["id"])["data_dir"] == str((home / "Archive").resolve())

        # Любое место вне контейнера — разрешено (домашний каталог не обязателен).
        outside = tmp_path / "other-disk" / "library"
        with _post(base, "/libraries",
                   {"name": "Outside", "data_dir": str(outside)}) as response:
            created_outside = json.loads(response.read())
        assert outside.is_dir()
        assert registry.get(created_outside["id"]) is not None
    finally:
        _stop(server, thread)


def test_import_api_applies_the_same_location_guard(tmp_path, monkeypatch):
    server, thread, registry, home = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        old = home / "old-library"
        old.mkdir(parents=True)
        (old / "imagevault.db").write_bytes(b"SQLite format 3\0" + b"\0" * 64)

        # Контейнер с imagevault.db — всё равно не библиотека.
        home.joinpath("imagevault.db").write_bytes(b"SQLite format 3\0" + b"\0" * 64)
        with pytest.raises(HTTPError) as container_error:
            _post(base, "/libraries/import", {"name": "Container", "data_dir": str(home)})
        assert container_error.value.code == 409

        # Существующая библиотека непосредственно в контейнере — подключается.
        with _post(base, "/libraries/import",
                   {"name": "Old", "data_dir": str(old)}) as response:
            imported = json.loads(response.read())
        assert imported["state"] == "connected"
        assert registry.get(imported["id"])["data_dir"] == str(old.resolve())
    finally:
        _stop(server, thread)


def test_serve_creates_home_directory_on_start(tmp_path, monkeypatch):
    """serve() создаёт домашний каталог при запуске (идемпотентно)."""
    home = tmp_path / "ImageVault.lib"
    monkeypatch.setenv(HOME_ENV_VAR, str(home))
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    manager = WorkerManager(LibraryRegistry(tmp_path / "settings"))
    server, thread, _registry, _home = _start_manager_server(
        tmp_path, monkeypatch, manager=manager)
    assert not home.exists()  # ThreadingHTTPServer домашний каталог не создаёт
    port = server.server_port
    try:
        # Второй запуск на том же порту подключается к живому менеджеру;
        # ensure_home в начале serve() создаёт каталог до probe/attach.
        serve("127.0.0.1", port, registry_dir=tmp_path / "other-registry",
              open_browser=False)
        assert home.is_dir()
    finally:
        _stop(server, thread)