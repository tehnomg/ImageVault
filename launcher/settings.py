from __future__ import annotations

"""Настройки корневого контейнера нативных библиотек (этап 1, 20.12.2026).

Настройки лежат в ``%APPDATA%\\ImageVault\\settings.json`` — тот же каталог,
что и ``registry.json``, но отдельный файл: настройки контейнера не
смешиваются с реестром библиотек.

Чтение устойчиво к отказам: отсутствующий, повреждённый или частично
заполненный файл означает «настройки нет» (используется вычисляемый
стандартный путь), и ни одна существующая библиотека от этого не теряет
доступность. Запись атомарная (временный файл + ``os.replace``), поэтому
сбой не оставляет повреждённый JSON.
"""

import json
import logging
import os
import tempfile
from pathlib import Path

from launcher.registry import default_registry_dir

SETTINGS_FILE = "settings.json"
_LOG = logging.getLogger(__name__)


def settings_path(registry_dir: Path | None = None) -> Path:
    """Путь к settings.json; каталог не создаётся."""
    base = Path(registry_dir) if registry_dir is not None else default_registry_dir()
    return base / SETTINGS_FILE


def load_settings(file: Path | None = None) -> dict:
    """Читает настройки; отсутствующий/повреждённый файл — пустой словарь.

    Никогда не бросает исключений на чтение: повреждённый JSON, каталог-файл
    или произвольная OSError трактуются как «настроек нет» (с записью в лог).
    """
    target = Path(file) if file is not None else settings_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        _LOG.warning("settings %s unreadable, ignored: %s", target, exc)
        return {}
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        _LOG.warning("settings %s corrupt, ignored: %s", target, exc)
        return {}
    if not isinstance(values, dict):
        _LOG.warning("settings %s is not a JSON object, ignored", target)
        return {}
    return values


def save_settings(values: dict, file: Path | None = None) -> Path:
    """Атомарная запись: уникальный временный файл в том же каталоге + os.replace.

    Имя временного файла уникально (``tempfile.mkstemp``): заранее
    существующий ``settings.json.tmp`` (например, зависший после сбоя)
    не перезаписывается и не удаляется. Запись идёт через ``os.fdopen``;
    при отказе fdopen дескриптор закрывается явно. При сбое прежний
    settings.json остаётся нетронутым, а собственный временный файл
    удаляется в ``finally``.
    """
    target = Path(file) if file is not None else settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except OSError:
            # fdopen упал до принятия владения дескриптором — закрываем
            # fd сами, иначе дескриптор остаётся открытым.
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with handle:
            handle.write(json.dumps(values, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, target)
    finally:
        # Собственный временный файл: при успехе уже заменён os.replace
        # (unlink — best-effort); при сбое удаляет незавершённый tmp.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
    return target


def _valid_home(value) -> Path | None:
    """Сохранённое значение должно быть непустой абсолютной строкой."""
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        return None
    return path


def get_library_home(file: Path | None = None) -> Path | None:
    """Сохранённый пользовательский путь контейнера или None.

    Отсутствующий ключ и некорректное значение (относительный путь, не
    строка, пустая строка) молча игнорируются — действует вычисляемый
    стандартный путь.
    """
    return _valid_home(load_settings(file).get("library_home"))


def set_library_home(home: Path, file: Path | None = None) -> Path:
    """Сохраняет пользовательский путь контейнера; другие ключи сохраняются."""
    path = Path(home).expanduser()
    if not path.is_absolute():
        raise ValueError(f"library home must be an absolute path: {home!r}")
    values = load_settings(file)
    values["library_home"] = str(path)
    save_settings(values, file)
    return path


def clear_library_home(file: Path | None = None) -> None:
    """Убирает сохранённый путь («восстановить стандартный путь»).

    Остальные ключи settings.json сохраняются; отсутствующий ключ — no-op.
    """
    values = load_settings(file)
    if "library_home" in values:
        values.pop("library_home")
        save_settings(values, file)