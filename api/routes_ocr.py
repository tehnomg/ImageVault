from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from core import ocr
from core.errors import ServiceError
from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["ocr"])


class OCRSelection(BaseModel):
    image_ids: list[str] = Field(min_length=1, max_length=500)


@router.get("/ocr/status")
def ocr_status(cat=Depends(get_catalog)):
    try:
        info = ocr.tesseract_info(cat.cfg.tesseract_cmd, cat.cfg.ocr_languages)
        return {"available": True, **info}
    except (ocr.OCRUnavailableError, ValueError) as exc:
        return {"available": False, "error": str(exc)}


@router.post("/ocr/images")
def ocr_selected(payload: OCRSelection, cat=Depends(get_catalog)):
    return {"job_id": cat.request_ocr_images(payload.image_ids)}


@router.post("/roots/{root_id}/ocr")
def ocr_root(root_id: str, cat=Depends(get_catalog)):
    return {"job_id": cat.request_ocr_root(root_id)}


@router.get("/ocr/search")
def search_ocr(
    q: str = Query(..., min_length=1, max_length=300),
    limit: int = Query(100, ge=1, le=200),
    cat=Depends(get_catalog),
):
    return cat.search_ocr(q, limit=limit)


@router.post("/ocr/export")
def export_ocr(payload: OCRSelection, cat=Depends(get_catalog)):
    text = cat.export_ocr_text(payload.image_ids)
    return PlainTextResponse(
        text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="imagevault-ocr.txt"'},
    )
