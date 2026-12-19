"""PR #60: unregister и безопасное физическое удаление библиотек.

Сценарии из раздела 6 плана: сохранность файлов при unregister, останов
собственного worker, отказ при ошибке остановки, удаление корректной и
пустой библиотеки, отказ для каталога без БД, неизвестный id, подмена
пути клиентом, foreign DB lock, корень диска, домашний каталог, сам
ImageVault.lib, родительский каталог, symlink, junction/reparse,
ошибка rmtree, ошибка forget() после rmtree, оригиналы вне data_dir,
параллельные операции. Все каталоги — во временной области pytest;
реальный профиль и реальные библиотеки не трогаются.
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
    safe_rmtree,
)
from core.process_lock import (
    classify_lock_owner,
    pid_alive_fail_closed,
    windows_open_error_is_alive,
)
from launcher.home import HOME_ENV_VAR
from launcher.manager import (
    LibraryFileError,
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


def test_safe_rmtree_removes_tree(tmp_path):
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("a", encoding="utf-8")
    (root / "sub" / "b.txt").write_text("b", encoding="utf-8")
    safe_rmtree(root)
    assert not root.exists()


def test_safe_rmtree_does_not_follow_links(tmp_path):
    root = tmp_path / "tree"
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    (root).mkdir()
    (root / "inside.txt").write_text("i", encoding="utf-8")
    (outside / "keep.txt").write_text("k", encoding="utf-8")
    kind = _make_link(root / "linked", outside)
    if kind is None:
        pytest.skip("links unavailable in this environment")
    safe_rmtree(root)
    assert not root.exists()
    # Оригиналы вне data_dir целы: ссылка удалена как лист, не пройденная.
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "k"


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


# ---------------------------------------------------------------- delete

def test_delete_valid_library(tmp_path):
    registry, item, data_dir = _register(tmp_path, "ToDelete", tmp_path / "todelete")
    manager = WorkerManager(registry)
    result = manager.delete(item["id"], "ToDelete")
    assert result["deleted"] is True and result["unregistered"] is True
    assert not data_dir.exists()
    assert registry.get(item["id"]) is None


def test_delete_empty_library(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Fresh", tmp_path / "fresh", with_db=False)
    manager = WorkerManager(registry)
    result = manager.delete(item["id"], "Fresh")
    assert result["deleted"] is True
    assert not data_dir.exists()


def test_delete_nonempty_without_db_refused(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Loose", tmp_path / "loose", with_db=False)
    (data_dir / "keep.txt").write_text("x", encoding="utf-8")
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="не пуст"):
        manager.delete(item["id"], "Loose")
    assert (data_dir / "keep.txt").read_text(encoding="utf-8") == "x"
    assert registry.get(item["id"]) is not None


def test_delete_confirm_name_required_and_exact(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Exact", tmp_path / "exact")
    manager = WorkerManager(registry)
    with pytest.raises(ManagerError, match="confirm_name"):
        manager.delete(item["id"], "wrong-name")
    with pytest.raises(ManagerError, match="confirm_name"):
        manager.delete(item["id"], None)
    assert data_dir.is_dir()
    assert registry.get(item["id"]) is not None


def test_delete_refuses_home_directory(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    home = Path(os.environ["HOME"])
    registry, item, data_dir = _register(tmp_path, "HomeLib", home)
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="домашний каталог"):
        manager.delete(item["id"], "HomeLib")
    assert (data_dir / "imagevault.db").is_file()


def test_delete_refuses_container_itself(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    container = Path(os.environ[HOME_ENV_VAR])
    registry, item, data_dir = _register(tmp_path, "Container", container)
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="контейнер"):
        manager.delete(item["id"], "Container")
    assert container.is_dir()


def test_delete_refuses_parent_of_other_library(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    outer_dir = tmp_path / "outer"
    registry, outer_item, _ = _register(tmp_path, "Outer", outer_dir)
    _register(tmp_path, "Inner", outer_dir / "inner")
    manager = WorkerManager(registry)
    with pytest.raises(LibrarySafetyError, match="другие зарегистрированные"):
        manager.delete(outer_item["id"], "Outer")
    assert (outer_dir / "imagevault.db").is_file()
    assert (outer_dir / "inner" / "imagevault.db").is_file()


def test_delete_symlinked_library_dir_refused(tmp_path, monkeypatch):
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
        manager.delete(item["id"], "Linked")
    assert (real / "imagevault.db").is_file()  # цель цела
    assert link.is_symlink() or link.exists()


def test_delete_junction_library_dir_refused(tmp_path, monkeypatch):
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
        manager.delete(item["id"], "Junctioned")
    assert (real / "imagevault.db").is_file()


def test_delete_foreign_db_lock_refused_with_pid(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Locked", tmp_path / "locked")
    manager = WorkerManager(registry)
    foreign = _live_foreign_pid()
    try:
        _foreign_lock(data_dir, foreign.pid)
        with pytest.raises(ManagerError, match=f"pid {foreign.pid}"):
            manager.delete(item["id"], "Locked")
        assert (data_dir / "imagevault.db").is_file()
        assert registry.get(item["id"]) is not None
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)
    # Устаревший lock (владелец уже мёртв) удалению не мешает.
    _foreign_lock(data_dir, foreign.pid)
    result = manager.delete(item["id"], "Locked")
    assert result["deleted"] is True


def test_delete_rmtree_failure_keeps_registry_entry(tmp_path, monkeypatch):
    registry, item, data_dir = _register(tmp_path, "RmtreeFail", tmp_path / "rmfail")
    manager = WorkerManager(registry)

    def exploding_rmtree(root):
        raise OSError("access denied on a child file")

    monkeypatch.setattr("launcher.manager.safe_rmtree", exploding_rmtree)
    with pytest.raises(LibraryFileError, match="Запись в реестре сохранена"):
        manager.delete(item["id"], "RmtreeFail")
    assert registry.get(item["id"]) is not None


def test_delete_forget_failure_reports_partial_result(tmp_path, monkeypatch):
    registry, item, data_dir = _register(tmp_path, "Partial", tmp_path / "partial")
    manager = WorkerManager(registry)

    def failing_forget(library_id):
        raise OSError("registry busy")

    monkeypatch.setattr(manager.registry, "forget", failing_forget)
    result = manager.delete(item["id"], "Partial")
    assert result["deleted"] is True
    assert result["unregistered"] is False
    assert "Каталог уже удалён" in result["warning"]
    assert not data_dir.exists()
    # Устаревшая запись осталась и может быть очищена повторным unregister.
    assert registry.get(item["id"]) is not None
    monkeypatch.undo()
    cleaned = manager.unregister(item["id"])
    assert cleaned["unregistered"] is True


def test_delete_does_not_touch_originals_outside_data_dir(tmp_path):
    originals = tmp_path / "originals"
    (originals / "fotos").mkdir(parents=True)
    (originals / "fotos" / "one.jpg").write_bytes(b"jpeg-bytes")
    registry, item, data_dir = _register(tmp_path, "WithOriginals", tmp_path / "withorig")
    manager = WorkerManager(registry)
    manager.delete(item["id"], "WithOriginals")
    assert not data_dir.exists()
    assert (originals / "fotos" / "one.jpg").read_bytes() == b"jpeg-bytes"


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


def test_http_delete_safety_refusal_is_422(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "HttpLoose", tmp_path / "httploose", with_db=False)
    (data_dir / "keep.txt").write_text("x", encoding="utf-8")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(
            base, "/libraries/delete",
            {"library_id": item["id"], "confirm_name": "HttpLoose"},
        )
        assert status == 422
        assert payload["kind"] == "safety"
        assert (data_dir / "keep.txt").exists()
    finally:
        _stop(server, thread)


def test_http_delete_file_error_is_500(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "HttpFileErr", tmp_path / "httpfileerr")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)

    def exploding_rmtree(root):
        raise OSError("disk on fire")

    monkeypatch.setattr("launcher.manager.safe_rmtree", exploding_rmtree)
    try:
        status, payload = _post(
            base, "/libraries/delete",
            {"library_id": item["id"], "confirm_name": "HttpFileErr"},
        )
        assert status == 500
        assert payload["kind"] == "file"
        assert registry.get(item["id"]) is not None
    finally:
        _stop(server, thread)


def test_http_delete_requires_confirm_name(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "NoConfirm", tmp_path / "noconfirm")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(base, "/libraries/delete", {"library_id": item["id"]})
        assert status == 409
        assert "confirm_name" in payload["error"]
        assert data_dir.is_dir()
    finally:
        _stop(server, thread)


def test_http_delete_ignores_client_supplied_path(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Trusted", tmp_path / "trusted")
    impostor = tmp_path / "impostor"
    impostor.mkdir()
    (impostor / "precious.txt").write_text("do not delete", encoding="utf-8")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    try:
        status, payload = _post(
            base, "/libraries/delete",
            {"library_id": item["id"], "confirm_name": "Trusted",
             "data_dir": str(impostor)},
        )
        assert status == 200
        assert payload["deleted"] is True
        assert not data_dir.exists()          # удалён путь из реестра
        assert (impostor / "precious.txt").exists()  # подмена не сработала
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
            base, "/libraries/delete",
            {"library_id": item["id"], "confirm_name": "HttpLocked"},
        )
        assert status == 409
        assert str(foreign.pid) in payload["error"]
        assert (data_dir / "imagevault.db").is_file()
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)
        _stop(server, thread)


def test_http_concurrent_delete_has_single_winner(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Race", tmp_path / "race")
    manager = WorkerManager(registry)
    server, thread, base = _start_server(tmp_path, manager)
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait(timeout=5)
        results.append(
            _post(base, "/libraries/delete",
                  {"library_id": item["id"], "confirm_name": "Race"})
        )

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread_ in threads:
        thread_.start()
    for thread_ in threads:
        thread_.join(timeout=15)
    try:
        statuses = sorted(status for status, _ in results)
        assert statuses == [200, 409], f"ожидался один победитель: {results}"
        assert not data_dir.exists()
        assert registry.get(item["id"]) is None
        assert registry.list_libraries() == []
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


def test_delete_unknown_lock_state_refuses(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Mystery", tmp_path / "mystery")
    manager = WorkerManager(registry)
    lock = data_dir / "imagevault.db.lock"
    # Пустой lock без pid-маркера: владелец мог быть в процессе захвата.
    lock.write_bytes(b"\0")
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.delete(item["id"], "Mystery")
    # Нечитаемый pid.
    lock.write_bytes(b"\0pid=??\n")
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.delete(item["id"], "Mystery")
    # Невозможно прочитать сам lock-файл (каталог на месте файла).
    lock.unlink()
    lock.mkdir()
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.delete(item["id"], "Mystery")
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


def test_delete_unknown_liveness_refuses(tmp_path, monkeypatch):
    _set_home_env(monkeypatch, tmp_path)
    registry, item, data_dir = _register(tmp_path, "Ghost", tmp_path / "ghost")
    manager = WorkerManager(registry)
    (data_dir / "imagevault.db.lock").write_bytes(b"\0pid=4242\n")
    monkeypatch.setattr("launcher.manager.pid_alive_fail_closed", lambda pid: "unknown")
    with pytest.raises(ManagerError, match="не удалось достоверно определить"):
        manager.delete(item["id"], "Ghost")
    monkeypatch.setattr("launcher.manager.pid_alive_fail_closed", lambda pid: "alive")
    with pytest.raises(ManagerError, match="pid 4242"):
        manager.delete(item["id"], "Ghost")
    assert (data_dir / "imagevault.db").is_file()
    assert registry.get(item["id"]) is not None


# ---------------------------------------------------------------- review B: TOCTOU

def test_safe_rmtree_refuses_link_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep.txt").write_text("k", encoding="utf-8")
    link = tmp_path / "link"
    kind = _make_link(link, real)
    if kind is None:
        pytest.skip("links unavailable in this environment")
    with pytest.raises(OSError):
        safe_rmtree(link)
    # Цель цела: ссылка удалена как лист, содержимое не затронуто.
    assert (real / "keep.txt").read_text(encoding="utf-8") == "k"


def test_safe_rmtree_posix_swap_fails_closed(tmp_path, monkeypatch):
    # Замечание B, пункт 6: детерминированная имитация подмены компонента
    # между классификацией и открытием. На POSIX O_NOFOLLOW-отказ делает
    # обход структурно защищённым: подменённая ссылка роняет open (ELOOP).
    if os.name == "nt":
        pytest.skip("fd-pinned POSIX traversal")
    root = tmp_path / "lib"
    root.mkdir()
    child = root / "child"
    child.mkdir()
    (child / "f.txt").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k", encoding="utf-8")

    real_open = os.open
    swapped = {"done": False}

    def swapping_open(file, flags, *args, **kwargs):
        p = Path(file)
        if not swapped["done"] and p.name == "child" and "dir_fd" in kwargs:
            swapped["done"] = True
            (child / "f.txt").unlink()
            child.rmdir()
            os.symlink(str(outside), str(child))
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(OSError):
        safe_rmtree(root)
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "k"


def test_safe_rmtree_windows_residual_swap_window(tmp_path, monkeypatch):
    # Замечание B, пункты 5–6: честно фиксируем остаточное окно Windows.
    # Подмена между повторной проверкой и scandir на Windows
    # не обнаруживается (path-based stdlib без handle); обход следует за
    # подменённым junction, и повторная проверка на обратном проходе
    # роняет удаление. POSIX закрывает это окно структурно (выше).
    if os.name != "nt":
        pytest.skip("Windows-specific residual race")
    root = tmp_path / "lib"
    root.mkdir()
    child = root / "child"
    child.mkdir()
    (child / "f.txt").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k", encoding="utf-8")

    real_scandir = os.scandir
    swapped = {"done": False}

    def swapping_scandir(path):
        p = Path(path)
        if not swapped["done"] and p.name == "child":
            swapped["done"] = True
            (child / "f.txt").unlink()
            child.rmdir()
            subprocess.run(["cmd", "/c", "mklink", "/J", str(child), str(outside)],
                           capture_output=True)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", swapping_scandir)
    with pytest.raises(OSError):
        safe_rmtree(root)
    # Документированное остаточное поведение: содержимое за junction
    # было затронуто до обнаружения подмены на обратном проходе.
    assert not (outside / "keep.txt").exists()
    assert child.exists()  # junction на месте, root не удалён


# ---------------------------------------------------------------- review C: exact confirm

def test_delete_confirm_name_requires_exact_match(tmp_path):
    registry, item, data_dir = _register(tmp_path, "Exact", tmp_path / "exact")
    manager = WorkerManager(registry)
    for bad in ("Exact ", " Exact", "Exact  ", "exact"):
        with pytest.raises(ManagerError, match="confirm_name"):
            manager.delete(item["id"], bad)
    assert data_dir.is_dir()
    assert registry.get(item["id"]) is not None
    result = manager.delete(item["id"], "Exact")
    assert result["deleted"] is True