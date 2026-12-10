from fastapi import APIRouter, Depends
from .deps import get_catalog

router = APIRouter(prefix="/api", tags=["gallery"])

@router.get("/gallery/state")
def get_gallery_state(cat=Depends(get_catalog)):
    """Saved gallery state for this library; defaults on first run."""
    return cat.gallery_state()

@router.put("/gallery/state")
def put_gallery_state(state: dict, cat=Depends(get_catalog)):
    """Validate and persist gallery state (partial or full object)."""
    return cat.save_gallery_state(state)