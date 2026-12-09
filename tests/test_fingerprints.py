import io
import sqlite3

import pytest
from PIL import Image

from core.fingerprints import (
    SourceChangedError,
    compute_fingerprint,
    hamming_distance,
    sha256_file,
    store_fingerprint,
    verify_source_hash,
)


def _make_image(path, fmt="PNG", quality=None):
    image = Image.new("RGB", (160, 120), "white")
    for x in range(20, 120):
        for y in range(15, 90):
            image.putpixel((x, y), (25, 90, 170))
    kwargs = {"quality": quality} if quality else {}
    image.save(path, format=fmt, **kwargs)


def test_sha256_and_source_verification(tmp_path):
    path = tmp_path / "source.png"
    _make_image(path)
    digest = sha256_file(path)
    assert len(digest) == 64
    assert verify_source_hash(path, digest)
    path.write_bytes(path.read_bytes() + b"x")
    assert not verify_source_hash(path, digest)


def test_reencoded_image_has_close_perceptual_hashes(tmp_path):
    png = tmp_path / "source.png"
    jpg = tmp_path / "reencoded.jpg"
    _make_image(png)
    image = Image.open(png)
    image.save(jpg, "JPEG", quality=78)
    first = compute_fingerprint(png)
    second = compute_fingerprint(jpg)
    assert first.sha256 != second.sha256
    assert first.pixel_hash != second.pixel_hash
    assert hamming_distance(first.phash, second.phash) <= 8


def test_exif_orientation_is_normalized(tmp_path):
    path = tmp_path / "oriented.jpg"
    image = Image.new("RGB", (40, 20), "red")
    exif = Image.Exif()
    exif[274] = 6
    image.save(path, "JPEG", exif=exif)
    result = compute_fingerprint(path)
    assert (result.pixel_width, result.pixel_height) == (20, 40)


def test_store_fingerprint_upserts(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE fingerprints (
          image_id TEXT PRIMARY KEY, sha256 TEXT, pixel_hash TEXT,
          pixel_width INTEGER, pixel_height INTEGER, pixel_mode TEXT,
          phash INTEGER, dhash INTEGER, algo_version INTEGER, computed_at TEXT
        )
    """)
    path = tmp_path / "one.png"
    _make_image(path)
    result = compute_fingerprint(path)
    store_fingerprint(conn, "image-1", result)
    store_fingerprint(conn, "image-1", result)
    assert conn.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0] == 1
