from fastapi import APIRouter, Depends
from pydantic import BaseModel
from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["videos"])


class VideoProbeBody(BaseModel):
    # Ручной путь по умолчанию повторяет и 'failed', и 'unavailable'
    # (решение C); автоматический запуск после скана берёт только
    # 'pending' и 'unavailable'.
    retry_failed: bool = True


@router.post("/roots/{root_id}/video-probe")
def request_video_probe(root_id: str, body: VideoProbeBody | None = None,
                        cat=Depends(get_catalog)):
    """Ручная FFprobe-индексация root (C3b).

    Параллельная обработка того же root исключена: если задача
    video_probe_root уже pending/running, возвращается конфликт 409.
    """
    retry = True if body is None else bool(body.retry_failed)
    return {"job_id": cat.request_video_probe_root(root_id, retry_failed=retry)}


class VideoPosterBody(BaseModel):
    # Ручной путь по умолчанию повторяет и 'failed' (решение C);
    # автоматический запуск после скана берёт pending/stale/unavailable.
    retry_failed: bool = True


@router.post("/roots/{root_id}/video-poster")
def request_video_poster(root_id: str, body: VideoPosterBody | None = None,
                         cat=Depends(get_catalog)):
    """Ручная генерация постеров root (C3c).

    Параллельная обработка того же root исключена: если задача
    video_poster_root уже pending/running, возвращается конфликт 409.
    """
    retry = True if body is None else bool(body.retry_failed)
    return {"job_id": cat.request_video_poster_root(root_id, retry_failed=retry)}