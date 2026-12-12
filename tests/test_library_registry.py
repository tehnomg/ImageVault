import json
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


def test_v1_registry_is_treated_as_empty_and_not_imported(tmp_path):
    directory = tmp_path / "settings"
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    original_path = _write_v1_registry(
        directory,
        [
            {"id": "aaa1", "name": "Старая", "data_dir": library_dir,
             "last_used": "2026-07-18T09:31:02Z"},
            {"id": "bbb2", "name": "Старая2", "data_dir": tmp_path / "other",
             "last_used": None},
        ],
        last_library_id="aaa1",
    )
    original_bytes = original_path.read_bytes()
    registry = LibraryRegistry(directory)

    # Старый реестр рассматривается как пустой: записи невидимы.
    assert registry.list_libraries() == []
    assert registry.last_used() is None
    # Чтение файл не перезаписывает.
    assert original_path.read_bytes() == original_bytes

    # Первая запись создаёт нормальный реестр v2; старые записи не переносятся.
    new_dir = tmp_path / "new"
    new_dir.mkdir()
    created = registry.register("Новая", new_dir)
    data = json.loads(original_path.read_text(encoding="utf-8"))
    assert data["version"] == 2
    assert [item["id"] for item in data["libraries"]] == [created["id"]]
    assert [item["name"] for item in data["libraries"]] == ["Новая"]
    assert data["last_library_id"] is None
    # Снимок старого формата больше не создаётся.
    assert not (directory / "registry.v1.bak").exists()


def test_unknown_registry_version_is_refused_without_touching_the_file(tmp_path):
    # Реестр будущей версии (v3), нецелочисленные версии (true, 1.0, 2.0 —
    # в Python True == 1 и 1.0 == 1, поэтому тип проверяется строго) и
    # реестр без версии отклоняются при чтении; исходный файл не изменяется:
    # старая версия приложения не может молча затереть реестр будущего
    # формата своей первой записью.
    for payload in (
        {
            "version": 3,
            "libraries": [{
                "id": "aaa1", "name": "Будущая",
                "data_dir": str(tmp_path / "library"),
                "created_at": "2026-07-01T10:00:00Z", "last_used": None,
                "state": "connected",
            }],
            "last_library_id": "aaa1",
        },
        {
            "version": True,
            "libraries": [],
            "last_library_id": None,
        },
        {
            "version": 1.0,
            "libraries": [],
            "last_library_id": None,
        },
        {
            "version": 2.0,
            "libraries": [],
            "last_library_id": None,
        },
        {
            "libraries": [],
            "last_library_id": None,
        },
    ):
        directory = tmp_path / f"settings-{payload.get('version', 'none')}"
        directory.mkdir()
        path = directory / "registry.json"
        original = json.dumps(payload, ensure_ascii=False)
        path.write_text(original, encoding="utf-8")
        registry = LibraryRegistry(directory)

        with pytest.raises(RuntimeError, match="unsupported ImageVault registry version"):
            registry.list_libraries()
        # Исходный файл сохранён без изменений.
        assert path.read_text(encoding="utf-8") == original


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
