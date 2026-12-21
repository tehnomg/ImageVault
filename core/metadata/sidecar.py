"""WanGP JSON sidecar association (stage B, matrix §7).

Rules (owner-approved, stage B review item 8):
* a sidecar is a ``.json`` file with the same stem in the same directory;
* it is associated ONLY when its content is a recognized WanGP structure;
  unknown JSON stays a plain file and never becomes image metadata;
* ONE JSON may serve SEVERAL images: when several media files share the
  stem (``scene.png`` + ``scene.jpg``) the sidecar is attached to ALL of
  them as a shared source. The sidecar's hash is not an image identity —
  two images referencing the same JSON keep distinct source rows;
* a broken JSON yields ``parse_status='failed'`` without blocking the
  image; the previously stored valid sidecar record survives the failed
  re-parse (see extract.update model).

Because association is a plain same-stem lookup, no directory listing is
needed (the previous per-image ``iterdir`` scan was pure repeat work).
"""

from __future__ import annotations

import json
from pathlib import Path

from .generative import JsonLimitError, looks_like_wangp, loads_capped

PARSER_NAME = "imagevault.metadata.sidecar"
PARSER_VERSION = "b1"


def find_sidecar(image_path: Path) -> tuple[Path | None, str]:
    """Return (sidecar_path, status).

    status: "present" (a same-stem .json exists; its WanGP-ness is decided
    by :func:`read_sidecar`), "none". Several media with the same stem all
    receive the same sidecar — it is a shared source, not an ambiguity.
    """
    sidecar = image_path.with_suffix(".json")
    if not sidecar.is_file():
        return None, "none"
    return sidecar, "present"


def read_sidecar(sidecar: Path) -> tuple[object | None, str]:
    """Parse the sidecar JSON. Returns (obj_or_None, status)."""
    try:
        raw = sidecar.read_bytes()
    except OSError:
        return None, "failed"
    try:
        obj = loads_capped(raw)
    except (json.JSONDecodeError, JsonLimitError, UnicodeDecodeError):
        return None, "failed"
    if not looks_like_wangp(obj):
        return None, "unknown"
    return obj, "ok"
