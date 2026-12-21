"""Stage A1: metadata infrastructure foundations.

Covers the audit v2 D4-D8 decisions: inline-vs-file threshold over exact
original bytes, SHA-256 provenance, crash-safe garbage collection without
ref_count, schema constraints (exactly-one-of raw storage, cascade, video
frame uniqueness and single poster), and FTS trigger synchronization.
"""

import sqlite3
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from core.metadata.limits import INLINE_THRESHOLD_BYTES, MAX_RAW_SIZE_BYTES
from core.metadata.store import MetadataStore, RawTooLargeError, attach_source, compute_sha256
from database import repository as repo
from database.db import Database, REQUIRED_TABLES, SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path):
    data_dir = tmp_path / "data"
    db = Database(data_dir / "imagevault.db")
    db.init()
    conn = db.conn()
    vol = repo.insert_volume(conn, {"anchor": "X:/", "status": "online"})
    iid = repo.insert_image(conn, {
        "volume_id": vol, "relative_path": "a.png", "filename": "a.png",
        "extension": ".png"})
    vid = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO videos (id, volume_id, relative_path, filename, extension) "
        "VALUES (?, ?, 'v.mp4', 'v.mp4', '.mp4')", (vid, vol))
    return {"db": db, "conn": conn, "store": MetadataStore(data_dir),
            "data_dir": data_dir, "image_id": iid, "video_id": vid}


def _source_row(conn, env, media, **over):
    row = {
        "id": uuid.uuid4().hex,
        f"{media}_id": env["image_id"] if media == "image" else env["video_id"],
        "source_type": "exif" if media == "image" else "comment",
        "source_origin": "embedded",
        "locator": "loc",
        "occurrence": 0,
        "raw_size": 0,
        "raw_sha256": "0" * 64,
    }
    row.update(over)
    return row


def test_inline_threshold_boundary(env):
    conn, store = env["conn"], env["store"]
    small = b"x" * INLINE_THRESHOLD_BYTES
    big = b"x" * (INLINE_THRESHOLD_BYTES + 1)

    size, sha, inline, blob = store.store(conn, small)
    assert (size, inline, blob) == (INLINE_THRESHOLD_BYTES, small, None)
    assert sha == compute_sha256(small)

    size, sha, inline, blob = store.store(conn, big)
    assert inline is None and blob == sha
    assert store.blob_path(sha).is_file()
    assert store.blob_path(sha).parent.name == sha[:2]
    assert store.load(inline, blob) == big


def test_sha256_over_original_bytes_and_dedup(env):
    conn, store = env["conn"], env["store"]
    raw = b"workflow" * 40000  # > 256 KiB
    size1, sha1, _, blob1 = store.store(conn, raw)
    path1 = store.blob_path(blob1)
    mtime = path1.stat().st_mtime_ns
    size2, sha2, _, blob2 = store.store(conn, raw)
    assert sha1 == sha2 and blob1 == blob2
    assert path1.stat().st_mtime_ns == mtime  # existing file not rewritten
    assert store.load(None, blob2) == raw


def test_raw_too_large(env):
    conn, store = env["conn"], env["store"]
    with pytest.raises(RawTooLargeError):
        store.store(conn, b"y" * (MAX_RAW_SIZE_BYTES + 1))


def test_gc_removes_unreferenced_blob(env):
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    assert blob == sha
    assert store.collect_garbage(conn) == 1
    assert not store.blob_path(sha).exists()
    assert conn.execute("SELECT COUNT(*) FROM metadata_blobs").fetchone()[0] == 0


def test_gc_keeps_referenced_blob(env):
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    repo.insert_metadata_source(conn, "image", _source_row(
        conn, env, "image", raw_sha256=sha, raw_size=len(blob) * 0 + INLINE_THRESHOLD_BYTES + 1,
        blob_sha256=blob))
    assert store.collect_garbage(conn) == 0
    assert store.blob_path(sha).exists()


def test_gc_retries_interrupted_leftover(env):
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    conn.execute("UPDATE metadata_blobs SET status='deleting' WHERE sha256=?", (blob,))
    # Crash before the file was removed: the next GC must finish the job.
    assert store.collect_garbage(conn) == 1
    assert not store.blob_path(sha).exists()
    assert conn.execute("SELECT COUNT(*) FROM metadata_blobs").fetchone()[0] == 0


def test_gc_reverts_leftover_that_became_referenced(env):
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    conn.execute("UPDATE metadata_blobs SET status='deleting' WHERE sha256=?", (blob,))
    repo.insert_metadata_source(conn, "image", _source_row(
        conn, env, "image", raw_sha256=sha, raw_size=INLINE_THRESHOLD_BYTES + 1,
        blob_sha256=blob))
    assert store.collect_garbage(conn) == 0
    row = conn.execute("SELECT status FROM metadata_blobs WHERE sha256=?", (blob,)).fetchone()
    assert row["status"] == "active"
    assert store.blob_path(sha).exists()


def test_source_requires_exactly_one_raw_storage(env):
    conn = env["conn"]
    base = _source_row(conn, env, "image", raw_size=10, raw_sha256="a" * 64)
    with pytest.raises(sqlite3.IntegrityError):  # both set
        repo.insert_metadata_source(conn, "image", {
            **base, "raw_inline": b"abc", "blob_sha256": "b" * 64})
    with pytest.raises(sqlite3.IntegrityError):  # neither set
        repo.insert_metadata_source(conn, "image", dict(base))
    sid = repo.insert_metadata_source(conn, "image", {**base, "raw_inline": b"abc"})
    assert repo.get_metadata_source(conn, "image", sid)["raw_inline"] == b"abc"


def test_cascade_from_image_keeps_blob_for_gc(env):
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    sid = repo.insert_metadata_source(conn, "image", _source_row(
        conn, env, "image", id="1" * 32, raw_sha256=sha,
        raw_size=INLINE_THRESHOLD_BYTES + 1, blob_sha256=blob))
    sid2 = repo.insert_metadata_source(conn, "image", _source_row(
        conn, env, "image", id="2" * 32, locator="loc2", raw_sha256="d" * 64,
        raw_size=4, raw_inline=b"abcd"))
    repo.upsert_image_metadata(conn, {"image_id": env["image_id"], "prompt": "p"})
    repo.insert_metadata_conflict(conn, "image", {
        "image_id": env["image_id"], "field_name": "prompt",
        "source_a_id": sid, "source_b_id": sid2, "values_json": "{}"})
    conn.execute("DELETE FROM images WHERE id=?", (env["image_id"],))
    assert repo.list_metadata_sources(conn, "image", env["image_id"]) == []
    assert repo.get_image_metadata(conn, env["image_id"]) is None
    assert repo.list_metadata_conflicts(conn, "image", env["image_id"]) == []
    # The blob row survives with a NULL reference and is collectable.
    assert conn.execute("SELECT status FROM metadata_blobs WHERE sha256=?", (blob,)).fetchone()
    assert store.collect_garbage(conn) == 1


def test_video_frames_unique_ts_and_single_poster(env):
    conn, vid = env["conn"], env["video_id"]

    def frame(fid, ts, kind):
        conn.execute(
            "INSERT INTO video_frames (id, video_id, ts_ms, relative_path, kind) "
            "VALUES (?, ?, ?, ?, ?)", (fid, vid, ts, f"f/{fid}.webp", kind))

    frame(uuid.uuid4().hex, 0, "first")
    with pytest.raises(sqlite3.IntegrityError):
        frame(uuid.uuid4().hex, 0, "interval")  # same ts -> UNIQUE violation
    frame(uuid.uuid4().hex, 100, "poster")
    with pytest.raises(sqlite3.IntegrityError):
        frame(uuid.uuid4().hex, 200, "poster")  # second poster for same video
    frame(uuid.uuid4().hex, 300, "scene")  # poster + other kinds coexist


def test_videos_status_columns_default_pending(env):
    row = env["conn"].execute(
        "SELECT ffprobe_status, poster_status FROM videos WHERE id=?",
        (env["video_id"],)).fetchone()
    assert row["ffprobe_status"] == "pending"
    assert row["poster_status"] == "pending"


def test_metadata_fts_triggers_sync(env):
    conn = env["conn"]
    repo.upsert_image_metadata(conn, {"image_id": env["image_id"], "prompt": "alpha"})
    rows = conn.execute(
        "SELECT prompt FROM metadata_fts WHERE media_type='image' AND media_id=?",
        (env["image_id"],)).fetchall()
    assert [r["prompt"] for r in rows] == ["alpha"]
    repo.upsert_image_metadata(conn, {"image_id": env["image_id"], "prompt": "beta"})
    rows = conn.execute(
        "SELECT prompt FROM metadata_fts WHERE media_type='image' AND media_id=?",
        (env["image_id"],)).fetchall()
    assert [r["prompt"] for r in rows] == ["beta"]
    repo.upsert_video_metadata(conn, {"video_id": env["video_id"], "prompt": "gamma"})
    rows = conn.execute(
        "SELECT prompt FROM metadata_fts WHERE media_type='video'").fetchall()
    assert [r["prompt"] for r in rows] == ["gamma"]
    conn.execute("DELETE FROM videos WHERE id=?", (env["video_id"],))
    rows = conn.execute(
        "SELECT prompt FROM metadata_fts WHERE media_type='video'").fetchall()
    assert rows == []


def test_repository_metadata_crud_roundtrip(env):
    conn = env["conn"]
    sid = repo.insert_metadata_source(conn, "video", _source_row(
        conn, env, "video", id="1" * 32, raw_sha256="c" * 64,
        raw_size=4, raw_inline=b"abcd"))
    sid2 = repo.insert_metadata_source(conn, "video", _source_row(
        conn, env, "video", id="2" * 32, locator="loc2", raw_sha256="e" * 64,
        raw_size=4, raw_inline=b"efgh"))
    repo.set_metadata_source_status(conn, "video", sid, "stale", checked_at="t")
    repo.set_metadata_source_parse(conn, "video", sid, "ok", "wangp", "1.0")
    src = repo.get_metadata_source(conn, "video", sid)
    assert src["source_status"] == "stale" and src["parse_status"] == "ok"
    assert repo.list_metadata_sources(conn, "video", env["video_id"])[0]["id"] == sid

    cid = repo.insert_metadata_conflict(conn, "video", {
        "video_id": env["video_id"], "field_name": "seed",
        "source_a_id": sid, "source_b_id": sid2,
        "values_json": '{"a":1,"b":2}'})
    repo.set_metadata_conflict_status(conn, "video", cid, "resolved")
    assert repo.list_metadata_conflicts(
        conn, "video", env["video_id"])[0]["status"] == "resolved"


def test_new_schema_tables_present(env):
    tables = {row["name"] for row in env["conn"].execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"metadata_blobs", "image_metadata_sources", "video_metadata_sources",
            "image_metadata", "video_metadata", "image_metadata_conflicts",
            "video_metadata_conflicts", "metadata_fts"} <= tables
    assert env["db"].conn().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


# --- audit follow-up: GC transaction, temp files, FK RESTRICT, FTS control ---

def test_gc_rejects_caller_open_transaction(env):
    conn = env["conn"]
    conn.execute("BEGIN")
    try:
        with pytest.raises(RuntimeError, match="open transaction"):
            env["store"].collect_garbage(conn)
    finally:
        conn.execute("ROLLBACK")


def test_gc_keeps_blob_when_reference_added_after_marking(env):
    """Deterministic interleaving: a source reference committed between the
    phase-1 mark and the file phase makes GC keep the blob alive."""
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    other = sqlite3.connect(env["data_dir"] / "imagevault.db")
    other.execute("PRAGMA foreign_keys=ON")

    def hook():
        other.execute(
            "INSERT INTO image_metadata_sources "
            "(id, image_id, source_type, source_origin, locator, raw_size, "
            " raw_sha256, blob_sha256) VALUES (?,?,?,?,?,?,?,?)",
            ("c" * 32, env["image_id"], "exif", "embedded", "loc",
             INLINE_THRESHOLD_BYTES + 1, "a" * 64, blob))
        other.commit()  # release the write lock so GC can continue

    removed = store.collect_garbage(conn, _after_mark=hook)
    other.close()
    assert removed == 0
    row = conn.execute(
        "SELECT status FROM metadata_blobs WHERE sha256=?", (blob,)).fetchone()
    assert row["status"] == "active"
    assert store.blob_path(sha).exists()
    assert conn.execute(
        "SELECT COUNT(*) FROM image_metadata_sources").fetchone()[0] == 1


def test_gc_recovers_after_crash_before_row_deletion(env):
    """Crash after the file was removed but before phase 2: the leftover
    deleting row without a file is removed on the next GC run."""
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    conn.execute("UPDATE metadata_blobs SET status='deleting' WHERE sha256=?", (blob,))
    store.blob_path(sha).unlink()  # simulate the crash between phases

    assert store.collect_garbage(conn) == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM metadata_blobs").fetchone()[0] == 0
    assert not store.blob_path(sha).exists()


def test_gc_recovers_after_crash_before_file_deletion(env):
    """Crash after the phase-1 mark but before the file phase: the leftover
    deleting row with its file is cleaned on the next GC run."""
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    conn.execute("UPDATE metadata_blobs SET status='deleting' WHERE sha256=?", (blob,))

    assert store.collect_garbage(conn) == 1
    assert not store.blob_path(sha).exists()


def test_store_and_gc_concurrent_same_sha(env):
    """store() and GC race on one SHA; after both finish no source may
    reference a missing blob file."""
    raw = b"w" * (INLINE_THRESHOLD_BYTES + 300)
    db = env["db"]
    errors = []

    def writer():
        try:
            for i in range(15):
                # store + source registration in ONE transaction: the blob
                # row and its reference become visible together, so GC can
                # never collect a blob that a writer is about to reference.
                with db.tx() as c:
                    attach_source(c, env["store"], "image", env["image_id"], raw,
                                  source_type="exif", source_origin="embedded",
                                  id=f"{i:032d}", locator=f"loc{i}")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def gc_worker():
        try:
            other_db = Database(env["data_dir"] / "imagevault.db")
            for _ in range(15):
                other_db.conn().execute("PRAGMA busy_timeout=2000")
                env["store"].collect_garbage(other_db.conn())
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=gc_worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # Final GC: everything referenced by a source must survive with its file.
    env["store"].collect_garbage(env["conn"])
    rows = env["conn"].execute(
        "SELECT blob_sha256 FROM image_metadata_sources WHERE blob_sha256 IS NOT NULL"
    ).fetchall()
    assert len(rows) == 15
    for row in rows:
        assert env["store"].blob_path(row["blob_sha256"]).exists()


def test_blob_delete_restricted_while_referenced(env):
    conn, store = env["conn"], env["store"]
    _, sha, _, blob = store.store(conn, b"z" * (INLINE_THRESHOLD_BYTES + 1))
    repo.insert_metadata_source(conn, "image", _source_row(
        conn, env, "image", raw_sha256=sha, raw_size=INLINE_THRESHOLD_BYTES + 1,
        blob_sha256=blob))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM metadata_blobs WHERE sha256=?", (blob,))
    assert store.blob_path(sha).exists()


def test_parallel_store_same_sha_publishes_once(env):
    store = env["store"]
    db = env["db"]
    raw = b"q" * (INLINE_THRESHOLD_BYTES + 500)
    barrier = threading.Barrier(2)
    results = []

    def worker():
        barrier.wait()
        results.append(store.store(db.conn(), raw))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results[0][:2] == results[1][:2]
    sha = results[0][1]
    assert store.blob_path(sha).exists()
    assert store.load(None, results[0][3]) == raw
    leftovers = [p for p in store.blobs_dir.rglob("*")
                 if p.name.startswith(".blob-")]
    assert leftovers == []


def test_store_error_removes_temp_file(env, monkeypatch):
    import core.metadata.store as store_mod
    store, conn = env["store"], env["conn"]
    raw = b"e" * (INLINE_THRESHOLD_BYTES + 10)

    def boom(*args):
        raise OSError("boom")

    monkeypatch.setattr(store_mod.os, "replace", boom)
    with pytest.raises(OSError):
        store.store(conn, raw)
    sha = compute_sha256(raw)
    assert not store.blob_path(sha).exists()
    assert list(store.blobs_dir.rglob(".blob-*")) == []


def test_fts_triggers_and_table_in_schema_control(env):
    assert "metadata_fts" in REQUIRED_TABLES
    triggers = {row["name"] for row in env["conn"].execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"trg_im_fts_ai", "trg_im_fts_au", "trg_im_fts_ad",
            "trg_vm_fts_ai", "trg_vm_fts_au", "trg_vm_fts_ad"} <= triggers


def test_cascade_image_removes_fts_row(env):
    conn = env["conn"]
    repo.upsert_image_metadata(conn, {"image_id": env["image_id"], "prompt": "delta"})
    assert conn.execute(
        "SELECT COUNT(*) FROM metadata_fts WHERE media_id=?",
        (env["image_id"],)).fetchone()[0] == 1
    conn.execute("DELETE FROM images WHERE id=?", (env["image_id"],))
    assert conn.execute(
        "SELECT COUNT(*) FROM metadata_fts WHERE media_id=?",
        (env["image_id"],)).fetchone()[0] == 0


# --- audit follow-up 3: store+insert window and cross-process safety ---

def test_attach_source_window_closed(env):
    """Deterministic reproduction of the old window: a writer holds its
    transaction open between store() and the source insert while GC runs.
    GC blocks on the write lock, sees the committed reference afterwards and
    keeps the blob; the source never references a deleted file."""
    db, store = env["db"], env["store"]
    raw = b"r" * (INLINE_THRESHOLD_BYTES + 100)
    started = threading.Event()
    release = threading.Event()
    outcome = {}

    def writer():
        with db.tx() as c:
            outcome["sid"] = attach_source(
                c, store, "image", env["image_id"], raw,
                source_type="exif", source_origin="embedded", locator="loc")
            started.set()
            release.wait(10)

    def gc_worker():
        other = Database(env["data_dir"] / "imagevault.db")
        outcome["removed"] = store.collect_garbage(other.conn())

    wt = threading.Thread(target=writer)
    wt.start()
    assert started.wait(10)
    gt = threading.Thread(target=gc_worker)
    gt.start()
    release.set()  # let the writer commit; GC then proceeds
    wt.join(15)
    gt.join(15)
    assert not wt.is_alive() and not gt.is_alive()
    assert outcome["removed"] == 0
    assert store.blob_path(compute_sha256(raw)).exists()
    src = repo.get_metadata_source(env["conn"], "image", outcome["sid"])
    assert src is not None and src["source_status"] == "ok"


def test_attach_source_after_full_gc_restores_blob(env):
    """The old invalid-result window: a standalone store() whose blob was
    fully collected, then attach_source() re-stores atomically."""
    conn, store, db = env["conn"], env["store"], env["db"]
    raw = b"t" * (INLINE_THRESHOLD_BYTES + 50)
    _, sha, _, _ = store.store(conn, raw)
    assert store.collect_garbage(conn) == 1
    assert not store.blob_path(sha).exists()

    with db.tx() as c:
        sid = attach_source(c, store, "image", env["image_id"], raw,
                            source_type="exif", source_origin="embedded",
                            locator="loc")
    assert store.blob_path(sha).exists()
    src = repo.get_metadata_source(conn, "image", sid)
    assert src["blob_sha256"] == sha and src["raw_sha256"] == sha


def test_cross_process_store_vs_gc(env):
    """A separate process performs store+attach in one transaction while the
    main process runs GC; the committed source must keep its file."""
    script = env["data_dir"] / "writer.py"
    script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from database.db import Database\n"
        "from core.metadata.store import MetadataStore, attach_source\n"
        "db_path = Path(sys.argv[1])\n"
        "db = Database(db_path)\n"
        "store = MetadataStore(db_path.parent)\n"
        "time.sleep(0.3)\n"
        "with db.tx() as c:\n"
        "    attach_source(c, store, 'image', sys.argv[2], b'x' * (256 * 1024 + 64),\n"
        "                  source_type='exif', source_origin='embedded', locator='cross')\n"
        "print('ok')\n",
        encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(script), str(env["data_dir"] / "imagevault.db"),
         env["image_id"]],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(3):
        env["store"].collect_garbage(env["conn"])
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err.decode(errors="replace")

    rows = repo.list_metadata_sources(env["conn"], "image", env["image_id"])
    assert len(rows) == 1
    blob = rows[0]["blob_sha256"]
    assert blob is not None
    assert env["store"].blob_path(blob).exists()


def test_attach_source_requires_open_transaction(env):
    """Without an open transaction attach_source refuses instead of silently
    reopening the store/insert race; nothing is written."""
    with pytest.raises(RuntimeError, match="open transaction"):
        attach_source(env["conn"], env["store"], "image", env["image_id"],
                      b"n" * (INLINE_THRESHOLD_BYTES + 5),
                      source_type="exif", source_origin="embedded",
                      locator="loc")
    assert env["conn"].execute(
        "SELECT COUNT(*) FROM metadata_blobs").fetchone()[0] == 0
    assert not list(env["store"].blobs_dir.glob("*/*.bin"))


def test_rollback_orphan_file_swept_by_gc(env):
    """A writer transaction that rolls back after store() published the file
    leaves an orphan; the next GC run sweeps it under the write lock."""
    db, store, conn = env["db"], env["store"], env["conn"]
    raw = b"o" * (INLINE_THRESHOLD_BYTES + 70)
    sha = compute_sha256(raw)
    with pytest.raises(RuntimeError):
        with db.tx() as c:
            attach_source(c, store, "image", env["image_id"], raw,
                          source_type="exif", source_origin="embedded",
                          locator="loc")
            raise RuntimeError("boom")  # rollback after the file is published
    assert store.blob_path(sha).exists()  # orphan file after rollback
    assert conn.execute(
        "SELECT COUNT(*) FROM metadata_blobs WHERE sha256=?",
        (sha,)).fetchone()[0] == 0
    store.collect_garbage(conn)
    assert not store.blob_path(sha).exists()  # swept by the next GC run
