"""Глобальный образец поиска — одно изображение, общее для всех библиотек.

Образец хранится вне каталогов библиотек, в общем конфиг-каталоге ImageVault
(тот же каталог, где живёт реестр библиотек: %APPDATA%\\ImageVault или
~/.config/imagevault). Это возвращает концепцию «глобального образца»:
образец можно взять в библиотеке A и искать по нему в библиотеке B, потому
что воркер любой библиотеки читает один и тот же файл и сам строит по нему
эмбеддинг в модели текущей конфигурации.

Формат каталога <registry>/global_sample/ (версионированное хранилище):
  - v<timestamp>-<id>/sample.bin — исходные байты изображения;
  - v<timestamp>-<id>/meta.json  — {name, source_library, created_at, bytes}.

Каждое назначение образца создаёт НОВЫЙ каталог версии с сортируемым
именем (UTC-timestamp + короткий uuid) и пишет в него байты, затем мета.
Каталог версии после записи не изменяется, а «текущим» считается
лексикографически последний каталог версии — переключения общего файла-
указателя нет вообще, поэтому на Windows нет гонок при os.replace и
параллельные назначения не могут смешать байты одного изображения с
метаинформацией другого. Читатель, выбравший каталог, читает согласованную
пару; незавершённая запись (мета ещё не появилась) обработана повтором.

Старые версии и устаревший плоский layout (sample.bin + meta.json в корне
global_sample) читаются для совместимости и убираются сборщиком при
следующих сохранении/удалении.
"""

from __future__ import annotations

import json
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from core.errors import ServiceError
from launcher.registry import default_registry_dir

MAX_SAMPLE_BYTES = 20 * 1024 * 1024
MAX_SAMPLE_NAME = 200

_META_NAME = "meta.json"
_BIN_NAME = "sample.bin"
_VERSION_PREFIX = "v"

_LOAD_RETRIES = 5
_SAVE_RETRIES = 3


def sample_dir() -> Path:
    return default_registry_dir() / "global_sample"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_version_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def _version_dirs() -> list[Path]:
    """Каталоги версий, отсортированные от старых к новым."""
    try:
        entries = [e for e in sample_dir().iterdir()
                   if e.is_dir() and e.name.startswith(_VERSION_PREFIX)]
    except OSError:
        return []
    return sorted(entries, key=lambda p: p.name)


def _read_pair_from(directory: Path) -> tuple[dict | None, bytes | None]:
    """Прочитать пару (meta, bytes) из одного каталога версии."""
    meta = None
    try:
        data = json.loads((directory / _META_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"]:
            meta = data
    except (OSError, ValueError):
        meta = None
    bin_data = None
    try:
        raw = (directory / _BIN_NAME).read_bytes()
        bin_data = raw or None
    except OSError:
        bin_data = None
    return meta, bin_data


def save_sample(data: bytes, name: str | None = None,
                source_library: str | None = None) -> dict:
    """Сохранить образец как новую версию; возвращает метаданные.

    Вызывается из пула потоков. Пара «байты + мета» пишется в собственный
    каталог версии и становится текущей автоматически (последний каталог).
    """
    if not data:
        raise ServiceError("bad_request", "Sample image is empty.")
    if len(data) > MAX_SAMPLE_BYTES:
        raise ServiceError("bad_request", "Sample image is limited to 20 MiB.")
    clean = (name or "").strip()[:MAX_SAMPLE_NAME] or "образец"
    meta = {
        "name": clean,
        "source_library": source_library if isinstance(source_library, str) else None,
        "created_at": _utcnow(),
        "bytes": len(data),
    }
    directory = sample_dir()
    last_error: OSError | None = None
    for _ in range(_SAVE_RETRIES):
        version = _new_version_id()
        vdir = directory / (_VERSION_PREFIX + version)
        try:
            vdir.mkdir(parents=True)
            # Байты пишутся первыми: наличие мета означает, что и байты
            # записаны полностью (порядок в рамках одного потока-писателя).
            (vdir / _BIN_NAME).write_bytes(data)
            (vdir / _META_NAME).write_bytes(
                json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
        except FileExistsError:
            continue  # крайне маловероятно: совпал timestamp+uuid
        except OSError as exc:  # каталог мог убрать параллельный delete
            last_error = exc
            continue
        _gc(directory, protect={version})
        return dict(meta)
    raise ServiceError("unavailable",
                       f"Could not store the global sample: {last_error}")


def _gc(directory: Path, protect: set[str]) -> None:
    """Убрать неактуальные версии и устаревшие плоские файлы.

    Защищаются своя версия и последняя (её писал другой поток, запись
    могла ещё идти). Остальные — прежние версии и осиротевшие каталоги.
    """
    versions = _version_dirs()
    keep: set[str] = set(protect)
    if versions:
        keep.add(versions[-1].name[len(_VERSION_PREFIX):])
    for vdir in versions:
        version = vdir.name[len(_VERSION_PREFIX):]
        if version not in keep:
            shutil.rmtree(vdir, ignore_errors=True)
    for name in (_META_NAME, _BIN_NAME):
        try:
            (directory / name).unlink()
        except OSError:
            pass


def load_pair() -> tuple[dict | None, bytes | None]:
    """Согласованная пара (метаданные, байты) из ОДНОЙ версии образца.

    Берётся последний (самый новый) каталог версии; незавершённая запись
    или гонка со сборщиком обрабатываются повтором. Возвращает
    (None, None), если образца нет.
    """
    meta: dict | None = None
    bin_data: bytes | None = None
    for attempt in range(_LOAD_RETRIES):
        versions = _version_dirs()
        if not versions:
            # Legacy: плоские файлы без каталогов версий.
            if (sample_dir() / _META_NAME).exists() or (sample_dir() / _BIN_NAME).exists():
                return _read_pair_from(sample_dir())
            return None, None
        meta, bin_data = _read_pair_from(versions[-1])
        if meta is not None and bin_data is not None:
            return meta, bin_data
        # Версия ещё пишется (мета не появилась) или её убрал сборщик.
        time.sleep(0.005 * (attempt + 1))
    return meta, bin_data


def load_meta() -> dict | None:
    """Метаданные образца или None, если образца нет / файл повреждён."""
    return load_pair()[0]


def load_bytes() -> bytes | None:
    return load_pair()[1]


def delete_sample() -> bool:
    """Удалить образец; True, если что-то было удалено."""
    removed = False
    for vdir in _version_dirs():
        shutil.rmtree(vdir, ignore_errors=True)
        removed = True
    for name in (_META_NAME, _BIN_NAME):
        try:
            (sample_dir() / name).unlink()
            removed = True
        except OSError:
            pass
    return removed
