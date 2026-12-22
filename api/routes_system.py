from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

import core.ffmpeg_runtime as ffmpeg_runtime

router = APIRouter(tags=["system"])


@router.get("/api/system/manager-status")
def manager_status(request: Request):
    return {
        "pid": __import__("os").getpid(),
        "data_dir": str(request.app.state.cfg.data_dir.resolve()),
    }


@router.get("/api/system/ffmpeg-status")
def ffmpeg_status(full: bool = False):
    """Состояние FFmpeg runtime (C1 §5.3).

    По умолчанию — лёгкая проверка; ``?full=1`` — полная (SHA-256 всех
    файлов + запуск бинарников). Read-only: ничего не устанавливает.
    Ответ — JSON-безопасный mapper ``ffmpeg_runtime.status_to_json``.
    """
    result = ffmpeg_runtime.status(full=full)
    return ffmpeg_runtime.status_to_json(result)


@router.post("/api/system/shutdown")
def manager_shutdown(request: Request):
    callback = getattr(request.app.state, "request_shutdown", None)
    if callback is None:
        raise HTTPException(status_code=503, detail="worker shutdown is unavailable")
    callback()
    return {"status": "shutting_down"}
