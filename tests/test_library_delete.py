"""PR #60: unregister и раскрытие папки для ручного удаления библиотек.

Сценарии: сохранность файлов при unregister, останов собственного worker,
отказ при ошибке остановки, открытие папки для исправной и пустой
библиотеки, отказ для каталога без БД, неизвестный id, подмена пути
клиентом, foreign DB lock (fail-closed), корень диска, домашний каталог,
сам ImageVault.lib, родительский каталог, symlink, junction/reparse,
ничего вне data_dir, параллельные операции. Физическое удаление
выполняет пользователь в файловом менеджере (Корзина); ImageVault в этом
потоке файлы не удаляет и запись в реестре не трогает. Все каталоги —
во временной области pytest; реальный профиль не трогаётся.
"""

import json
import os
import subprocess
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from launcher.delete import (
    ancestor_of_registered_refusal,
    ancestry_refusal,
    delete_refusal,
    eligibility_refusal,
)
from core.process_lock import (
    _windows_liveness,
    classify_lock_owner,
    pid_alive_fail_closed,
    windows_open_error_is_alive,
)
from launcher.home import HOME_ENV_VAR
from launcher.manager import (
    LibrarySafetyError,
    ManagerError,
    WorkerManager,
    _ManagerHandler,
)
from launcher.registry import LibraryRegistry

DB_BYTES = b"SQLite format 3\0" + b"\0" * 64


# ---------------------------------------------------------------- helpers

def _register(tmp_path, name, data_dir, with_db=True):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir.mkdir(parents=True, exist_ok=True)
    if with_db:
        (data_dir / "imagevault.db").write_bytes(DB_BYTES)
    item = registry.register(name, data_dir)
    return registry, item, data_dir


def _set_home_env(monkeypatch, tmp_path, home=None):
    """Isolate Path.home() and the home container inside tmp_path."""
    monkeypatch.setenv("HOME", str(home or tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(home or tmp_path / "home"))
    monkeypatch.setenv(HOME_ENV_VAR, str(home or tmp_path / "home") + "_container")
    # Этап 1: каталог settings.json — во временной области, не в реальном профиле.
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def _start_server(tmp_path, manager):
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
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
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        raw = error.read().decode("utf-8")
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, {"error": raw}


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _make_link(link, target):
    """Create a link (symlink, junction on Windows) for tests."""
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return "symlink"
    except OSError:
        pass
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
        )
        if result.returncode == 0:
            return "junction"
    return None


def _rewrite_data_dir(tmp_path, library_id, new_path):
    """Point a registry entry at an arbitrary stored path (bypasses
    register()'s resolve()), simulating on-disk link transformations."""
    registry_file = tmp_path / "settings" / "registry.json"
    data = json.loads(registry_file.read_text(encoding="utf-8"))
    for item in data["libraries"]:
        if item["id"] == library_id:
            item["data_dir"] = str(new_path)
    registry_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _live_foreign_pid():
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return process


def _foreign_lock(data_dir, pid):
    (data_dir / "imagevault.db.lock").write_bytes(b"\0pid=%d\n" % pid)


def _record_opens(monkeypatch):
    """Record file-manager opens instead of launching a real window."""
    opens: list[Path] = []
    monkeypatch.setattr(
        "launcher.manager._open_in_file_manager", lambda path: opens.append(Path(path))
    )
    return opens


class _FakeKernel32:
    """Drives _windows_liveness without a real process table.

    The entry points are plain functions stored as instance attributes
    (a bound method has no ``__dict__``), so the caller can assign
    argtypes/restype onto them exactly like onto real kernel32 entry
    points; the tests then assert those declarations exist and that
    handles are closed in every outcome branch.
    """

    FAKE_HANDLE = 1234

    def __init__(self, open_ok=True, exit_ok=True, exit_code=259, last_error=87):
        self.open_ok = open_ok
        self.exit_ok = exit_ok
        self.exit_code = exit_code
        self.last_error = last_error
        self.opened_pids = []
        self.queried_handles = []
        self.closed_handles = []

        def get_last_error():
            return self.last_error

        def open_process(access, inherit, pid):
            self.opened_pids.append(pid)
            return self.FAKE_HANDLE if self.open_ok else None

        def get_exit_code_process(handle, out_ptr):
            self.queried_handles.append(handle)
            if self.exit_ok:
                out_ptr._obj.value = self.exit_code
            return 1 if self.exit_ok else 0

        def close_handle(handle):
            self.closed_handles.append(handle)
            return 1

        self.GetLastError = get_last_error
        self.OpenProcess = open_process
        self.GetExitCodeProcess = get_exit_code_process
        self.CloseHandle = close_handle


def _patch_fake_kernel32(monkeypatch, fake):
    import ctypes
    from types import SimpleNamespace

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=fake), raising=False)


# ---------------------------------------------------------------- pure safety

def test_eligibility_rules(tmp_path):
    home = tmp_path
    with_db = tmp_path / "with-db"
    empty = tmp_path / "empty"
    loose = tmp_path / "loose"
    for directory in (with_db, empty, loose):
        directory.mkdir()
    (with_db / "imagevault.db").write_bytes(DB_BYTES)
    (loose / "keep.txt").write_text("x", encoding="utf-8")

    assert eligibility_refusal(with_db) is None
    assert eligibility_refusal(empty) is None
    assert "не пуст" in eligibility_refusal(loose)
    assert "не существует" in eligibility_refusal(tmp_path / "missing")


def test_ancestry_refuses_drive_root_home_and_container(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    home = Path(os.environ["HOME"])
    container = Path(os.environ[HOME_ENV_VAR])
    assert "корень диска" in ancestry_refusal(
        Path("C:\\") if os.name == "nt" else Path("/")
    )
    assert "домашний каталог" in ancestry_refusal(home)
    assert "контейнер" in ancestry_refusal(container)


def test_ancestor_of_registered_refusal(tmp_path):
    outer = tmp_path
    inside = tmp_path / "lib1"
    # Родственный каталог — сосед tmp_path, а не его потомок.
    unrelated = tmp_path.parent / "unrelated-lib"
    assert "другие зарегистрированные" in ancestor_of_registered_refusal(outer, [inside])
    assert ancestor_of_registered_refusal(outer, [unrelated]) is None


# ---------------------------------------------------------------- unregister

def test_unregister_inactive_keeps_files(tmp_path):
    registry, item, data_dir = _register(tmp_path, "KeepMe", tmp_path / "keepme")
    manager = WorkerManager(registry)
    result = manager.unregister(item["id"])
    assert result["unregistered"] is True and result["files_kept"] is True
    assert registry.get(item["id"]) is None
    assert (data_dir / "imagevault.db").is_file()


def test_unregister_active_stops_owned_worker(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Active", tmp_path / "active")
    manager = WorkerManager(registry)

    events = []

    class _FakeProcess:
        pid = 4242

        def poll(self):
            return None

    manager.process = _FakeProcess()
    manager.library = item
    manager.port = 8765

    def fake_stop():
        events.append("stopped")
        manager.process = None
        manager.library = None
        return {"running": False}

    manager._stop_unlocked = fake_stop
    manager.unregister(item["id"])
    assert events == ["stopped"]
    assert registry.get(item["id"]) is None
    assert (data_dir / "imagevault.db").is_file()


def test_unregister_stop_failure_keeps_everything(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Sticky", tmp_path / "sticky")
    manager = WorkerManager(registry)

    class _FakeProcess:
        pid = 4243

        def poll(self):
            return None

    manager.process = _FakeProcess()
    manager.library = item
    manager.port = 8765

    def failing_stop():
        raise ManagerError("Worker is still alive after terminate/kill")

    manager._stop_unlocked = failing_stop
    with pytest.raises(ManagerError, match="still alive"):
        manager.unregister(item["id"])
    assert registry.get(item["id"]) is not None  # запись не тронута
    assert (data_dir / "imagevault.db").is_file()
    assert manager.process is not None


def test_unregister_unknown_id(tmp_path):
    registry, _item, _dir = _register(tmp_path, "One", tmp_path / "one")
    manager = WorkerManager(registry)
    with pytest.raises(ManagerError, match="Unknown library id"):
        manager.unregister("no-such-id")


# ---------------------------------------------------------------- open-folder

def test_open_folder_opens_and_keeps_files(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "ToReveal", tmp_path / "toreveal")
    manager = WorkerManager(registry)
    result = manager.open_folder(item["id"], "ToReveal")
    assert result["opened"] is True and result["files_kept"] is True
    assert result["path"] == str(data_dir)
    assert opens == [data_dir]
    # Файлы и запись не тронуты: физическое удаление делает пользователь.
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


def test_open_folder_empty_library(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "Fresh", tmp_path / "fresh", with_db=False)
    manager = WorkerManager(registry)
    result = manager.open_folder(item["id"], "Fresh")
    assert result["opened"] is True
    assert opens == [data_dir]
    assert data_dir.is_dir()


def test_open_folder_stops_owned_worker(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "Running", tmp_path / "running")
    manager = WorkerManager(registry)

    events = []

    class _FakeProcess:
        pid = 4343

        def poll(self):
            return None

    manager.process = _FakeProcess()
    manager.library = item
    manager.port = 8765

    def fake_stop():
        events.append("stopped")
        manager.process = None
        manager.library = None
        return {"running": False}

    manager._stop_unlocked = fake_stop
    result = manager.open_folder(item["id"], "Running")
    assert result["opened"] is True
    assert events == ["stopped"]  # worker остановлен ДО открытия папки
    assert opens == [data_dir]


def test_open_folder_nonempty_without_db_refused(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "Loose", tmp_path / "loose", with_db=False)
    (data_dir / "keep.txt").write_text("x", encoding="utf-8")
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="не пуст"):
        manager.open_folder(item["id"], "Loose")
    assert opens == []
    assert (data_dir / "keep.txt").read_text(encoding="utf-8") == "x"
    assert registry.get(item["id"]) is not None


def test_open_folder_confirm_name_required_and_exact(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "Exact", tmp_path / "exact")
    manager = WorkerManager(registry)
    with pytest.raises(ManagerError, match="confirm_name"):
        manager.open_folder(item["id"], "wrong-name")
    with pytest.raises(ManagerError, match="confirm_name"):
        manager.open_folder(item["id"], None)
    assert opens == []
    assert data_dir.is_dir()
    assert registry.get(item["id"]) is not None


def test_open_folder_refuses_home_directory(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    home = Path(os.environ["HOME"])
    registry, item, data_dir = _register(tmp_path, "HomeLib", home)
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="домашний каталог"):
        manager.open_folder(item["id"], "HomeLib")
    assert (data_dir / "imagevault.db").is_file()


def test_open_folder_refuses_container_itself(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    container = Path(os.environ[HOME_ENV_VAR])
    registry, item, data_dir = _register(tmp_path, "Container", container)
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="контейнер"):
        manager.open_folder(item["id"], "Container")
    assert container.is_dir()


def test_open_folder_refuses_parent_of_other_library(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    outer_dir = tmp_path / "outer"
    registry, outer_item, _ = _register(tmp_path, "Outer", outer_dir)
    _register(tmp_path, "Inner", outer_dir / "inner")
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="другие зарегистрированные"):
        manager.open_folder(outer_item["id"], "Outer")
    assert (outer_dir / "imagevault.db").is_file()
    assert (outer_dir / "inner" / "imagevault.db").is_file()


def test_open_folder_symlinked_library_dir_refused(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    real = tmp_path / "real"
    registry, item, _ = _register(tmp_path, "Linked", real)
    link = tmp_path / "link"
    kind = _make_link(link, real)
    if kind is None:
        pytest.skip("links unavailable in this environment")
    _rewrite_data_dir(tmp_path, item["id"], link)
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="компонент пути"):
        manager.open_folder(item["id"], "Linked")
    assert (real / "imagevault.db").is_file()  # цель цела
    assert link.is_symlink() or link.exists()


def test_open_folder_junction_library_dir_refused(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("junctions are a Windows concept")
    _set_home_env(monkeypatch, tmp_path)
    real = tmp_path / "real"
    registry, item, _ = _register(tmp_path, "Junctioned", real)
    junction = tmp_path / "junction"
    if _make_link(junction, real) != "junction":
        pytest.skip("mklink /J unavailable")
    _rewrite_data_dir(tmp_path, item["id"], junction)
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="компонент пути"):
        manager.open_folder(item["id"], "Junctioned")
    assert (real / "imagevault.db").is_file()


def test_open_folder_foreign_db_lock_refused_with_pid(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "Locked", tmp_path / "locked")
    manager = WorkerManager(registry)
    foreign = _live_foreign_pid()
    try:
        _foreign_lock(data_dir, foreign.pid)
        with pytest.raises(ManagerError, match=f"pid {foreign.pid}"):
            manager.open_folder(item["id"], "Locked")
        assert opens == []
        assert (data_dir / "imagevault.db").is_file()
        assert registry.get(item["id"]) is not None
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)
    # Устаревший lock (владелец уже мёртв) действию не мешает.
    _foreign_lock(data_dir, foreign.pid)
    result = manager.open_folder(item["id"], "Locked")
    assert result["opened"] is True
    assert opens == [data_dir]


def test_open_folder_file_manager_failure_keeps_everything(tmp_path, monkeypatch):
    registry, item, data_dir = _register(tmp_path, "NoExplorer", tmp_path / "noexplorer")
    manager = WorkerManager(registry)

    def failing_open(path):
        raise OSError("file manager unavailable")

    monkeypatch.setattr("launcher.manager._open_in_file_manager", failing_open)
    with pytest.raises(ManagerError, match="файловом менеджере"):
        manager.open_folder(item["id"], "NoExplorer")
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


def test_open_folder_lock_with_manager_pid_refuses(tmp_path, monkeypatch):
    # Финальное ревью, пункт 2: PID самого менеджера — не исключение.
    # Менеджер и его worker — разные процессы; процесс менеджера жив,
    # поэтому любая обнаруженная запись owner обязана отказать.
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "SelfLock", tmp_path / "selflock")
    manager = WorkerManager(registry)
    _foreign_lock(data_dir, os.getpid())
    with pytest.raises(ManagerError, match=f"pid {os.getpid()}"):
        manager.open_folder(item["id"], "SelfLock")
    assert opens == []
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


def test_open_folder_posix_refuses_without_file_manager(tmp_path, monkeypatch):
    # Финальное ревью, пункт 3: POSIX не поддерживается — xdg-open не
    # запускается, ошибка понятная, файлы и запись не тронуты.
    if os.name == "nt":
        pytest.skip("Windows-only reveal")
    registry, item, data_dir = _register(tmp_path, "PosixNo", tmp_path / "posixno")
    manager = WorkerManager(registry)
    launched = []
    monkeypatch.setattr(
        "launcher.manager.subprocess.Popen", lambda *a, **k: launched.append((a, k))
    )
    with pytest.raises(ManagerError, match="только в Windows"):
        manager.open_folder(item["id"], "PosixNo")
    assert launched == []  # ни один файловый менеджер не запущен
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


def test_open_folder_does_not_delete_anything(tmp_path, monkeypatch):
    # Повторное ревью PR #60: ImageVault сам файлы не удаляет. Даже если
    # в дереве библиотеки есть junction во внешний мир, поток только
    # открывает папку: всё вне data_dir остаётся нетронутым.
    opens = _record_opens(monkeypatch)
    root = tmp_path / "lib"
    root.mkdir()
    (root / "inside.txt").write_text("i", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k", encoding="utf-8")
    kind = _make_link(root / "linked", outside)
    if kind is None:
        pytest.skip("links unavailable in this environment")
    registry, item, data_dir = _register(tmp_path, "Reveal", root)
    manager = WorkerManager(registry)
    result = manager.open_folder(item["id"], "Reveal")
    assert result["opened"] is True
    assert opens == [root]
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "k"
    assert (root / "inside.txt").exists()
    assert registry.get(item["id"]) is not None  # запись ждёт ручного unregister


# ---------------------------------------------------------------- HTTP API

def test_http_unregister_endpoint(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "HttpUnreg", tmp_path / "httpunreg")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(base, "/libraries/unregister", {"library_id": item["id"]})
        assert status == 200
        assert payload["unregistered"] is True and payload["files_kept"] is True
        assert registry.get(item["id"]) is None
        assert (data_dir / "imagevault.db").is_file()
    finally:
        _stop(server, thread)


def test_http_open_folder_safety_refusal_is_422(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "HttpLoose", tmp_path / "httploose", with_db=False)
    (data_dir / "keep.txt").write_text("x", encoding="utf-8")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(
            base, "/libraries/open-folder",
            {"library_id": item["id"], "confirm_name": "HttpLoose"},
        )
        assert status == 422
        assert payload["kind"] == "safety"
        assert (data_dir / "keep.txt").exists()
    finally:
        _stop(server, thread)


def test_http_open_folder_failure_is_409(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "HttpFileErr", tmp_path / "httpfileerr")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)

    def failing_open(path):
        raise OSError("disk on fire")

    monkeypatch.setattr("launcher.manager._open_in_file_manager", failing_open)
    try:
        status, payload = _post(
            base, "/libraries/open-folder",
            {"library_id": item["id"], "confirm_name": "HttpFileErr"},
        )
        assert status == 409
        assert (data_dir / "imagevault.db").is_file()
        assert registry.get(item["id"]) is not None
    finally:
        _stop(server, thread)


def test_http_open_folder_requires_confirm_name(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "NoConfirm", tmp_path / "noconfirm")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(base, "/libraries/open-folder", {"library_id": item["id"]})
        assert status == 409
        assert "confirm_name" in payload["error"]
        assert data_dir.is_dir()
    finally:
        _stop(server, thread)


def test_http_open_folder_ignores_client_supplied_path(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Trusted", tmp_path / "trusted")
    impostor = tmp_path / "impostor"
    impostor.mkdir()
    (impostor / "precious.txt").write_text("do not delete", encoding="utf-8")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(
            base, "/libraries/open-folder",
            {"library_id": item["id"], "confirm_name": "Trusted",
             "data_dir": str(impostor)},
        )
        assert status == 200
        assert payload["opened"] is True
        assert payload["path"] == str(data_dir)  # путь только из реестра
        assert opens == [data_dir]
        assert (impostor / "precious.txt").exists()  # подмена не сработала
        assert registry.get(item["id"]) is not None  # запись не тронута
    finally:
        _stop(server, thread)


def test_http_foreign_lock_conflict_is_409_with_pid(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "HttpLocked", tmp_path / "httplocked")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    foreign = _live_foreign_pid()
    try:
        _foreign_lock(data_dir, foreign.pid)
        status, payload = _post(
            base, "/libraries/open-folder",
            {"library_id": item["id"], "confirm_name": "HttpLocked"},
        )
        assert status == 409
        assert str(foreign.pid) in payload["error"]
        assert (data_dir / "imagevault.db").is_file()
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)
        _stop(server, thread)


def test_http_concurrent_open_folder_serialises(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Race", tmp_path / "race")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait(timeout=5)
        results.append(
            _post(base, "/libraries/open-folder",
                  {"library_id": item["id"], "confirm_name": "Race"})
        )

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread_ in threads:
        thread_.start()
    for thread_ in threads:
        thread_.join(timeout=15)
    try:
        # Оба запроса успешны и сериализованы: удаление делает пользователь,
        # гонки «единственного победителя» больше нет.
        statuses = sorted(status for status, _ in results)
        assert statuses == [200, 200], f"оба запроса должны пройти: {results}"
        assert len(opens) == 2
        assert (data_dir / "imagevault.db").is_file()
        assert registry.get(item["id"]) is not None
    finally:
        _stop(server, thread)


# ---------------------------------------------------------------- review A: fail-closed lock

def test_classify_lock_owner_states(tmp_path):
    lock = tmp_path / "imagevault.db.lock"
    assert classify_lock_owner(lock) == ("missing", None)
    lock.write_bytes(b"\0pid=42\n")
    assert classify_lock_owner(lock) == ("owner", 42)
    lock.write_bytes(b"\0")
    assert classify_lock_owner(lock) == ("empty", None)
    lock.write_bytes(b"\0pid=abc\n")
    assert classify_lock_owner(lock) == ("invalid", None)
    blocker = tmp_path / "blocked.lock"
    blocker.mkdir()  # open() on a directory -> OSError -> unreadable
    assert classify_lock_owner(blocker) == ("unreadable", None)


def test_windows_open_error_mapping():
    assert windows_open_error_is_alive(5) is True    # ERROR_ACCESS_DENIED
    assert windows_open_error_is_alive(87) is False  # ERROR_INVALID_PARAMETER
    assert windows_open_error_is_alive(998) is None  # inconclusive


def test_windows_liveness_classification_and_declarations(monkeypatch):
    # Финальное ревью, пункт 1: pointer-sized HANDLE, argtypes/restype
    # объявлены явно, классификация результатов корректна.
    import ctypes
    from ctypes import wintypes

    fake = _FakeKernel32(exit_ok=True, exit_code=259)
    _patch_fake_kernel32(monkeypatch, fake)
    assert _windows_liveness(4242) == "alive"
    assert fake.opened_pids == [4242]
    assert fake.queried_handles == [_FakeKernel32.FAKE_HANDLE]
    assert fake.closed_handles == [_FakeKernel32.FAKE_HANDLE]
    # Объявления действительно существуют (а не дефолтный c_int).
    assert len(fake.OpenProcess.argtypes) == 3
    assert fake.OpenProcess.restype is wintypes.HANDLE
    assert len(fake.GetExitCodeProcess.argtypes) == 2
    assert fake.GetExitCodeProcess.restype is wintypes.BOOL
    assert len(fake.CloseHandle.argtypes) == 1
    assert fake.CloseHandle.restype is wintypes.BOOL


def test_windows_liveness_finished_process_is_dead(monkeypatch):
    fake = _FakeKernel32(exit_ok=True, exit_code=0)
    _patch_fake_kernel32(monkeypatch, fake)
    assert _windows_liveness(7) == "dead"
    # HANDLE закрыт даже на успешной ветке.
    assert fake.closed_handles == [_FakeKernel32.FAKE_HANDLE]


def test_windows_liveness_get_exit_code_error_is_unknown(monkeypatch):
    # Финальное ревью, пункт 1: ошибка GetExitCodeProcess — это unknown,
    # а не dead; HANDLE закрыт в finally.
    fake = _FakeKernel32(exit_ok=False)
    _patch_fake_kernel32(monkeypatch, fake)
    assert _windows_liveness(7) == "unknown"
    assert fake.queried_handles == [_FakeKernel32.FAKE_HANDLE]
    assert fake.closed_handles == [_FakeKernel32.FAKE_HANDLE]


def test_windows_liveness_open_failure_mapping(monkeypatch):
    alive = _FakeKernel32(open_ok=False, last_error=5)
    _patch_fake_kernel32(monkeypatch, alive)
    assert _windows_liveness(7) == "alive"  # ERROR_ACCESS_DENIED
    assert alive.queried_handles == [] and alive.closed_handles == []

    dead = _FakeKernel32(open_ok=False, last_error=87)
    _patch_fake_kernel32(monkeypatch, dead)
    assert _windows_liveness(7) == "dead"  # ERROR_INVALID_PARAMETER

    unknown = _FakeKernel32(open_ok=False, last_error=998)
    _patch_fake_kernel32(monkeypatch, unknown)
    assert _windows_liveness(7) == "unknown"  # не доказывает отсутствие


def test_pid_alive_fail_closed_dispatches_windows(monkeypatch):
    # nt-ветка маршрутизируется через _windows_liveness; результат
    # «unknown» никуда не превращается в «dead».
    import core.process_lock as process_lock

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(process_lock, "_windows_liveness", lambda pid: "unknown")
    assert process_lock.pid_alive_fail_closed(4242) == "unknown"


def test_pid_alive_fail_closed_self_and_reaped():
    assert pid_alive_fail_closed(os.getpid()) == "alive"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        assert pid_alive_fail_closed(child.pid) == "alive"
    finally:
        child.terminate()
        child.wait(timeout=5)
    assert pid_alive_fail_closed(child.pid) == "dead"


def test_pid_alive_fail_closed_eperm_is_not_death(monkeypatch):
    # Замечание A, пункт 3: POSIX EPERM — не доказательство смерти.
    monkeypatch.setattr(os, "name", "posix")

    def raise_perm(pid, sig):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(os, "kill", raise_perm)
    assert pid_alive_fail_closed(123) == "alive"

    def raise_lookup(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", raise_lookup)
    assert pid_alive_fail_closed(123) == "dead"

    def raise_other(pid, sig):
        raise OSError("inconclusive")

    monkeypatch.setattr(os, "kill", raise_other)
    assert pid_alive_fail_closed(123) == "unknown"


def test_open_folder_unknown_lock_state_refuses(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Mystery", tmp_path / "mystery")
    manager = WorkerManager(registry)
    lock = data_dir / "imagevault.db.lock"
    # Пустой lock без pid-маркера: владелец мог быть в процессе захвата.
    lock.write_bytes(b"\0")
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.open_folder(item["id"], "Mystery")
    # Нечитаемый pid.
    lock.write_bytes(b"\0pid=??\n")
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.open_folder(item["id"], "Mystery")
    # Невозможно прочитать сам lock-файл (каталог на месте файла).
    lock.unlink()
    lock.mkdir()
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.open_folder(item["id"], "Mystery")
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


def test_open_folder_unknown_liveness_refuses(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Ghost", tmp_path / "ghost")
    manager = WorkerManager(registry)
    (data_dir / "imagevault.db.lock").write_bytes(b"\0pid=4242\n")
    monkeypatch.setattr("launcher.manager.pid_alive_fail_closed", lambda pid: "unknown")
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.open_folder(item["id"], "Ghost")
    monkeypatch.setattr("launcher.manager.pid_alive_fail_closed", lambda pid: "alive")
    with pytest.raises(ManagerError, match="pid 4242"):
        manager.open_folder(item["id"], "Ghost")
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


# ---------------------------------------------------------------- review B: TOCTOU
#
# Повторное ревью сняло саму причину: ImageVault больше не обходит дерево
# сам. Поток «Удалить с диска» только валидирует путь и открывает папку в
# файловом менеджере; физическое удаление выполняет пользователь (Корзина),
# поэтому подмена компонента между lstat и scandir больше не может
# перенаправить серверное удаление. Сохранность всего вне data_dir
# доказывает test_open_folder_does_not_delete_anything выше.


# ---------------------------------------------------------------- review C: exact confirm

def test_open_folder_confirm_name_requires_exact_match(tmp_path, monkeypatch):
    opens = _record_opens(monkeypatch)
    registry, item, data_dir = _register(tmp_path, "Exact", tmp_path / "exact")
    manager = WorkerManager(registry)
    for bad in ("Exact ", " Exact", "Exact  ", "exact"):
        with pytest.raises(ManagerError, match="confirm_name"):
            manager.open_folder(item["id"], bad)
    assert opens == []
    assert data_dir.is_dir()
    assert registry.get(item["id"]) is not None
    result = manager.open_folder(item["id"], "Exact")
    assert result["opened"] is True