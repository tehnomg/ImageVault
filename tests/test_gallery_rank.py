"""Stage C: GET /api/gallery/rank must agree with GET /api/images exactly.

The rank endpoint backs the scroll-anchor restore: the client asks for the
position of one image inside the *current* selection and jumps straight to
the page containing it. Every answer is therefore cross-checked against the
full ordered list served by /api/images under identical conditions.
"""

import io
import os

from PIL import Image

from database import repository as repo
from tests.util import register_and_scan

ORDERS = ["name", "mtime", "size", "created", "scanned"]
DIRECTIONS = ["asc", "desc"]


def full_items(client, **params):
    params.setdefault("page_size", 200)
    r = client.get("/api/images", params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] <= 200, "test trees must stay inside one page"
    return body["items"]


def full_ids(client, **params):
    return [item["id"] for item in full_items(client, **params)]


def rank_of(client, image_id, **params):
    params["image_id"] = image_id
    r = client.get("/api/gallery/rank", params=params)
    assert r.status_code == 200, r.text
    return r.json()["rank"]


def assert_ranks_match(client, ids, **params):
    for expected, image_id in enumerate(ids):
        got = rank_of(client, image_id, **params)
        assert got == expected, (
            f"rank mismatch for {image_id} under {params}: got {got}, want {expected}")


def sqlite_order(rows, get_key, desc, nulls_last):
    """Mirror of SQLite ORDER BY <key> [direction], i.id (id tie-break is ASC).

    SQLite places NULLs first on ASC and last on DESC; the created ordering
    pins its NULL group last in both directions. The id tie-break is always
    ascending, which the initial stable pass reproduces.
    """
    rows = sorted(rows, key=lambda r: r["id"])
    nulls = [r for r in rows if get_key(r) is None]
    vals = [r for r in rows if get_key(r) is not None]
    vals.sort(key=get_key, reverse=desc)
    return (vals + nulls) if nulls_last else (nulls + vals)


KEYS = {
    # Test filenames are ASCII, so .lower() reproduces SQLite's ASCII-only
    # NOCASE folding for the name key.
    "name": lambda r: r["filename"].lower(),
    "mtime": lambda r: r["mtime_ns"],
    "size": lambda r: r["file_size"],
    "scanned": lambda r: r["scanned_at"],
    "created": lambda r: r["created_at_fs"],
}


def assert_list_matches_mirror(client, volume_id, order, direction):
    items = full_items(client, volume_id=volume_id, order=order, direction=direction)
    nulls_last = order == "created" or direction == "desc"
    expected = sqlite_order(items, KEYS[order], direction == "desc", nulls_last)
    assert [r["id"] for r in items] == [r["id"] for r in expected], (
        f"list_images ordering for {order}/{direction} deviates from its own ORDER BY contract")
    return [r["id"] for r in items]


def test_rank_matches_full_list_for_every_order_and_direction(client, sample):
    volume_id, _ = register_and_scan(client, sample)
    ids = full_ids(client, volume_id=volume_id)
    assert len(ids) >= 10

    for order in ORDERS:
        for direction in DIRECTIONS:
            ordered = assert_list_matches_mirror(client, volume_id, order, direction)
            assert sorted(ordered) == sorted(ids)
            assert_ranks_match(client, ordered, volume_id=volume_id,
                               order=order, direction=direction)


def _png_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (6, 6), color).save(buf, format="PNG")
    return buf.getvalue()


def _build_rank_tree(root):
    """Nested folders, a case-different name pair and two byte-identical files
    so that name, size and mtime ties actually occur."""
    (root / "sub" / "deep").mkdir(parents=True)
    Image.new("RGB", (8, 8), (200, 30, 30)).save(root / "a.jpg", quality=90)
    Image.new("RGB", (8, 8), (30, 30, 200)).save(root / "A.jpg", quality=70)
    blob = _png_bytes((10, 160, 10))
    (root / "tie1.png").write_bytes(blob)
    (root / "tie2.png").write_bytes(blob)
    Image.new("RGB", (8, 8), (30, 200, 30)).save(root / "sub" / "c.png")
    Image.new("RGB", (8, 8), (200, 200, 30)).save(root / "sub" / "deep" / "d.png")
    good = _png_bytes((5, 5, 5))
    (root / "broken.png").write_bytes(good[: len(good) // 2])

    # Distinct mtimes except for the tie pair, so mtime order differs from
    # name order and the tie pair is ordered by its id tie-breaker.
    for i, name in enumerate(["a.jpg", "A.jpg", "tie1.png", "tie2.png",
                              "sub/c.png", "sub/deep/d.png", "broken.png"]):
        t = 1_600_000_000 + 86_400 * i if name not in ("tie1.png", "tie2.png") \
            else 1_700_000_000
        os.utime(root / name, (t, t))
    return root


def test_rank_custom_tree_ties_and_filters(client, tmp_path):
    tree = _build_rank_tree(tmp_path / "tree")
    volume_id, root_id = register_and_scan(client, tree)
    # The scanner stores paths relative to the volume anchor (drive root), so
    # the real prefix of the "sub" folder is the registered root path + "/sub".
    rp = client.app.state.db.conn().execute(
        "SELECT relative_path FROM roots WHERE id=?", (root_id,)).fetchone()["relative_path"]
    base = rp + "/" if rp else ""
    sub_prefix = base + "sub"
    deep_prefix = sub_prefix + "/deep"

    # The tie pair must really tie on size and mtime; the case pair ties on
    # name. The Python mirror then pins the id tie-breaker order.
    items = full_items(client, volume_id=volume_id)
    by_name = {item["filename"]: item for item in items}
    assert by_name["tie1.png"]["file_size"] == by_name["tie2.png"]["file_size"]
    assert by_name["tie1.png"]["mtime_ns"] == by_name["tie2.png"]["mtime_ns"]

    for order in ORDERS:
        for direction in DIRECTIONS:
            ordered = assert_list_matches_mirror(client, volume_id, order, direction)
            assert_ranks_match(client, ordered, volume_id=volume_id,
                               order=order, direction=direction)

    # Filtered selections: the rank must describe the filtered list only.
    q_ids = full_ids(client, volume_id=volume_id, q="tie", order="size")
    assert sorted(q_ids) == sorted([by_name["tie1.png"]["id"], by_name["tie2.png"]["id"]])
    assert_ranks_match(client, q_ids, volume_id=volume_id, q="tie", order="size")

    corrupt_ids = full_ids(client, volume_id=volume_id, status="corrupt")
    assert corrupt_ids == [by_name["broken.png"]["id"]]
    assert rank_of(client, by_name["broken.png"]["id"],
                   volume_id=volume_id, status="corrupt") == 0
    assert rank_of(client, by_name["broken.png"]["id"],
                   volume_id=volume_id, status="ok") is None

    sub_ids = full_ids(client, volume_id=volume_id, prefix=sub_prefix,
                       order="mtime", direction="desc")
    assert sorted(sub_ids) == sorted([by_name["c.png"]["id"], by_name["d.png"]["id"]])
    assert_ranks_match(client, sub_ids, volume_id=volume_id, prefix=sub_prefix,
                       order="mtime", direction="desc")

    deep_ids = full_ids(client, volume_id=volume_id, prefix=deep_prefix)
    assert deep_ids == [by_name["d.png"]["id"]]
    assert rank_of(client, by_name["c.png"]["id"], volume_id=volume_id,
                   prefix=deep_prefix) is None

    # Combined filters keep working.
    combo = full_ids(client, volume_id=volume_id, prefix=sub_prefix, q="c")
    assert combo == [by_name["c.png"]["id"]]
    assert rank_of(client, by_name["c.png"]["id"], volume_id=volume_id,
                   prefix=sub_prefix, q="c") == 0


def test_rank_created_nulls_and_ties(client, sample):
    volume_id, _ = register_and_scan(client, sample)
    conn = client.app.state.db.conn()
    rows = conn.execute(
        "SELECT id, filename FROM images WHERE volume_id=? ORDER BY id LIMIT 4",
        (volume_id,)).fetchall()
    (id0, name0), (id1, name1), (id2, name2), (id3, name3) = rows
    conn.execute("UPDATE images SET created_at_fs=NULL WHERE volume_id=?", (volume_id,))
    for iid, value in [(id0, "2020-01-02T03:04:05+00:00"),
                       (id1, "2020-01-02T03:04:05+00:00"),  # exact tie
                       (id2, "2024-06-07T08:09:10+00:00"),
                       (id3, None)]:
        if value is not None:
            conn.execute("UPDATE images SET created_at_fs=? WHERE id=?", (value, iid))

    asc_ids = full_ids(client, volume_id=volume_id, order="created", direction="asc")
    desc_ids = full_ids(client, volume_id=volume_id, order="created", direction="desc")
    # Non-null dates first in both directions, NULLs pinned last; the tied
    # pair falls back to the id tie-breaker; the newer date leads ASC last.
    assert asc_ids[:2] == sorted([id0, id1])
    assert asc_ids[2] == id2
    assert asc_ids[3] == id3
    assert desc_ids[:3] == [id2] + sorted([id0, id1])
    assert desc_ids[3] == id3

    for direction, ordered in [("asc", asc_ids), ("desc", desc_ids)]:
        assert_ranks_match(client, ordered, volume_id=volume_id,
                           order="created", direction=direction)


def test_rank_null_for_missing_foreign_and_filtered_out(client, sample, tmp_path):
    volume_id, _ = register_and_scan(client, sample)
    ids = full_ids(client, volume_id=volume_id)

    assert rank_of(client, "no-such-image", volume_id=volume_id) is None

    # An image of another volume is outside this selection but not missing.
    other_tree = tmp_path / "other"
    other_tree.mkdir()
    Image.new("RGB", (4, 4), (1, 2, 3)).save(other_tree / "x.png")
    db = client.app.state.db
    with db.tx() as tx:
        vid2 = repo.insert_volume(tx, {"id": "rank-vol2"})
        repo.insert_root(tx, vid2, "other")
        img2 = repo.insert_image(tx, {
            "id": "rank-img2", "volume_id": vid2, "relative_path": "x.png",
            "filename": "x.png", "extension": ".png",
        })
    assert rank_of(client, img2, volume_id=volume_id) is None
    assert rank_of(client, img2) is not None  # visible without the volume filter
    global_ids = full_ids(client)
    assert global_ids[-1] == img2 or img2 in global_ids
    assert_ranks_match(client, global_ids)  # default selection across volumes

    # Filtered out means null, not a clamped position.
    target = find_first(client, volume_id, ids)
    assert rank_of(client, target, volume_id=volume_id, q="zzz-no-such-text") is None


def find_first(client, volume_id, ids):
    items = full_items(client, volume_id=volume_id)
    return items[len(items) // 2]["id"]


def test_rank_unknown_order_and_direction_mirror_list_images(client, sample):
    volume_id, _ = register_and_scan(client, sample)
    # list_images falls back to name for unknown orders and to ASC for
    # anything that is not exactly "desc"; the rank must do the same.
    name_asc = full_ids(client, volume_id=volume_id)
    assert_ranks_match(client, name_asc, volume_id=volume_id, order="bogus")
    assert_ranks_match(client, name_asc, volume_id=volume_id, direction="weird")

    r = client.get("/api/gallery/rank")
    assert r.status_code == 422, r.text