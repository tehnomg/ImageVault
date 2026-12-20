"""Задача №59 (этап 1): домашний каталог библиотек ImageVault.lib.

Чистые юнит-тесты launcher.home без сервера и без реальных дисков:
все каталоги — во временной области pytest (tmp_path), окружение
изолируется monkeypatch (IMAGEVAULT_LIBRARY_HOME, USERPROFILE, HOME).
"""

import os

import pytest

from launcher.home import (
    HOME_ENV_VAR,
    default_library_home,
    ensure_home,
    platform_default_library_home,
    validate_library_location,
)


def _isolate_settings(monkeypatch, tmp_path):
    """Каталог settings.json — во временной области, не в реальном профиле.

    Этап 1: default_library_home() читает сохранённую настройку из
    %APPDATA%\\ImageVault\\settings.json; без изоляции тесты зависели бы
    от настроек реальной машины.
    """
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def test_env_override_returns_absolute_path(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    override = tmp_path / "custom-home"
    monkeypatch.setenv(HOME_ENV_VAR, str(override))
    assert default_library_home() == override


def test_env_override_must_be_absolute(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    monkeypatch.setenv(HOME_ENV_VAR, "relative/home")
    with pytest.raises(ValueError, match="absolute"):
        default_library_home()


def test_env_override_takes_precedence_over_platform_default(monkeypatch, tmp_path):
    # os.name не патчится: pathlib на linux не переваривает «nt»-режим,
    # а override важнее платформы в любом случае.
    _isolate_settings(monkeypatch, tmp_path)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    override = tmp_path / "override"
    monkeypatch.setenv(HOME_ENV_VAR, str(override))
    assert default_library_home() == override


def test_windows_default_uses_userprofile(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    assert (platform_default_library_home(True)
            == tmp_path / "user" / "ImageVault.lib")


def test_windows_default_without_userprofile_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.delenv("USERPROFILE", raising=False)
    assert (platform_default_library_home(True, home_lookup=lambda: tmp_path)
            == tmp_path / "ImageVault.lib")


def test_posix_default_is_dot_imagevault_lib(tmp_path):
    assert (platform_default_library_home(False, home_lookup=lambda: tmp_path)
            == tmp_path / ".imagevault-lib")


def test_ensure_home_creates_and_is_idempotent(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    monkeypatch.setenv(HOME_ENV_VAR, str(tmp_path / "home-lib"))
    first = ensure_home()
    assert first.is_dir()
    second = ensure_home()
    assert second == first and second.is_dir()


def test_ensure_home_refuses_file_at_home_path(tmp_path, monkeypatch):
    _isolate_settings(monkeypatch, tmp_path)
    blocker = tmp_path / "home-lib"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(HOME_ENV_VAR, str(blocker))
    with pytest.raises(RuntimeError, match="not a directory"):
        ensure_home()


def test_validate_container_itself_is_not_a_library(tmp_path):
    home = tmp_path / "ImageVault.lib"
    with pytest.raises(ValueError, match="контейнер библиотек"):
        validate_library_location(home, home)


def test_validate_requires_immediate_child_inside_home(tmp_path):
    home = tmp_path / "ImageVault.lib"
    deep = home / "work" / "project"
    with pytest.raises(ValueError, match="один уровень вложенности"):
        validate_library_location(deep, home)


def test_validate_accepts_immediate_child_inside_home(tmp_path):
    home = tmp_path / "ImageVault.lib"
    child = home / "Archive"
    assert validate_library_location(child, home) == child.resolve()
    assert not child.exists()  # валидация ничего не создаёт


def test_validate_accepts_any_location_outside_home(tmp_path):
    home = tmp_path / "ImageVault.lib"
    outside = tmp_path / "other-disk" / "library"
    assert validate_library_location(outside, home) == outside.resolve()


def test_validate_normalises_case_and_traversal_on_windows(tmp_path):
    home = tmp_path / "ImageVault.lib"
    # Тот же каталог через «..» и в другом регистре буквы — тот же инвариант.
    sneaky = home / "sub" / ".." / "ARCHIVE"
    result = validate_library_location(sneaky, home)
    assert result == (home / "ARCHIVE").resolve()
    # Сравнение Path на Windows игнорирует регистр; проверяем саму строку.
    assert result.name == "ARCHIVE"


@pytest.mark.skipif(os.name != "nt", reason="normcase — no-op на POSIX")
def test_validate_preserves_original_case_in_returned_path(tmp_path):
    # Замечание ревьюера к PR #59: normcase (приводит к нижнему регистру
    # на Windows) используется только для сравнений; возвращаемый путь
    # сохраняет исходный регистр.
    home = tmp_path / "ImageVault.lib"
    library = tmp_path / "MyArchive"
    library.mkdir()
    result = validate_library_location(library, home)
    assert result.name == "MyArchive"
    assert str(result) == str(library.resolve())