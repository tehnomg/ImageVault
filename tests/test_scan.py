import os, uuid
from PIL import Image
from tests.util import register_and_scan, find_image, rescan, wait_idle

def test_scan_counts(client, sample):
    register_and_scan(client, sample)
    data = client.get("/api/images", params={"page_size": 200}).json()
    assert data["total"] == 12
    st = {}
    for it in data["items"]:
        st[it["scan_status"]] = st.get(it["scan_status"], 0) + 1
    assert st.get("ok") == 11 and st.get("corrupt") == 1

def test_thumbnails_directories_are_silently_ignored(client, sample):
    from PIL import Image

    thumbnails = sample / "separate-library" / "thumbnails"
    thumbnails.mkdir(parents=True)
    Image.new("RGB", (20, 20), "purple").save(thumbnails / "generated.webp")

    vid, _ = register_and_scan(client, sample)
    assert client.get("/api/images").json()["total"] == 12
    assert not client.get(
        "/api/images", params={"q": "generated.webp", "page_size": 20}
    ).json()["items"]

    # A thumbnail path catalogued by an older version must not be marked
    # missing merely because the service directory is now silently ignored.
    iid = uuid.uuid4().hex
    client.app.state.db.conn().execute(
        "INSERT INTO images "
        "(id, volume_id, relative_path, filename, extension, scan_status) "
        "VALUES (?,?,?,?,?,?)",
        (iid, vid, "separate-library/thumbnails/old.webp",
         "old.webp", ".webp", "ok"),
    )
    rescan(client, vid)
    row = client.app.state.db.conn().execute(
        "SELECT scan_status FROM images WHERE id=?", (iid,)
    ).fetchone()
    assert row["scan_status"] == "ok"


def test_incremental_no_rework(client, sample):
    vid, _ = register_and_scan(client, sample)
    db = client.app.state.db
    jobs_before = db.conn().execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"]
    img = find_image(client, "solid.png")
    thumb = client.app.state.cfg.thumbs_dir / img["id"][:2] / (img["id"] + ".webp")
    mtime = thumb.stat().st_mtime_ns
    rescan(client, vid)
    jobs_after = db.conn().execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"]
    # One scan job plus one automatic embedding job for images not yet indexed.
    assert jobs_after == jobs_before + 2
    assert thumb.stat().st_mtime_ns == mtime

def test_change_invalidates(client, sample):
    vid, _ = register_and_scan(client, sample)
    db = client.app.state.db
    img = find_image(client, "gradient.png")
    db.conn().execute(
        "INSERT INTO analyses (id, image_id, profile, status, result_json) VALUES (?,?,?,?,?)",
        (uuid.uuid4().hex, img["id"], "description", "completed", "{}"))
    p = sample / "gradient.png"
    Image.new("RGB", (300, 200), (1, 2, 3)).save(p)
    st = p.stat(); os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    rescan(client, vid)
    assert db.conn().execute("SELECT stale FROM analyses WHERE image_id=?",
                             (img["id"],)).fetchone()["stale"] == 1
    meta = client.get(f"/api/images/{img['id']}").json()
    assert (meta["width"], meta["height"]) == (300, 200)

def test_missing(client, sample):
    vid, _ = register_and_scan(client, sample)
    img = find_image(client, "gradient_q40.jpg")
    (sample / "gradient_q40.jpg").unlink()
    rescan(client, vid)
    assert client.get(f"/api/images/{img['id']}").json()["scan_status"] == "missing"
    assert client.get(f"/api/images/{img['id']}/original").status_code == 404

def test_offline_not_deletable(client, sample):
    vid, _ = register_and_scan(client, sample)
    img = find_image(client, "solid.png")
    client.app.state.db.conn().execute("UPDATE volumes SET status='offline' WHERE id=?", (vid,))
    assert client.get(f"/api/images/{img['id']}/original").status_code == 409
    assert client.get("/api/images").json()["total"] == 12

def test_missing_rows_are_updated_in_bounded_batches(client, sample):
    from database import repository as repo

    vid, _ = register_and_scan(client, sample)
    db = client.app.state.db
    conn = db.conn()
    image_ids = [uuid.uuid4().hex for _ in range(1001)]
    rows = [
        (iid, vid, f"batch-missing/{i}.png", f"{i}.png", ".png", "ok")
        for i, iid in enumerate(image_ids)
    ]
    already_missing = uuid.uuid4().hex
    rows.append((already_missing, vid, "batch-missing/already.png",
                 "already.png", ".png", "missing"))
    with db.tx():
        conn.executemany(
            "INSERT INTO images "
            "(id, volume_id, relative_path, filename, extension, scan_status) "
            "VALUES (?,?,?,?,?,?)",
            rows,
        )

    with db.tx():
        updated = repo.mark_images_missing(conn, [*image_ids, already_missing])

    assert updated == 1001
    count = conn.execute(
        "SELECT COUNT(*) FROM images "
        "WHERE volume_id=? AND relative_path LIKE 'batch-missing/%' "
        "AND scan_status='missing'",
        (vid,),
    ).fetchone()[0]
    assert count == 1002


def test_missing_check_is_scoped_to_scanned_root(client, sample):
    left = sample / "left"
    right = sample / "right"
    left.mkdir()
    right.mkdir()
    Image.new("RGB", (20, 20), "red").save(left / "left.png")
    Image.new("RGB", (20, 20), "blue").save(right / "right.png")

    response = client.post("/api/volumes", json={"path": str(sample)})
    assert response.status_code == 200, response.text
    volume = response.json()
    vid = volume["id"]
    base_rel = os.path.relpath(
        os.path.realpath(sample),
        os.path.realpath(volume["anchor"]),
    ).replace(chr(92), "/")
    if base_rel == ".":
        base_rel = ""

    root_ids = {}
    for name in ("left", "right"):
        relative = f"{base_rel}/{name}".strip("/")
        created = client.post(
            f"/api/volumes/{vid}/roots",
            json={"relative_path": relative},
        )
        assert created.status_code == 200, created.text
        root_ids[name] = created.json()["id"]

    for name in ("left", "right"):
        started = client.post(f"/api/roots/{root_ids[name]}/scan")
        assert started.status_code == 200, started.text
        wait_idle(client)

    right_row = find_image(client, "right.png")
    (left / "left.png").unlink()
    started = client.post(f"/api/roots/{root_ids['left']}/scan")
    assert started.status_code == 200, started.text
    wait_idle(client)

    right_after = client.get(f"/api/images/{right_row['id']}").json()
    assert right_after["scan_status"] == "ok"


def test_missing_rows_are_marked_in_one_transaction(client, sample, monkeypatch):
    from database import repository as repo

    vid, _ = register_and_scan(client, sample)
    # These three files are part of tests.make_test_data.build_sample_tree.
    missing_names = ("gradient_q40.jpg", "solid.png", "anim.webp")
    for name in missing_names:
        (sample / name).unlink()

    calls = []
    original = repo.mark_images_missing

    def tracked(conn, image_ids):
        ids = list(image_ids)
        calls.append((len(ids), conn.in_transaction))
        return original(conn, ids)

    monkeypatch.setattr("core.scanner.repo.mark_images_missing", tracked)
    rescan(client, vid)

    assert calls == [(len(missing_names), True)]
    for name in missing_names:
        image = find_image(client, name)
        assert image["scan_status"] == "missing"
