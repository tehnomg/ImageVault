from fastapi import APIRouter, Depends, Query

from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["duplicates"])


@router.post("/roots/{root_id}/fingerprints")
def fingerprint_root(root_id: str, cat=Depends(get_catalog)):
    """Queue fingerprint generation for images under one explicitly registered root."""
    return {"job_id": cat.request_fingerprint_root(root_id)}


@router.post("/roots/{root_id}/duplicate-confirmations")
def confirm_duplicates_root(root_id: str, cat=Depends(get_catalog)):
    """Queue full-resolution pairwise confirmation for candidates under one registered root."""
    return {"job_id": cat.request_duplicate_confirmation_root(root_id)}


@router.get("/duplicates/candidates")
def duplicate_candidates(
    phash_threshold: int = Query(8, ge=0, le=32),
    dhash_threshold: int = Query(12, ge=0, le=32),
    max_aspect_ratio_delta: float = Query(0.15, ge=0.0, le=0.25),
    cat=Depends(get_catalog),
):
    """Return exact duplicate pairs and unconfirmed visual candidates."""
    return cat.duplicate_candidates(
        phash_threshold=phash_threshold,
        dhash_threshold=dhash_threshold,
        max_aspect_ratio_delta=max_aspect_ratio_delta,
    )
