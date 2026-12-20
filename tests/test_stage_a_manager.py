"""Этап A: менеджер библиотек и жизненный цикл приложения.

Сценарии: отключение библиотеки без удаления данных, повторная регистрация,
блокировка единственного экземпляра менеджера, различение чужого HTTP на
порту, стабильный адрес менеджера (/ всегда UI, /gallery — переход),
диагностика сбоя worker (код 0 ≠ успех, pid владельца, stderr),
восстановление последней библиотеки и контракт startup_error в app.py.
"""

import http.client
import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from core.process_lock import DatabaseInUseError, DatabaseProcessLock, lock_owner_pid
from launcher.home import HOME_ENV_VAR
from launcher.manager import (
    MANAGER_SERVICE,
    ManagerError,
    ManagerLock,
    WorkerManager,
    _ManagerHandler,
    fetch_manager_status,
    pid_alive,
    probe_manager,
    restore_last_library,
    serve,
)
from launcher.registry import LibraryRegistry


# ---------------------------------------------------------------- helpers

class _FakeProcess:
    def __init__(self, pid=101):
        self.pid = pid
        self.stopped = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        self.stopped = True
        return 0


class _NeverStopProcess:
    """Worker that survives terminate/kill: stop always fails."""

    def __init__(self, pid=889):
        self.pid = pid

    def poll(self):
        return None

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired(cmd="worker", timeout=timeout)

    def terminate(self):
        pass

    def kill(self):
        pass


def _start_manager_server(tmp_path, manager):
    handler = type("StageAHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def _post(base, path, payload):
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


def _get_raw(base, path):
    parts = urlsplit(base)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8"), dict(response.getheaders())
    finally:
        connection.close()


# ---------------------------------------------------------------- registry.detach

def test_registry_detach_keeps_entry_and_files(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    db_path = first_dir / "imagevault.db"
    original = b"library bytes - detach must not touch them"
    db_path.write_bytes(original)
    first = registry.register("Первая", first_dir)

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second = registry.register("Вторая", second_dir)

    registry.mark_used(first["id"])
    registry.mark_used(second["id"])
    assert registry.last_used()["id"] == second["id"]

    # Отключение не активной библиотеки: запись остаётся, state=detached.
    registry.detach(first["id"])
    items = registry.list_libraries()
    assert [item["id"] for item in items] == [first["id"], second["id"]]
    assert items[0]["state"] == "detached"
    assert items[1]["state"] == "connected"
    assert registry.last_used()["id"] == second["id"]
    assert db_path.read_bytes() == original  # файлы не тронуты
    assert first_dir.is_dir()

    # Отключение активной (последней использованной): указатель уходит на
    # подключённые записи; здесь таких нет — None.
    registry.detach(second["id"])
    items = registry.list_libraries()
    assert [item["state"] for item in items] == ["detached", "detached"]
    assert registry.last_used() is None
    assert second_dir.is_dir()

    # Повторное подключение прежнего каталога: тот же id, state=connected.
    again = registry.import_library("Первая", first_dir)
    assert again["id"] == first["id"]
    assert again["state"] == "connected"
    assert db_path.read_bytes() == original

    # register() на занятый каталог по-прежнему даёт понятную ошибку.
    with pytest.raises(ValueError, match="already registered"):
        registry.register("Третья", first_dir)

    with pytest.raises(KeyError):
        registry.detach("no-such-id")


def test_restore_skips_detached_last_library(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    library = registry.register("Отключаемая", data_dir)
    registry.mark_used(library["id"])
    registry.detach(library["id"])

    manager = WorkerManager(registry)
    started = []
    manager.start = lambda library_id: started.append(library_id) or {"running": True}
    assert restore_last_library(manager, registry) is None
    assert started == []


# ---------------------------------------------------------------- ManagerLock

def test_manager_lock_is_single_instance_and_released_on_release(tmp_path):
    directory = tmp_path / "registry"
    lock_a = ManagerLock(directory)
    lock_b = ManagerLock(directory)

    assert lock_a.acquire() is True
    assert lock_b.acquire() is False  # второй экземпляр менеджера отклонён
    assert ManagerLock.owner_pid(lock_a.path) == os.getpid()

    lock_a.release()
    assert lock_b.acquire() is True
    lock_b.release()


def test_manager_lock_owner_pid_missing_file(tmp_path):
    assert ManagerLock.owner_pid(tmp_path / "absent.lock") is None


# ---------------------------------------------------------------- probe_manager

def test_probe_manager_accepts_only_managers(tmp_path):
    # Чужой HTTP-сервис на порту: не менеджер.
    class Foreign(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    foreign = ThreadingHTTPServer(("127.0.0.1", 0), Foreign)
    foreign_thread = threading.Thread(target=foreign.serve_forever, daemon=True)
    foreign_thread.start()
    try:
        assert probe_manager("127.0.0.1", foreign.server_port, timeout=2.0) is None
    finally:
        foreign.shutdown()
        foreign.server_close()
        foreign_thread.join(timeout=2)

    # Настоящий менеджер: health-платформа с service-маркером.
    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    server, thread, base = _start_manager_server(tmp_path, manager)
    try:
        payload = probe_manager("127.0.0.1", server.server_port, timeout=2.0)
        assert payload is not None
        assert payload["service"] == MANAGER_SERVICE
        assert payload["pid"] == os.getpid()
        status = fetch_manager_status("127.0.0.1", server.server_port)
        assert status == {"running": False, "pid": None, "library": None,
                          "port": None, "url": None}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # Свободный порт: никто не отвечает.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    assert probe_manager("127.0.0.1", free_port, timeout=1.0) is None


# ---------------------------------------------------------------- stable manager address

def test_manager_root_always_serves_ui_and_gallery_redirects(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    library = registry.register("Активная", data_dir)

    manager = WorkerManager(registry)
    manager.process = _FakeProcess(777)
    manager.library = library
    manager.port = 8766

    server, thread, base = _start_manager_server(tmp_path, manager)
    try:
        # Корневой маршрут — интерфейс менеджера, даже при работающем worker.
        status, page, headers = _get_raw(base, "/")
        assert status == 200
        assert "менеджер библиотек" in page.lower()
        assert "Менеджер библиотек" in page

        # /gallery ведёт на worker.
        status, body, headers = _get_raw(base, "/gallery")
        assert status == 303
        assert headers["Location"] == "http://127.0.0.1:8766/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # Без worker /gallery показывает понятную страницу с возвратом в менеджер.
    manager._clear_worker()
    server, thread, base = _start_manager_server(tmp_path, manager)
    try:
        status, page, headers = _get_raw(base, "/gallery")
        assert status == 200
        assert "не открыта" in page
        assert 'href="/"' in page
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------- detach endpoint

def test_detach_endpoint_keeps_entry_without_deleting(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    db_path = data_dir / "imagevault.db"
    original = b"detach check"
    db_path.write_bytes(original)
    library = registry.register("Отключаемая", data_dir)

    manager = WorkerManager(registry)
    server, thread, base = _start_manager_server(tmp_path, manager)
    try:
        status, payload = _post(base, "/libraries/detach", {"library_id": library["id"]})
        assert status == 200
        assert payload["detached"] is True
        assert payload["library"]["id"] == library["id"]
        item = registry.get(library["id"])
        assert item is not None
        assert item["state"] == "detached"
        assert [entry["id"] for entry in registry.list_libraries()] == [library["id"]]
        # Ничего не удалено на диске.
        assert db_path.read_bytes() == original
        assert sorted(p.name for p in data_dir.iterdir()) == ["imagevault.db"]

        # Неизвестный id и пустой запрос — понятные ошибки.
        request = urllib.request.Request(
            base + "/libraries/detach",
            data=json.dumps({"library_id": "ghost"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 409
        assert "Unknown library id" in error.value.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_detach_of_active_library_stops_worker_then_detaches(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    library = registry.register("Активная", data_dir)

    manager = WorkerManager(registry)
    process = _FakeProcess(888)
    manager.process = process
    manager.library = library
    manager.port = None  # у фиктивного worker-а нет endpoint'а shutdown

    server, thread, base = _start_manager_server(tmp_path, manager)
    try:
        status, payload = _post(base, "/libraries/detach", {"library_id": library["id"]})
        assert status == 200
        assert payload["detached"] is True
        # Worker остановлен ДО изменения состояния.
        assert process.stopped is True
        assert manager.status()["running"] is False
        assert manager.status()["library"] is None
        assert registry.get(library["id"])["state"] == "detached"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_detach_of_active_library_failure_keeps_state(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    library = registry.register("Активная", data_dir)

    manager = WorkerManager(registry)
    manager.process = _NeverStopProcess(889)
    manager.library = library
    manager.port = None

    server, thread, base = _start_manager_server(tmp_path, manager)
    try:
        request = urllib.request.Request(
            base + "/libraries/detach",
            data=json.dumps({"library_id": library["id"]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 409
        # Состояние не изменено: worker не остановлен, запись подключена.
        assert registry.get(library["id"])["state"] == "connected"
        assert manager.status()["running"] is True
        status_code, status_payload = _get_raw(base, "/status")[:2]
        assert json.loads(status_payload)["library"]["id"] == library["id"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------- worker failure diagnostics

def test_startup_failure_message_lock_conflict_names_owner(tmp_path):
    data_dir = tmp_path / "library"
    logs = data_dir / "logs"
    logs.mkdir(parents=True)
    stderr_log = logs / "worker-stderr.log"
    stderr_log.write_text("Traceback...\nDatabaseInUseError boom\n", encoding="utf-8")
    # Реальный lock-файл: запертый NUL-байт, затем строка pid=N.
    (data_dir / "imagevault.db.lock").write_bytes(
        b"\x00" + f"pid={os.getpid()}\n".encode("ascii")
    )

    message = WorkerManager._startup_failure_message(0, data_dir, stderr_log)
    assert "pid" in message
    assert str(os.getpid()) in message
    assert "DatabaseInUseError boom" in message  # хвост stderr не скрыт

    # Устаревший lock-файл (владельца нет) не выдаёт себя за конфликт.
    (data_dir / "imagevault.db.lock").write_bytes(b"\x00pid=999999\n")
    message = WorkerManager._startup_failure_message(0, data_dir, stderr_log)
    assert "код 0" in message


def test_startup_failure_message_plain_failure(tmp_path):
    data_dir = tmp_path / "library"
    logs = data_dir / "logs"
    logs.mkdir(parents=True)
    stderr_log = logs / "worker-stderr.log"
    stderr_log.write_text("ImportError: no module named x\n", encoding="utf-8")

    message = WorkerManager._startup_failure_message(1, data_dir, stderr_log)
    assert "код 1" in message
    assert "ImportError" in message


def test_real_worker_reports_lock_owner_pid(tmp_path):
    """Реальный worker при занятой базе: код 0, но внятная причина с pid."""
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"placeholder database")
    library = registry.register("Занятая", data_dir)

    holder = DatabaseProcessLock(data_dir / "imagevault.db")
    holder.acquire()
    try:
        manager = WorkerManager(registry, startup_timeout=60)
        with pytest.raises(ManagerError) as error:
            manager.start(library["id"])
        message = str(error.value)
        assert "pid" in message
        assert str(os.getpid()) in message  # владелец блокировки — этот процесс
        stderr_log = data_dir / "logs" / "worker-stderr.log"
        assert stderr_log.is_file()  # stderr worker не потерян
        assert "DatabaseInUseError" in stderr_log.read_text(encoding="utf-8", errors="replace")
    finally:
        holder.release()


# ---------------------------------------------------------------- restore last library

def test_restore_last_library_empty_registry_starts_nothing(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    assert restore_last_library(manager, registry) is None
    assert manager.process is None


def test_restore_last_library_unavailable_directory_keeps_manager(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    library = registry.register("Пропадающая", data_dir)
    registry.mark_used(library["id"])
    data_dir.rmdir()

    manager = WorkerManager(registry)
    failure = restore_last_library(manager, registry)
    assert isinstance(failure, ManagerError)
    assert "unavailable" in str(failure)
    assert manager.process is None  # менеджер остаётся рабочим


# ---------------------------------------------------------------- serve(): single instance

def test_serve_attaches_to_running_manager_instead_of_second_instance(tmp_path, monkeypatch):
    # №59: домашний каталог — во временной области, не в реальном профиле.
    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "home-lib"))
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    server, thread, base = _start_manager_server(tmp_path, manager)
    host = "127.0.0.1"
    port = server.server_port
    try:
        # Второй запуск менеджера на том же порту: подключается и выходит.
        start = time.monotonic()
        serve(host, port, registry_dir=tmp_path / "other-registry", open_browser=False)
        assert time.monotonic() - start < 15.0
        # Первый экземпляр продолжает работать.
        payload = probe_manager(host, port, timeout=2.0)
        assert payload is not None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_serve_reports_foreign_port_occupant(tmp_path, monkeypatch):
    import socket

    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "home-lib"))
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        with pytest.raises(SystemExit) as exit_info:
            serve("127.0.0.1", port, registry_dir=tmp_path / "registry", open_browser=False)
        assert "занят" in str(exit_info.value)


# ---------------------------------------------------------------- exclusive port ownership

def test_exclusive_bind_rejects_second_server_while_first_serves(tmp_path):
    """Реальное поведение сокета: второй bind отклоняется, первый обслуживает."""
    from launcher.manager import _ExclusiveHTTPServer

    # Повторное использование адреса исключено на уровне класса.
    assert _ExclusiveHTTPServer.allow_reuse_address is False

    registry = LibraryRegistry(tmp_path / "settings")
    manager = WorkerManager(registry)
    handler = type("BindConflictHandler", (_ManagerHandler,), {"manager": manager})
    first = _ExclusiveHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=first.serve_forever, daemon=True)
    thread.start()
    port = first.server_port
    try:
        payload = probe_manager("127.0.0.1", port, timeout=2.0)
        assert payload is not None  # первый экземпляр слушает
        # Второй bind на тот же адрес и порт гарантированно завершается отказом.
        with pytest.raises(OSError):
            _ExclusiveHTTPServer(("127.0.0.1", port), handler)
        # Первый продолжает обслуживать /health после отказа второго.
        payload = probe_manager("127.0.0.1", port, timeout=2.0)
        assert payload is not None
    finally:
        first.shutdown()
        first.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------- second-launch race

def test_second_launch_waits_for_slow_restore_and_attaches(tmp_path, monkeypatch):
    """Второй запуск в окне восстановления дожидается /health и подключается."""
    import launcher.manager as manager_module

    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "home-lib"))
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    restore_started = threading.Event()

    def slow_restore(mgr, reg):
        restore_started.set()
        time.sleep(3.0)  # искусственная задержка восстановления библиотеки
        return None

    monkeypatch.setattr(manager_module, "restore_last_library", slow_restore)

    created_servers = []
    real_server_class = manager_module._ExclusiveHTTPServer

    class SpyServer(real_server_class):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_servers.append(self)

    monkeypatch.setattr(manager_module, "_ExclusiveHTTPServer", SpyServer)

    worker_inits = []
    real_init = manager_module.WorkerManager.__init__

    def counting_init(self, *args, **kwargs):
        worker_inits.append(self)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(manager_module.WorkerManager, "__init__", counting_init)

    registry_dir = tmp_path / "reg"
    host = "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        port = probe.getsockname()[1]

    first_thread = threading.Thread(
        target=serve, args=(host, port, registry_dir),
        kwargs={"open_browser": False}, daemon=True,
    )
    first_thread.start()
    assert restore_started.wait(timeout=5.0)
    time.sleep(0.3)  # первый держит lock, но порт ещё не открыт
    assert probe_manager(host, port, timeout=1.0) is None

    # Второй запуск попадает в это окно: он должен дождаться и подключиться.
    start = time.monotonic()
    serve(host, port, registry_dir=registry_dir, open_browser=False)
    elapsed = time.monotonic() - start
    assert elapsed < 20.0
    assert len(worker_inits) == 1  # второй worker не запускался
    assert probe_manager(host, port, timeout=2.0) is not None  # первый жив

    created_servers[0].shutdown()
    first_thread.join(timeout=10.0)
    assert not first_thread.is_alive()


def test_second_launch_reports_stuck_owner_after_timeout(tmp_path, monkeypatch):
    """Владелец блокировки жив, но /health так и не появился — понятная диагностика."""
    import launcher.manager as manager_module

    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "home-lib"))
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(manager_module, "MANAGER_JOIN_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(manager_module, "MANAGER_JOIN_POLL_SECONDS", 0.2)

    registry = LibraryRegistry(tmp_path / "reg")
    holder = ManagerLock(registry.directory)
    assert holder.acquire()  # имитируем первый менеджер до открытия порта
    host = "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        port = probe.getsockname()[1]
    try:
        with pytest.raises(SystemExit) as exit_info:
            serve(host, port, registry_dir=registry.directory, open_browser=False)
        message = str(exit_info.value)
        assert "pid" in message
        assert "не открыл порт" in message
    finally:
        holder.release()


# ---------------------------------------------------------------- app.py startup contract

def test_app_lifespan_lock_conflict_sets_startup_error(tmp_path):
    from fastapi.testclient import TestClient
    from app import create_app, STARTUP_ERROR_EXIT_CODE
    from config import Config

    assert STARTUP_ERROR_EXIT_CODE == 70
    cfg = Config(data_dir=tmp_path / "worker")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg)
    shutdown_calls = []
    app.state.request_shutdown = lambda: shutdown_calls.append(True)

    holder = DatabaseProcessLock(cfg.data_dir / "imagevault.db")
    holder.acquire()
    try:
        with pytest.raises(DatabaseInUseError):
            with TestClient(app):
                pass
        assert app.state.startup_error is not None
        assert "lock" in str(app.state.startup_error).lower()
        assert shutdown_calls == [True]  # worker просит shutdown сам
    finally:
        holder.release()