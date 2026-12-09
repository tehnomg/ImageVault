"""GET /api/duplicates/candidates must never mutate the catalogue.

The read-only contract is verified by comparing the actual records of every
table a mutating cleanup could touch (not just row counters): the image rows
themselves, stale fingerprints, duplicate membership rows, groups,
confirmations and the stale flags of derived analyses must all survive a
candidate search unchanged — including when a source file vanished from disk,
which used to leak a scan_status='missing' write through image_file().
Cleanup of what the read only detects stays with the mutating operations that
own it (scan / fingerprint / duplicate-confirmation jobs).
"""

import uuid

from PIL import Image

from config import Config
from core.fingerprints import compute_fingerprint, store_fingerprint
from core.scanner import scan_root
from database.db import Database
from services.catalog import CatalogService

SNAPSHOT_TABLES = (
    "images", "fingerprints", "duplicate_members", "duplicate_groups",
    "duplicate_confirmations", "image_ocr", "image_embeddings",
    "image_classifications", "analyses",
)


def _snapshot(conn):
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in SNAPSHOT_TABLES
    }


def _setup(tmp_path, with_group=True):
    anchor = tmp_path / "volume"
    root = anchor / "collection"
    root.mkdir(parents=True)
    data = tmp_path / "data"
    for folder in (data, data / "thumbnails", data / "logs", data / "backups"):
        folder.mkdir(parents=True, exist_ok=True)
    cfg = Config(data_dir=data)
    db = Database(cfg.db_path)
    db.init()
    volume_id = uuid.uuid4().hex
    root_id = uuid.uuid4().hex
    conn = db.conn()
    conn.execute(
        "INSERT INTO volumes (id, anchor, status) VALUES (?, ?, 'online')",
        (volume_id, str(anchor)),
    )
    conn.execute(
        "INSERT INTO roots (id, volume_id, relative_path) VALUES (?, ?, 'collection')",
        (root_id, volume_id),
    )
    source = Image.new("RGB", (160, 120), "white")
    for x in range(20, 120):
        for y in range(15, 90):
            source.putpixel((x, y), (25, 90, 170))
    first_path = root / "first.png"
    second_path = root / "second.jpg"
    source.save(first_path, "PNG")
    source.save(second_path, "JPEG", quality=78)
    ids = [uuid.uuid4().hex, uuid.uuid4().hex]
    for iid, filename in zip(ids, ("first.png", "second.jpg")):
        conn.execute(
            "INSERT INTO images "
            "(id, volume_id, relative_path, filename, extension, scan_status) "
            "VALUES (?, ?, ?, ?, ?, 'ok')",
            (iid, volume_id, "collection/" + filename, filename,
             "." + filename.rsplit(".", 1)[1]),
        )
        with db.tx() as tx:
            store_fingerprint(tx, iid, compute_fingerprint(root / filename))
    group_id = None
    if with_group:
        group_id = uuid.uuid4().hex
        conn.execute("INSERT INTO duplicate_groups (id, kind) VALUES (?, 'byte')", (group_id,))
        for iid in ids:
            conn.execute(
                "INSERT INTO duplicate_members (group_id, image_id) VALUES (?, ?)",
                (group_id, iid),
            )
    return cfg, db, volume_id, root_id, root, ids, group_id, second_path


class FakeContext:
    def checkpoint(self):
        return None

    def progress(self, value, message=None):
        return None


def test_candidate_search_get_leaves_every_table_untouched(tmp_path):
    cfg, db, volume_id, root_id, root, ids, group_id, second_path = _setup(tmp_path)
    conn = db.conn()
    service = CatalogService(db, cfg)

    before = _snapshot(conn)
    fresh = service.duplicate_candidates()
    assert fresh["visual_candidates"], "expected a fresh visual pair"
    assert _snapshot(conn) == before

    # One source changes on disk: its cached fingerprint is now stale evidence.
    Image.new("RGB", (160, 120), "black").save(second_path, "JPEG", quality=78)

    result = service.duplicate_candidates()
    after = _snapshot(conn)

    assert after == before, "GET must not touch any table"
    assert result["stale_images"] == [ids[1]]
    assert result["visual_candidates"] == []
    assert result["exact_pairs"] == []
    assert result["indexed_images"] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM fingerprints WHERE image_id=?", (ids[1],)
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM duplicate_members WHERE group_id=?", (group_id,)
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM duplicate_groups WHERE id=?", (group_id,)
    ).fetchone()[0] == 1


def test_confirmation_job_still_cleans_up_what_get_left(tmp_path):
    cfg, db, volume_id, root_id, root, ids, group_id, second_path = _setup(tmp_path)
    conn = db.conn()
    service = CatalogService(db, cfg)

    Image.new("RGB", (160, 120), "black").save(second_path, "JPEG", quality=78)
    detected = service.duplicate_candidates()
    assert detected["stale_images"] == [ids[1]]
    assert conn.execute(
        "SELECT COUNT(*) FROM fingerprints WHERE image_id=?", (ids[1],)
    ).fetchone()[0] == 1

    stats = service.run_duplicate_confirmation_root({"root_id": root_id}, FakeContext())
    assert stats["stale"] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM fingerprints WHERE image_id=?", (ids[1],)
    ).fetchone()[0] == 0
    # The stale member is dropped; the group then holds a single member and is
    # pruned, taking the remaining member with it via ON DELETE CASCADE.
    assert conn.execute(
        "SELECT COUNT(*) FROM duplicate_members WHERE image_id=?", (ids[1],)
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM duplicate_groups WHERE id=?", (group_id,)
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM duplicate_members WHERE image_id=?", (ids[0],)
    ).fetchone()[0] == 0


def test_candidates_route_is_read_only(client, tmp_path):
    db = client.app.state.db
    conn = db.conn()
    anchor = tmp_path / "vol"
    root = anchor / "collection"
    root.mkdir(parents=True)
    volume_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO volumes (id, anchor, status) VALUES (?, ?, 'online')",
        (volume_id, str(anchor)),
    )
    source = Image.new("RGB", (120, 90), "white")
    first_path = root / "first.png"
    second_path = root / "second.png"
    source.save(first_path, "PNG")
    source.save(second_path, "PNG")
    ids = [uuid.uuid4().hex, uuid.uuid4().hex]
    for iid, filename in zip(ids, ("first.png", "second.png")):
        conn.execute(
            "INSERT INTO images "
            "(id, volume_id, relative_path, filename, extension, scan_status) "
            "VALUES (?, ?, ?, ?, ?, 'ok')",
            (iid, volume_id, "collection/" + filename, filename, ".png"),
        )
        with db.tx() as tx:
            store_fingerprint(tx, iid, compute_fingerprint(root / filename))

    before = _snapshot(conn)
    Image.new("RGB", (120, 90), "black").save(second_path, "PNG")

    first = client.get("/api/duplicates/candidates")
    assert first.status_code == 200, first.text
    middle = _snapshot(conn)
    second = client.get("/api/duplicates/candidates")
    assert second.status_code == 200, second.text
    after = _snapshot(conn)

    assert middle == before and after == before, "GET mutated the catalogue"
    payload = first.json()
    assert payload["stale_images"] == [ids[1]]
    assert payload["visual_candidates"] == []
    assert payload["exact_pairs"] == []
    assert second.json() == payload


def test_vanished_file_is_stale_but_catalogue_untouched(client, tmp_path):
    """A file deleted after indexing is reported stale without any write.

    The freshness probe used to go through image_file(), which wrote
    scan_status='missing' during the GET; it now resolves the path read-only
    and leaves the row for the background jobs to handle.
    """
    db = client.app.state.db
    service = client.app.state.catalog
    cfg = client.app.state.cfg
    conn = db.conn()
    anchor = tmp_path / "vol"
    root_dir = anchor / "collection"
    root_dir.mkdir(parents=True)
    volume_id = uuid.uuid4().hex
    root_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO volumes (id, anchor, status) VALUES (?, ?, 'online')",
        (volume_id, str(anchor)),
    )
    conn.execute(
        "INSERT INTO roots (id, volume_id, relative_path) VALUES (?, ?, 'collection')",
        (root_id, volume_id),
    )
    source = Image.new("RGB", (120, 90), "white")
    for x in range(15, 100):
        for y in range(10, 75):
            source.putpixel((x, y), (20, 80, 160))
    first_path = root_dir / "first.png"
    second_path = root_dir / "second.png"
    source.save(first_path, "PNG")
    source.save(second_path, "PNG")
    ids = [uuid.uuid4().hex, uuid.uuid4().hex]
    for iid, path in zip(ids, (first_path, second_path)):
        st = path.stat()
        conn.execute(
            "INSERT INTO images "
            "(id, volume_id, relative_path, filename, extension, scan_status, "
            "file_size, mtime_ns) VALUES (?, ?, ?, ?, ?, 'ok', ?, ?)",
            (iid, volume_id, "collection/" + path.name, path.name, ".png",
             st.st_size, st.st_mtime_ns),
        )
        with db.tx() as tx:
            store_fingerprint(tx, iid, compute_fingerprint(path))

    # Sanity: with both files present the pair is a live candidate.
    assert service.duplicate_candidates()["visual_candidates"]

    before = _snapshot(conn)
    second_path.unlink()  # file vanishes; the catalogue still says scan_status='ok'

    service_result = service.duplicate_candidates()
    assert service_result["stale_images"] == [ids[1]]
    assert service_result["visual_candidates"] == []
    assert service_result["exact_pairs"] == []
    assert _snapshot(conn) == before, "service-level read mutated the catalogue"
    assert conn.execute(
        "SELECT scan_status FROM images WHERE id=?", (ids[1],)
    ).fetchone()[0] == "ok"

    # Repeating through the HTTP route keeps the same read-only semantics.
    first = client.get("/api/duplicates/candidates")
    assert first.status_code == 200, first.text
    second = client.get("/api/duplicates/candidates")
    assert second.status_code == 200, second.text
    assert first.json()["stale_images"] == [ids[1]]
    assert second.json() == first.json()
    assert _snapshot(conn) == before, "route-level read mutated the catalogue"

    # The background scan still detects the vanished file the normal way and
    # marks it missing; afterwards the read no longer reports it at all.
    stats = scan_root(
        db, cfg,
        {"id": volume_id, "anchor": str(anchor)},
        {"relative_path": "collection", "exclusions_json": None},
        FakeContext(),
    )
    assert stats["missing"] == 1
    assert conn.execute(
        "SELECT scan_status FROM images WHERE id=?", (ids[1],)
    ).fetchone()[0] == "missing"
    cleanup = service.duplicate_candidates()
    assert cleanup["stale_images"] == []
    assert cleanup["visual_candidates"] == []