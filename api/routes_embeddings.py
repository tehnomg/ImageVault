from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["embeddings"])


class EmbeddingSelection(BaseModel):
    image_ids: list[str] = Field(min_length=1, max_length=500)


@router.get("/embeddings/status")
def embedding_status(cat=Depends(get_catalog)):
    return cat.embedding_status()


@router.post("/embeddings/images")
def embed_selected(payload: EmbeddingSelection, cat=Depends(get_catalog)):
    return {"job_id": cat.request_embedding_images(payload.image_ids)}


@router.post("/roots/{root_id}/embeddings")
def embed_root(root_id: str, cat=Depends(get_catalog)):
    return {"job_id": cat.request_embedding_root(root_id)}


@router.get("/semantic/search")
def semantic_search(
    q: str = Query(..., min_length=1, max_length=1000),
    limit: int = Query(100, ge=1, le=200),
    cat=Depends(get_catalog),
):
    return cat.search_semantic(q, limit=limit)



@router.get("/images/{image_id}/similar")
def similar_to_catalog_image(
    image_id: str,
    limit: int = Query(24, ge=1, le=200),
    cat=Depends(get_catalog),
):
    return cat.search_similar_image(image_id, limit=limit)


@router.post("/semantic/by-image")
async def semantic_search_by_image(
    request: Request,
    limit: int = Query(24, ge=1, le=200),
    cat=Depends(get_catalog),
):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not content_type.startswith("image/"):
        from core.errors import ServiceError
        raise ServiceError("bad_request", "Send one image as the raw request body (image/*).")

    max_bytes = 20 * 1024 * 1024
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                from core.errors import ServiceError
                raise ServiceError("bad_request", "Image upload is limited to 20 MiB.")
        except ValueError:
            from core.errors import ServiceError
            raise ServiceError("bad_request", "Invalid Content-Length header.")

    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > max_bytes:
            from core.errors import ServiceError
            raise ServiceError("bad_request", "Image upload is limited to 20 MiB.")
        chunks.extend(chunk)
    if not chunks:
        from core.errors import ServiceError
        raise ServiceError("bad_request", "Image upload is empty.")
    return cat.search_similar_image_bytes(bytes(chunks), limit=limit)
