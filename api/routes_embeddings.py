from __future__ import annotations

from fastapi import APIRouter, Depends, Query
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
