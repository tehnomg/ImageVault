"""Глобальный образец: одно изображение, общее для всех библиотек.

Образец хранится в общем конфиг-каталоге ImageVault (см. core/global_sample),
поэтому его можно назначить в библиотеке A и использовать для поиска
в библиотеке B. Эмбеддинг образца строится воркером текущей библиотеки
в модели её конфигурации — общее хранилище хранит только исходные байты.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool

from core import global_sample
from core.errors import ServiceError

from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["sample"])

_MAX_BYTES = global_sample.MAX_SAMPLE_BYTES


def _source_library_name(cfg) -> str | None:
    """Имя библиотеки, чей воркер обслуживает запрос (по её data_dir)."""
    try:
        from launcher.registry import LibraryRegistry
        for item in LibraryRegistry().list_libraries():
            if os.path.normcase(str(item.get("data_dir", ""))) == \
                    os.path.normcase(str(cfg.data_dir.resolve())):
                return item.get("name")
    except Exception:
        pass
    return None


@router.get("/sample")
def get_sample(cat=Depends(get_catalog)):
    return {"sample": cat.global_sample_status()}


@router.post("/sample")
async def set_sample(request: Request, name: str = Query("", max_length=200),
                     cat=Depends(get_catalog)):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type and not content_type.startswith("image/"):
        raise ServiceError("bad_request", "Send one image as the raw request body (image/*).")

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_BYTES:
                raise ServiceError("bad_request", "Sample image is limited to 20 MiB.")
        except ValueError:
            raise ServiceError("bad_request", "Invalid Content-Length header.")

    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > _MAX_BYTES:
            raise ServiceError("bad_request", "Sample image is limited to 20 MiB.")
        chunks.extend(chunk)
    if not chunks:
        raise ServiceError("bad_request", "Sample image is empty.")

    source = _source_library_name(request.app.state.cfg)
    meta = await run_in_threadpool(
        global_sample.save_sample, bytes(chunks), name, source)
    return {"sample": meta}


@router.delete("/sample")
def delete_sample(cat=Depends(get_catalog)):
    return {"deleted": global_sample.delete_sample()}


@router.get("/sample/similar")
def sample_similar(limit: int = Query(24, ge=1, le=200),
                   cat=Depends(get_catalog)):
    return cat.search_sample_similar(limit=limit)