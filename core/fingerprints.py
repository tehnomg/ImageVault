from __future__ import annotations

import hashlib
import math
import os
import struct
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

ALGORITHM_VERSION = 1
_HASH_MASK = (1 << 64) - 1


class SourceChangedError(RuntimeError):
    """Raised when a source file changes while its fingerprint is being computed."""


@dataclass(frozen=True)
class ImageFingerprint:
    sha256: str
    pixel_hash: str
    pixel_width: int
    pixel_height: int
    pixel_mode: str
    phash: int
    dhash: int
    algo_version: int = ALGORITHM_VERSION


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def verify_source_hash(path: Path, expected_sha256: str) -> bool:
    """Re-hash before committing or returning derived data; stat metadata is not proof."""
    return sha256_file(path) == expected_sha256


def _dct_1d(values: list[float]) -> list[float]:
    n = len(values)
    result = []
    for k in range(n):
        scale = math.sqrt(1 / n) if k == 0 else math.sqrt(2 / n)
        result.append(scale * sum(
            values[x] * math.cos(math.pi * (2 * x + 1) * k / (2 * n))
            for x in range(n)
        ))
    return result


def _phash(image: Image.Image) -> int:
    # Separable 2-D DCT over a small, fixed 32x32 grayscale image.
    sample = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    pixels = [[float(sample.getpixel((x, y))) for x in range(32)] for y in range(32)]
    rows = [_dct_1d(row) for row in pixels]
    cols = [[rows[y][x] for y in range(32)] for x in range(32)]
    transformed_cols = [_dct_1d(col) for col in cols]
    coeffs = [
        transformed_cols[x][y]
        for y in range(8)
        for x in range(8)
        if not (x == 0 and y == 0)
    ]
    ordered = sorted(coeffs)
    median = ordered[len(ordered) // 2]
    bits = 0
    bit = 0
    # Reserve bit 63 for the DC coefficient to keep the value in SQLite's
    # signed 64-bit INTEGER range. It is intentionally not used for distance.
    for y in range(8):
        for x in range(8):
            if x == 0 and y == 0:
                continue
            if transformed_cols[x][y] > median:
                bits |= 1 << bit
            bit += 1
    return bits


def _dhash(image: Image.Image) -> int:
    sample = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    bits = 0
    bit = 0
    for y in range(8):
        for x in range(8):
            if sample.getpixel((x, y)) > sample.getpixel((x + 1, y)):
                bits |= 1 << bit
            bit += 1
    # Keep within signed SQLite INTEGER range.
    return bits & ((1 << 63) - 1)


def hamming_distance(left: int, right: int) -> int:
    return ((int(left) ^ int(right)) & _HASH_MASK).bit_count()


def compute_fingerprint(path: Path) -> ImageFingerprint:
    """Compute byte and orientation-normalized visual fingerprints for one image.

    The image is decoded from the same path whose byte hash is recorded. Callers
    must call verify_source_hash() again immediately before committing derived data.
    Animated images use the first frame, matching ImageVault thumbnail behavior.
    """
    path = Path(path)
    digest_before = sha256_file(path)
    with Image.open(path) as source:
        if getattr(source, "is_animated", False):
            source.seek(0)
        normalized = ImageOps.exif_transpose(source).convert("RGBA")
        width, height = normalized.size
        raw = normalized.tobytes()
        pixel_digest = hashlib.sha256(
            struct.pack("<II", width, height) + raw
        ).hexdigest()
        visual = normalized.convert("RGB")
        phash = _phash(visual)
        dhash = _dhash(visual)

    digest_after = sha256_file(path)
    if digest_before != digest_after:
        raise SourceChangedError(f"source changed while fingerprinting: {path}")

    return ImageFingerprint(
        sha256=digest_before,
        pixel_hash=pixel_digest,
        pixel_width=width,
        pixel_height=height,
        pixel_mode="RGBA",
        phash=phash,
        dhash=dhash,
    )


def store_fingerprint(conn, image_id: str, fingerprint: ImageFingerprint) -> None:
    """Atomically replace the cached fingerprint for one catalog image."""
    conn.execute(
        """
        INSERT INTO fingerprints
          (image_id, sha256, pixel_hash, pixel_width, pixel_height,
           pixel_mode, phash, dhash, algo_version, computed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        ON CONFLICT(image_id) DO UPDATE SET
          sha256=excluded.sha256,
          pixel_hash=excluded.pixel_hash,
          pixel_width=excluded.pixel_width,
          pixel_height=excluded.pixel_height,
          pixel_mode=excluded.pixel_mode,
          phash=excluded.phash,
          dhash=excluded.dhash,
          algo_version=excluded.algo_version,
          computed_at=excluded.computed_at
        """,
        (
            image_id, fingerprint.sha256, fingerprint.pixel_hash,
            fingerprint.pixel_width, fingerprint.pixel_height,
            fingerprint.pixel_mode, fingerprint.phash, fingerprint.dhash,
            fingerprint.algo_version,
        ),
    )
