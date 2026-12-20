from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from launcher.settings import get_library_home

# Test/portable override: absolute path of the library home container.
# Applied when settings.json has no saved value (see default_library_home).
HOME_ENV_VAR = "IMAGEVAULT_LIBRARY_HOME"


def program_directory() -> Path:
    """Каталог, в котором расположена программа ImageVault.

    Обычный Python-запуск (``python -m launcher.manager``): корень проекта —
    родитель каталога пакета ``launcher/``. Упакованная сборка (PyInstaller
    и подобные, ``sys.frozen``): каталог исполняемого файла. Решение не
    привязано только к ``__file__`` (спецификация этапа 1, п. 2.1).
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def program_default_library_home(program_dir: Path | None = None) -> Path:
    """Стандартный путь контейнера: каталог РЯДОМ с каталогом программы.

    Имя контейнера производно от имени каталога программы:
    ``<родитель>/<имя каталога программы>.lib``. Для текущей установки
    (репозиторий ``G:\\ImageVault``) это ``G:\\ImageVault.lib``; для
    ``G:\\ImageVault-dev`` — ``G:\\ImageVault-dev.lib``. Разные установки и
    рабочие копии не коллидируют в одном контейнере; переименование каталога
    программы меняет имя контейнера (решение владельца от 20.12.2026,
    вариант A). Контейнер лежит СНАРУЖИ каталога программы, поэтому внутри
    репозитория ничего не создаётся.

    ``program_dir`` подменяется в тестах; без него вычисляется из
    ``program_directory()``.
    """
    base = Path(program_dir) if program_dir is not None else program_directory()
    return base.parent / (base.name + ".lib")


def default_library_home() -> Path:
    """Standard home container for libraries.

    Приоритет (спецификация этапа 1 от 20.12.2026):
    1. сохранённая настройка ``library_home`` из settings.json;
    2. переменная окружения ``IMAGEVAULT_LIBRARY_HOME`` (абсолютный путь);
    3. вычисляемый стандартный путь: каталог РЯДОМ с каталогом программы,
       ``<родитель каталога программы>\\<имя каталога программы>.lib``.

    The container holds zero or more libraries as its IMMEDIATE children;
    it is never a library itself and existing registrations outside it
    stay valid. Missing/corrupt settings fall through to the env var and
    then to the program-directory default — registered libraries keep
    working because the registry stores absolute data_dir values.
    """
    saved = get_library_home()
    if saved is not None:
        return saved
    override = os.environ.get(HOME_ENV_VAR)
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{HOME_ENV_VAR} must be an absolute path: {override!r}")
        return path
    return program_default_library_home()


def platform_default_library_home(is_windows: bool, home_lookup=None) -> Path:
    """Pure platform choice without os.name side effects — testable on CI.

    Legacy (задача №59): ``%USERPROFILE%\\ImageVault.lib`` / ``~/.imagevault-lib``.
    С этапа 1 стандартный путь считается от каталога программы
    (``program_default_library_home``); функция сохранена для совместимости
    и как чистая тестируемая альтернатива.

    ``home_lookup`` replaces ``Path.home()`` in tests (a callable returning
    the home directory). On Windows ``USERPROFILE`` wins when set.
    """
    home = Path.home() if home_lookup is None else Path(home_lookup())
    if is_windows:
        profile = os.environ.get("USERPROFILE")
        return Path(profile) / "ImageVault.lib" if profile else home / "ImageVault.lib"
    return home / ".imagevault-lib"


def _probe_writable(path: Path) -> None:
    """Реальная проверка записи в существующий каталог.

    ``mkdir(exist_ok=True)`` не бросает ошибку для каталога, доступного
    только на чтение (например, распакованного в Program Files), поэтому
    писабельность проверяется созданием уникального временного файла
    (``tempfile.mkstemp`` — эксклюзивно, ``O_EXCL``) непосредственно в
    проверяемом каталоге. Постоянное имя не используется: случайно
    совпавший пользовательский файл не открывается и не удаляется —
    проверка писабельности не должна сама быть источником потери данных.
    При отказе ``os.fdopen`` дескриптор закрывается явно. При отказе
    каталога — RuntimeError с понятным сообщением; молча на другой диск
    не переключаемся (спецификация этапа 1, п. 2.6).
    """
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".iv-write-probe-", dir=str(path))
    except PermissionError as exc:
        raise RuntimeError(
            f"каталог контейнера библиотек доступен только для чтения: {path}. "
            "Выберите другое расположение: менеджер библиотек → "
            "«Корневой контейнер библиотек» → «Изменить расположение»."
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"не удалось проверить запись в каталог {path}: {exc}") from exc
    # Внешний finally гарантирует удаление временного файла при любом
    # исходе: успех, ошибка записи и ошибка открытия дескриптора.
    try:
        try:
            handle = os.fdopen(fd, "a", encoding="utf-8")
        except OSError as exc:
            # os.fdopen упал до принятия владения дескриптором — закрываем
            # fd сами, иначе дескриптор остаётся открытым.
            try:
                os.close(fd)
            except OSError:
                pass
            raise RuntimeError(
                f"не удалось проверить запись в каталог {path}: {exc}"
            ) from exc
        try:
            with handle:
                pass
        except OSError as exc:
            raise RuntimeError(
                f"не удалось проверить запись в каталог {path}: {exc}"
            ) from exc
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def ensure_home(home: Path | None = None) -> Path:
    """Create the home container when missing; idempotent, never destructive.

    RuntimeError с понятным сообщением — когда путь занят файлом или
    недоступен для записи (Program Files без elevation и т.п.).
    """
    path = Path(home) if home is not None else default_library_home()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except FileExistsError as exc:
        raise RuntimeError(
            f"каталог контейнера библиотек недоступен: {path} — путь занят файлом "
            "или не является каталогом. Выберите другое расположение: менеджер "
            "библиотек → «Корневой контейнер библиотек» → «Изменить расположение»."
        ) from exc
    except PermissionError as exc:
        raise RuntimeError(
            f"каталог контейнера библиотек недоступен для записи: {path}. "
            "Выберите другое расположение: менеджер библиотек → "
            "«Корневой контейнер библиотек» → «Изменить расположение»."
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"каталог контейнера библиотек недоступен: {path}: {exc}. "
            "Выберите другое расположение: менеджер библиотек → "
            "«Корневой контейнер библиотек» → «Изменить расположение»."
        ) from exc
    if not path.is_dir():
        raise RuntimeError(
            f"каталог контейнера библиотек недоступен: {path} — путь занят файлом "
            "или не является каталогом. Выберите другое расположение: менеджер "
            "библиотек → «Корневой контейнер библиотек» → «Изменить расположение»."
        )
    _probe_writable(path)
    return path


def validate_library_location(path: Path, home: Path) -> Path:
    """Reject locations that would confuse the home container with a library.

    Rules (owner decision, 19.12.2026):
    - the container itself (``ImageVault.lib``) is not a library;
    - inside the container a library must be an IMMEDIATE child (one level
      of nesting, no deeper);
    - any location outside the container is allowed (the home directory is
      a default suggestion, not a mandatory place).

    Returns the resolved path with the ORIGINAL case preserved (the
    normcase'd strings are used for comparisons only). Raises ValueError
    with a Russian message suitable for the manager's 409 responses.
    """
    resolved_home = Path(home).expanduser().resolve()
    resolved_path = Path(path).expanduser().resolve()
    canonical_home = os.path.normcase(str(resolved_home))
    canonical_path = os.path.normcase(str(resolved_path))
    home_pure = Path(canonical_home)
    path_pure = Path(canonical_path)
    if canonical_path == canonical_home:
        raise ValueError(
            "каталог ImageVault.lib — это контейнер библиотек, а не библиотека; "
            "создайте каталог непосредственно внутри него или укажите другое место"
        )
    if path_pure.is_relative_to(home_pure) and path_pure.parent != home_pure:
        raise ValueError(
            "библиотека внутри ImageVault.lib должна лежать непосредственно в нём "
            "(ровно один уровень вложенности)"
        )
    return resolved_path