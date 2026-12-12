import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from launcher.registry import LibraryRegistry


def test_register_list_and_last_used(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    first_dir = tmp_path / "primary"
    second_dir = tmp_path / "work"
    first_dir.mkdir()
    second_dir.mkdir()

    first = registry.register("Основная", first_dir)
    second = registry.register("Рабочая", second_dir)

    assert [item["id"] for item in registry.list_libraries()] == [first["id"], second["id"]]
    assert registry.last_used() is None

    marked = registry.mark_used(second["id"])
    assert marked["id"] == second["id"]
    assert registry.last_used()["id"] == second["id"]


def test_registry_rejects_duplicate_name_and_data_directory(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    data_dir = tmp_path / "library"
    data_dir.mkdir()
    registry.register("Main", data_dir)

    with pytest.raises(ValueError, match="already registered"):
        registry.register("Another", data_dir)
    with pytest.raises(ValueError, match="already registered"):
        registry.register("main", tmp_path / "different")


def test_register_requires_absolute_path_and_nonempty_name(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    with pytest.raises(ValueError, match="absolute"):
        registry.register("Main", Path("relative"))
    with pytest.raises(ValueError, match="must not be empty"):
        registry.register(" ", tmp_path.resolve())


def test_create_only_accepts_empty_directory_and_never_overwrites_db(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    empty = tmp_path / "new-library"
    created = registry.create("New", empty)
    assert Path(created["data_dir"]) == empty.resolve()

    populated = tmp_path / "existing"
    populated.mkdir()
    (populated / "imagevault.db").write_bytes(b"existing database")
    with pytest.raises(ValueError, match="must be empty"):
        registry.create("Existing", populated)
    assert (populated / "imagevault.db").read_bytes() == b"existing database"


def test_invalid_registry_is_reported_not_replaced(tmp_path):
    directory = tmp_path / "settings"
    directory.mkdir()
    path = directory / "registry.json"
    original = "{broken"
    path.write_text(original, encoding="utf-8")

    with pytest.raises(RuntimeError, match="cannot read"):
        LibraryRegistry(directory).list_libraries()
    assert path.read_text(encoding="utf-8") == original


def _write_v1_registry(directory: Path, entries: list[dict], last_library_id=None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "libraries": [
            {
                "id": entry["id"],
                "name": entry["name"],
                "data_dir": str(entry["data_dir"]),
                "created_at": "2026-07-01T10:00:00Z",
                "last_used": entry.get("last_used"),
            }
            for entry in entries
        ],
        "last_library_id": last_library_id,
    }
    path = directory / "registry.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_v1_registry_reads_as_connected_and_migrates_on_first_write(tmp_path):
    directory = tmp_path / "settings"
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    original_path = _write_v1_registry(
        directory,
        [{"id": "aaa1", "name": "Основная", "data_dir": library_dir,
          "last_used": "2026-07-18T09:31:02Z"}],
        last_library_id="aaa1",
    )
    original_bytes = original_path.read_bytes()
    registry = LibraryRegistry(directory)

    # Чтение v1: записи видны и считаются подключёнными.
    items = registry.list_libraries()
    assert [item["id"] for item in items] == ["aaa1"]
    assert items[0]["state"] == "connected"
    # Чтение ничего не перезаписывает.
    assert original_path.read_bytes() == original_bytes

    # Первая мутация: файл становится v2, снимок v1 сохраняется.
    registry.register("Вторая", tmp_path / "second")
    migrated = json.loads(original_path.read_text(encoding="utf-8"))
    assert migrated["version"] == 2
    assert [item["state"] for item in migrated["libraries"]] == ["connected", "connected"]
    backup = json.loads((directory / "registry.v1.bak").read_text(encoding="utf-8"))
    assert backup["version"] == 1
    assert [item["id"] for item in backup["libraries"]] == ["aaa1"]
    assert (directory / "registry.v1.bak").read_bytes() == original_bytes


def test_v1_backup_is_created_once_and_never_overwritten(tmp_path):
    directory = tmp_path / "settings"
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    _write_v1_registry(
        directory,
        [{"id": "aaa1", "name": "Первая", "data_dir": first_dir, "last_used": None}],
    )
    registry = LibraryRegistry(directory)
    registry.register("Вторая", second_dir)
    backup_bytes = (directory / "registry.v1.bak").read_bytes()

    registry.mark_used([item["id"] for item in registry.list_libraries()
                        if item["name"] == "Вторая"][0])
    assert (directory / "registry.v1.bak").read_bytes() == backup_bytes
    assert json.loads((directory / "registry.json").read_text(encoding="utf-8"))["version"] == 2


def test_v2_entry_with_invalid_state_is_rejected(tmp_path):
    directory = tmp_path / "settings"
    directory.mkdir()
    (directory / "registry.json").write_text(
        json.dumps({
            "version": 2,
            "libraries": [{
                "id": "aaa1", "name": "Основная",
                "data_dir": str(tmp_path / "library"),
                "created_at": "2026-07-01T10:00:00Z", "last_used": None,
                "state": "broken",
            }],
            "last_library_id": "aaa1",
        }),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="invalid library state"):
        LibraryRegistry(directory).list_libraries()


def test_v2_entry_missing_state_is_rejected(tmp_path):
    directory = tmp_path / "settings"
    directory.mkdir()
    (directory / "registry.json").write_text(
        json.dumps({
            "version": 2,
            "libraries": [{
                "id": "aaa1", "name": "Основная",
                "data_dir": str(tmp_path / "library"),
                "created_at": "2026-07-01T10:00:00Z", "last_used": None,
            }],
            "last_library_id": "aaa1",
        }),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="missing library state"):
        LibraryRegistry(directory).list_libraries()


def test_backup_failure_does_not_block_migration_and_leaves_no_partial_files(tmp_path, monkeypatch):
    directory = tmp_path / "settings"
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    _write_v1_registry(
        directory,
        [{"id": "aaa1", "name": "Первая", "data_dir": first_dir, "last_used": None}],
    )
    registry = LibraryRegistry(directory)

    real_replace = os.replace

    def flaky_replace(src, dst):
        if str(dst).endswith("registry.v1.bak"):
            raise OSError("simulated disk failure during backup copy")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    # Сбой бэкапа не отменяет миграцию.
    registry.register("Вторая", second_dir)
    assert json.loads((directory / "registry.json").read_text(encoding="utf-8"))["version"] == 2
    assert not (directory / "registry.v1.bak").exists()
    # Ни обрезанного .bak, ни осевшего временного файла не осталось.
    assert not list(directory.glob(".registry-v1-bak-*.tmp"))

    # Повторная попытка бэкапа после восстановления replace: файл уже v2,
    # поэтому снимок v1 не создаётся задним числом — и это допустимо.
    monkeypatch.setattr(os, "replace", real_replace)
    registry.mark_used([item["id"] for item in registry.list_libraries()
                        if item["name"] == "Вторая"][0])
    assert not (directory / "registry.v1.bak").exists()


def test_detach_keeps_entry_and_import_library_reattaches_it(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    first = registry.register("Первая", first_dir)
    registry.mark_used(first["id"])

    detached = registry.detach(first["id"])
    assert detached["state"] == "detached"
    items = registry.list_libraries()
    assert [item["id"] for item in items] == [first["id"]]
    assert items[0]["state"] == "detached"
    # Единственная библиотека отключена: указатель последней не остаётся
    # на отключённой записи.
    assert registry.last_used() is None

    # Повторное подключение: тот же id, state=connected, имя обновляется.
    reattached = registry.import_library("Новое имя", first_dir)
    assert reattached["id"] == first["id"]
    assert reattached["state"] == "connected"
    assert reattached["name"] == "Новое имя"

    # Подключённый каталог повторно импортировать нельзя.
    with pytest.raises(ValueError, match="already registered"):
        registry.import_library("Третье", first_dir)

    # Импорт нового каталога создаёт обычную подключённую запись.
    fresh_dir = tmp_path / "fresh"
    fresh_dir.mkdir()
    fresh = registry.import_library("Свежая", fresh_dir)
    assert fresh["state"] == "connected"
    assert fresh["id"] not in (first["id"],)


def test_detach_last_pointer_skips_detached_entries(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    dirs = [tmp_path / name for name in ("a", "b", "c")]
    for directory in dirs:
        directory.mkdir()
    first, second, third = (
        registry.register(name, directory)
        for name, directory in zip(("A", "B", "C"), dirs)
    )
    registry.mark_used(first["id"])
    registry.mark_used(second["id"])
    assert registry.last_used()["id"] == second["id"]

    # Отключаем последнюю использованную: указатель уходит на A (подключена),
    # отключённые записи в переносе не участвуют.
    registry.detach(second["id"])
    assert registry.last_used()["id"] == first["id"]
    registry.detach(first["id"])
    assert registry.last_used() is None


def test_forget_removes_entry_and_moves_last_pointer(tmp_path):
    registry = LibraryRegistry(tmp_path / "settings")
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    first = registry.register("Первая", first_dir)
    second = registry.register("Вторая", second_dir)
    registry.mark_used(first["id"])
    registry.mark_used(second["id"])

    removed = registry.forget(second["id"])
    assert removed["id"] == second["id"]
    assert [item["id"] for item in registry.list_libraries()] == [first["id"]]
    assert registry.last_used()["id"] == first["id"]

    with pytest.raises(KeyError):
        registry.forget("no-such-id")
    with pytest.raises(KeyError):
        registry.detach("no-such-id")


def test_registry_lock_serializes_writers_across_processes(tmp_path):
    directory = tmp_path / "settings"
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    code = (
        "import sys; from pathlib import Path; "
        "from launcher.registry import LibraryRegistry; "
        "r=LibraryRegistry(Path(sys.argv[1])); "
        "r.register('child', Path(sys.argv[2]))"
    )
    child = subprocess.Popen([sys.executable, "-c", code, str(directory), str(first_dir)])
    parent = LibraryRegistry(directory)
    parent.register("parent", second_dir)
    assert child.wait(timeout=10) == 0
    assert {item["name"] for item in parent.list_libraries()} == {"child", "parent"}
