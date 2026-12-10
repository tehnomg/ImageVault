from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(tags=["system"])


@router.get("/api/system/manager-status")
def manager_status(request: Request):
    return {
        "pid": __import__("os").getpid(),
        "data_dir": str(request.app.state.cfg.data_dir.resolve()),
    }


@router.post("/api/system/shutdown")
def manager_shutdown(request: Request):
    callback = getattr(request.app.state, "request_shutdown", None)
    if callback is None:
        raise HTTPException(status_code=503, detail="worker shutdown is unavailable")
    callback()
    return {"status": "shutting_down"}
