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

@router.get("/gallery/rank")
def gallery_rank(image_id: str, volume_id: str | None = None, status: str | None = None,
                 q: str | None = None, prefix: str | None = None,
                 order: str = "name", direction: str = "asc",
                 cat=Depends(get_catalog)):
    """0-based position of image_id inside the current list_images selection.

    null means the image does not exist or does not match the selection, so
    clients can fall back to a safe position without walking the grid.
    """
    return {"rank": cat.gallery_rank(image_id=image_id, volume_id=volume_id,
                                     status=status, q=q, prefix=prefix,
                                     order=order, direction=direction)}