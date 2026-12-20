"""Этап 1 (спецификация от 20.12.2026): настройка корневого контейнера.

Сценарии из раздела 4 спецификации:
 1.  стандартный путь относительно каталога программы;
 2.  определение пути в обычном Python-запуске;
 3.  определение пути в packaged-режиме;
 4.  отсутствующий settings.json;
 5.  повреждённый / частично заполненный settings.json;
 6.  сохранение и повторное чтение пользовательского пути;
 7.  восстановление стандартного пути;
 8.  отклонение относительного пути;
 9.  ошибка доступа к каталогу;
 10. отсутствие автоматического fallback на системный диск;
 11. несколько библиотек в одном контейнере;
 12. смена корневого пути без изменения data_dir зарегистрированных;
 13. доступность старых библиотек после смены контейнера (HTTP-API);
 14. совместимость с IMAGEVAULT_LIBRARY_HOME и приоритет настроек;
 15. защита от повреждения настроек при ошибке записи.

Плюс проверка GET/PUT /settings менеджера. Каталог settings.json
изолируется через APPDATA/XDG_CONFIG_HOME; реальные пользовательские
библиотеки и диски не затрагиваются.
"""

import json
import os
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from launcher.home import (
    HOME_ENV_VAR,
    default_library_home,
    ensure_home,
    program_default_library_home,
    program_directory,
)
from launcher.manager import WorkerManager, _ManagerHandler
from launcher.registry import LibraryRegistry
from launcher.settings import (
    clear_library_home,
    get_library_home,
    load_settings,
    save_settings,
    set_library_home,
    settings_path,
)

POSIX = os.name == "posix"


def _isolate_settings(monkeypatch, tmp_path):
    """settings.json — во временной области, не в реальном профиле."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv(HOME_ENV_VAR, raising=False)


# --- 1. Стандартный путь относительно каталога программы -------------------

def test_standard_home_is_relative_to_program_dir(tmp_path):
    home = program_default_library_home(program_dir=tmp_path / "Program")
    # Соседнее расположение: <родитель>/<имя каталога>.lib (вне каталога).
    assert home == tmp_path / "Program.lib"


def test_standard_home_naming_for_install_variants(tmp_path):
    # Явная проверка соответствия (решение владельца, вариант A):
    #   G:\ImageVault     → G:\ImageVault.lib
    #   G:\ImageVault-dev → G:\ImageVault-dev.lib
    assert (
        program_default_library_home(program_dir=tmp_path / "ImageVault")
        == tmp_path / "ImageVault.lib"
    )
    assert (
        program_default_library_home(program_dir=tmp_path / "ImageVault-dev")
        == tmp_path / "ImageVault-dev.lib"
    )


# --- 2. Обычный Python-запуск ----------------------------------------------

def test_program_directory_is_repo_root_in_plain_python_run():
    program = program_directory()
    # launcher-лежит внутри каталога программы; каталог программы — корень.
    assert (program / "launcher" / "home.py").is_file()
    # Контейнер — соседний каталог с производным именем.
    assert program_default_library_home() == program.parent / (program.name + ".lib")


# --- 3. Packaged-режим -------------------------------------------------------

def test_program_directory_in_packaged_mode(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "ImageVault.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert program_directory() == exe.parent
    # exe-каталог tmp/bin → контейнер tmp/bin.lib (соседний, вне каталога).
    assert program_default_library_home() == tmp_path / "bin.lib"


# --- 4. Отсутствующий settings.json -----------------------------------------

def test_missing_settings_falls_back_to_program_default(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    assert not settings_path().exists()
    assert default_library_home() == program_default_library_home()


# --- 5. Повреждённый / частично заполненный settings.json --------------------

def test_corrupt_settings_are_ignored(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    file = settings_path()
    file.parent.mkdir(parents=True)
    file.write_text('{"library_home": ', encoding="utf-8")  # обрезанный JSON
    assert load_settings() == {}
    assert get_library_home() is None
    # Библиотеки не теряют доступность: действует вычисляемый путь.
    assert default_library_home() == program_default_library_home()


def test_partially_filled_settings_ignored_for_invalid_value(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    save_settings({"library_home": "relative/path", "unrelated": 1}, None)
    # Валидный JSON с некорректным значением — значение игнорируется.
    assert load_settings()["library_home"] == "relative/path"
    assert get_library_home() is None
    assert default_library_home() == program_default_library_home()


# --- 6. Сохранение и повторное чтение ---------------------------------------

def test_custom_home_roundtrip(tmp_path):
    file = tmp_path / "cfg" / "settings.json"
    custom = tmp_path / "MyLib.lib"
    set_library_home(custom, file)
    assert get_library_home(file) == custom
    assert json.loads(file.read_text(encoding="utf-8"))["library_home"] == str(custom)


def test_set_library_home_preserves_other_keys(tmp_path):
    file = tmp_path / "cfg" / "settings.json"
    save_settings({"unrelated": "keep-me"}, file)
    set_library_home(tmp_path / "custom.lib", file)
    values = load_settings(file)
    assert values["unrelated"] == "keep-me"
    assert values["library_home"] == str(tmp_path / "custom.lib")


# --- 7. Восстановление стандартного пути ------------------------------------

def test_clear_restores_computed_default(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    set_library_home(tmp_path / "custom.lib")
    assert default_library_home() == tmp_path / "custom.lib"
    clear_library_home()
    assert get_library_home() is None
    assert default_library_home() == program_default_library_home()
    # Файл настроек остаётся, ключ удалён — остальные настройки целы.
    assert settings_path().exists()


def test_clear_without_setting_is_noop(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    clear_library_home()  # не создаёт файл и не бросает ошибку
    assert not settings_path().exists()


# --- 8. Отклонение относительного пути --------------------------------------

def test_set_library_home_rejects_relative_path(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        set_library_home("relative/home", tmp_path / "f.json")


# --- 9. Ошибка доступа к каталогу -------------------------------------------

@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="POSIX permissions")
def test_read_only_home_probe(tmp_path):
    home = tmp_path / "ro-home"
    home.mkdir()
    os.chmod(home, 0o555)
    try:
        # mkdir(exist_ok=True) прошёл бы, но запись внутри невозможна.
        with pytest.raises(RuntimeError, match="только для чтения"):
            ensure_home(home)
    finally:
        os.chmod(home, 0o755)


def test_probe_does_not_disturb_existing_file(tmp_path):
    # Безопасность проверки записи (замечание владельца от 20.12.2026):
    # случайно совпавший пользовательский файл с именем ".iv-write-probe"
    # не должен открываться и удаляться проверкой писабельности.
    home = tmp_path / "ImageVault.lib"
    home.mkdir()
    probe = home / ".iv-write-probe"
    probe.write_text("user content", encoding="utf-8")
    ensure_home(home)
    assert probe.read_text(encoding="utf-8") == "user content"  # файл и содержимое целы
    # уникальный временный файл проверки удалён
    assert [p.name for p in home.iterdir() if p.name.startswith(".iv-write-probe-")] == []


def test_probe_closes_descriptor_when_fdopen_fails(tmp_path, monkeypatch):
    # Ветка отказа os.fdopen (замечание владельца от 20.12.2026):
    # дескриптор от mkstemp должен быть закрыт, а не оставлен открытым.
    home = tmp_path / "ImageVault.lib"
    home.mkdir()
    captured = {}

    def failing_fdopen(fd, *args, **kwargs):
        captured["fd"] = fd
        raise OSError("simulated fdopen failure")

    monkeypatch.setattr(os, "fdopen", failing_fdopen)
    with pytest.raises(RuntimeError, match="не удалось проверить запись"):
        ensure_home(home)
    # Дескриптор закрыт: fstat на закрытом fd даёт OSError (EBADF).
    with pytest.raises(OSError):
        os.fstat(captured["fd"])
    # Временный файл проверки удалён, несмотря на отказ.
    assert list(home.iterdir()) == []


def test_home_path_blocked_by_file(tmp_path):
    blocker = tmp_path / "home-lib"
    blocker.write_text("not a directory", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a directory"):
        ensure_home(blocker)


def test_uncreatable_home_reports_clearly(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="недоступен"):
        ensure_home(blocker / "sub")  # NotADirectoryError → понятный RuntimeError


# --- 10. Отсутствие автоматического fallback на системный диск --------------

def test_no_silent_fallback_to_profile(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    default = default_library_home()
    # Стандарт — соседний каталог программы, а не профиль и не %APPDATA%.
    assert default == program_default_library_home()
    program = program_directory()
    assert default.parent == program.parent
    assert default.name == program.name + ".lib"
    assert default != tmp_path / "profile" / "ImageVault.lib"
    assert not (tmp_path / "profile").exists()  # ничего не создано в профиле


# --- 11. Несколько библиотек в одном контейнере -----------------------------

def test_two_libraries_in_one_container(tmp_path):
    registry = LibraryRegistry(tmp_path / "reg")
    home = tmp_path / "ImageVault.lib"
    first = registry.create("Archive", home / "Archive")
    second = registry.create("Work", home / "Work")
    assert first["id"] != second["id"]
    assert first["data_dir"] != second["data_dir"]
    assert (home / "Archive").is_dir() and (home / "Work").is_dir()
    dirs = {item["data_dir"] for item in registry.list_libraries()}
    assert dirs == {first["data_dir"], second["data_dir"]}


# --- 12. Смена корневого пути не трогает data_dir --------------------------

def test_root_change_keeps_registered_data_dirs(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    registry = LibraryRegistry(tmp_path / "reg")
    old_home = tmp_path / "old.lib"
    library = registry.create("Old", old_home / "Old")
    before = registry.get(library["id"])["data_dir"]

    set_library_home(tmp_path / "new.lib")
    assert default_library_home() == tmp_path / "new.lib"

    after = registry.get(library["id"])
    assert after["data_dir"] == before  # data_dir не переписан
    assert (old_home / "Old").is_dir()  # данные не перенесены
    assert not (tmp_path / "new.lib").exists()  # смена сама ничего не создаёт


# --- 14. Совместимость с IMAGEVAULT_LIBRARY_HOME ---------------------------

def test_env_var_used_without_settings(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "env-home"))
    assert default_library_home() == tmp_path / "env-home"


def test_settings_take_precedence_over_env_var(tmp_path, monkeypatch):
    # Приоритет (спецификация, п.3): settings.json > env > стандартный путь.
    _isolate_settings(monkeypatch, tmp_path)
    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "env-home"))
    set_library_home(tmp_path / "saved.lib")
    assert default_library_home() == tmp_path / "saved.lib"
    # После сброса настройки env-переменная снова действует.
    clear_library_home()
    assert default_library_home() == tmp_path / "env-home"


# --- 15. Защита от повреждения при ошибке записи ---------------------------

@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="POSIX permissions")
def test_write_failure_keeps_previous_settings(tmp_path):
    file = tmp_path / "cfg" / "settings.json"
    set_library_home(tmp_path / "first.lib", file)
    good = file.read_text(encoding="utf-8")
    os.chmod(file.parent, 0o555)
    try:
        with pytest.raises(PermissionError):
            set_library_home(tmp_path / "second.lib", file)
        # Атомарная запись: прежний файл цел, временного файла не осталось.
        assert file.read_text(encoding="utf-8") == good
        assert get_library_home(file) == tmp_path / "first.lib"
        assert not (file.parent / "settings.json.tmp").exists()
    finally:
        os.chmod(file.parent, 0o755)


def test_save_does_not_disturb_existing_tmp_file(tmp_path):
    # Регрессия (замечание владельца от 20.12.2026): фиксированное имя
    # "settings.json.tmp" не должно перезаписывать и удалять чужой
    # (зависший после сбоя) файл с этим именем.
    file = tmp_path / "cfg" / "settings.json"
    file.parent.mkdir(parents=True)
    stale = file.parent / "settings.json.tmp"
    stale.write_text("stale control content", encoding="utf-8")

    save_settings({"library_home": str(tmp_path / "custom.lib")}, file)

    # новый settings.json записан (атомарно, через os.replace)
    assert load_settings(file)["library_home"] == str(tmp_path / "custom.lib")
    # зависший settings.json.tmp нетронут — уникальный временный файл его не тронул
    assert stale.read_text(encoding="utf-8") == "stale control content"
    # собственный уникальный временный файл удалён
    leftovers = [
        p.name for p in file.parent.iterdir()
        if p.name not in ("settings.json", "settings.json.tmp")
    ]
    assert leftovers == []


# --- HTTP-API менеджера: GET/PUT /settings ----------------------------------

def _start_manager_server(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    registry = LibraryRegistry(tmp_path / "registry-dir")
    manager = WorkerManager(registry)
    handler = type("TestManagerHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, registry


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _request(base, path, payload=None, method=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=method or ("POST" if data is not None else "GET"),
    )
    return urllib.request.urlopen(request, timeout=5)


def test_settings_endpoint_shape(tmp_path, monkeypatch):
    server, thread, _registry = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with _request(base, "/settings") as response:
            payload = json.loads(response.read())
        assert payload["library_home"] == str(program_default_library_home())
        assert payload["is_custom"] is False
        assert payload["standard_home"] == str(program_default_library_home())
        assert payload["settings_file"].endswith("settings.json")
    finally:
        _stop(server, thread)


def test_settings_put_roundtrip_and_reset(tmp_path, monkeypatch):
    server, thread, registry = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        custom = tmp_path / "custom.lib"
        with _request(base, "/settings", {"library_home": str(custom)}, "PUT") as response:
            payload = json.loads(response.read())
        assert Path(payload["library_home"]) == custom
        assert payload["is_custom"] is True
        assert custom.is_dir()  # PUT проверяет допустимость: каталог создан

        # GET и /libraries отражают новый контейнер.
        with _request(base, "/settings") as response:
            assert json.loads(response.read())["library_home"] == str(custom)
        with _request(base, "/libraries") as response:
            assert json.loads(response.read())["home_dir"] == str(custom)

        # «Восстановить стандартный путь»: library_home=null.
        with _request(base, "/settings", {"library_home": None}, "PUT") as response:
            payload = json.loads(response.read())
        assert payload["is_custom"] is False
        assert payload["library_home"] == str(program_default_library_home())
        # Старый каталог не удалён, реестр не тронут.
        assert custom.is_dir()
        assert registry.list_libraries() == []
    finally:
        _stop(server, thread)


def test_settings_put_rejects_relative_path(tmp_path, monkeypatch):
    server, thread, _registry = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with pytest.raises(HTTPError) as error:
            _request(base, "/settings", {"library_home": "relative/lib"}, "PUT")
        assert error.value.code == 409
        assert "абсолютным" in error.value.read().decode("utf-8")
        with _request(base, "/settings") as response:
            assert json.loads(response.read())["is_custom"] is False
    finally:
        _stop(server, thread)


def test_settings_put_blocked_path_reports_and_keeps_settings(tmp_path, monkeypatch):
    server, thread, _registry = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        blocker = tmp_path / "blocker"
        blocker.write_text("file", encoding="utf-8")
        with pytest.raises(HTTPError) as error:
            _request(base, "/settings", {"library_home": str(blocker / "sub")}, "PUT")
        assert error.value.code == 409
        assert "недоступен" in error.value.read().decode("utf-8")
        # Настройки и действующий путь не изменились (нет fallback на C:).
        with _request(base, "/settings") as response:
            payload = json.loads(response.read())
        assert payload["is_custom"] is False
        assert payload["library_home"] == str(program_default_library_home())
    finally:
        _stop(server, thread)


def test_options_advertises_put(tmp_path, monkeypatch):
    server, thread, _registry = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        request = urllib.request.Request(base + "/settings", method="OPTIONS")
        with urllib.request.urlopen(request, timeout=5) as response:
            assert "PUT" in response.headers["Access-Control-Allow-Methods"]
    finally:
        _stop(server, thread)


# --- 13. Доступность старых библиотек после смены контейнера (HTTP-API) -----

def test_root_change_keeps_old_library_available(tmp_path, monkeypatch):
    server, thread, registry = _start_manager_server(tmp_path, monkeypatch)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        old_home = tmp_path / "old.lib"
        library = registry.create("Old", old_home / "Old")
        before = registry.get(library["id"])["data_dir"]

        new_home = tmp_path / "new.lib"
        with _request(base, "/settings", {"library_home": str(new_home)}, "PUT") as response:
            json.loads(response.read())

        with _request(base, "/libraries") as response:
            payload = json.loads(response.read())
        assert payload["home_dir"] == str(new_home)
        item = next(entry for entry in payload["libraries"] if entry["id"] == library["id"])
        assert item["data_dir"] == before  # data_dir не переписан
        assert Path(before).is_dir()  # данные на месте
        assert (old_home / "Old").is_dir()
        # В новый контейнер ничего не skopировано и не перемещено.
        assert list(new_home.iterdir()) == []
    finally:
        _stop(server, thread)