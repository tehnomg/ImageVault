"""Глобальный образец поиска — одно изображение, общее для всех библиотек.

Образец хранится вне каталогов библиотек, в общем конфиг-каталоге ImageVault
(тот же каталог, где живёт реестр библиотек: %APPDATA%\\ImageVault или
~/.config/imagevault). Это возвращает концепцию «глобального образца»:
образец можно взять в библиотеке A и искать по нему в библиотеке B, потому
что воркер любой библиотеки читает один и тот же файл и сам строит по нему
эмбеддинг в модели текущей конфигурации.

Формат каталога <registry>/global_sample/:
  - meta.json  — {name, source_library, created_at, bytes};
  - sample.bin — исходные байты изображения.

Запись атомарная (tmp + os.replace), поэтому параллельные воркеры и
перезапись образца во время чтения не видят полуписаных файлов.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from core.errors import ServiceError
from launcher.registry import default_registry_dir

MAX_SAMPLE_BYTES = 20 * 1024 * 1024
MAX_SAMPLE_NAME = 200

_META_NAME = "meta.json"
_BIN_NAME = "sample.bin"


def sample_dir() -> Path:
    return default_registry_dir() / "global_sample"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}-{os.getpid()}-{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save_sample(data: bytes, name: str | None = None,
                source_library: str | None = None) -> dict:
    """Сохранить образец; возвращает метаданные. Вызывается из пула потоков."""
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
    _atomic_write(directory / _BIN_NAME, data)
    _atomic_write(directory / _META_NAME,
                  json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    return dict(meta)


def load_meta() -> dict | None:
    """Метаданные образца или None, если образца нет / файл повреждён."""
    path = sample_dir() / _META_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("name"), str) or not data["name"]:
        return None
    return data


def load_bytes() -> bytes | None:
    path = sample_dir() / _BIN_NAME
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data or None


def delete_sample() -> bool:
    removed = False
    for name in (_META_NAME, _BIN_NAME):
        try:
            (sample_dir() / name).unlink()
            removed = True
        except OSError:
            pass
    return removed