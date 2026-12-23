from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel
from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["videos"])

# C3d: media-типы для отдачи оригиналов видео (HTML5-плеер).
VIDEO_MEDIA_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".webm": "video/webm", ".avi": "video/x-msvideo",
    ".mts": "video/mp2t", ".m2ts": "video/mp2t", ".ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv",
}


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


# --- C3d: Video Inspector — read-only API ---


@router.get("/videos")
def list_videos(volume_id: str | None = None, prefix: str | None = None,
                page: int = 1, page_size: int = Query(60, le=200),
                cat=Depends(get_catalog)):
    """Список видео с флагом ``available`` (фактический доступ к оригиналу).

    Поиск по тексту и фильтр состояния — вне объёма C3d (решения D/C).
    """
    return cat.list_videos(volume_id=volume_id, prefix=prefix,
                           page=page, page_size=page_size)


@router.get("/videos/{video_id}")
def get_video(video_id: str, cat=Depends(get_catalog)):
    row = cat.get_video(video_id)
    row.pop("volume_anchor", None)  # локальный путь тома наружу не отдаём
    return row


@router.get("/videos/{video_id}/poster")
def video_poster(video_id: str, cat=Depends(get_catalog)):
    """Постер C3c; 404, если постер ещё не сгенерирован или недоступен."""
    p = cat.video_poster_file(video_id)
    return FileResponse(p, media_type="image/webp",
                        headers={"Cache-Control": "private, max-age=86400"})


@router.get("/videos/{video_id}/original")
def video_original(video_id: str, cat=Depends(get_catalog)):
    """Оригинал видео для HTML5-плеера.

    FileResponse Starlette обслуживает Range-запросы (206 Partial Content) —
    перемотка в плеере работает; поведение проверяется интеграционным
    тестом с заголовком ``Range: bytes=...``. Диспозиция — ``inline``
    (потоковое воспроизведение, а не скачивание).
    """
    row = cat.get_video(video_id)
    p = cat.video_file(video_id)
    mt = VIDEO_MEDIA_TYPES.get(row["extension"], "application/octet-stream")
    # inline — ресурс для потокового воспроизведения в <video>, а не
    # принудительное скачивание (по умолчанию у FileResponse attachment).
    return FileResponse(p, media_type=mt, filename=row["filename"],
                        content_disposition_type="inline",
                        headers={"Cache-Control": "no-store"})