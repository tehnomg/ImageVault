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
