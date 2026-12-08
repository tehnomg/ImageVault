import io
from PIL import Image
from tests.util import register_and_scan, find_image

def test_thumbnail_ok(client, sample):
    register_and_scan(client, sample)
    img = find_image(client, "solid.png")
    r = client.get(f"/api/images/{img['id']}/thumbnail")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    im = Image.open(io.BytesIO(r.content))
    assert max(im.size) <= 320

def test_exif_orientation_applied(client, sample):
    register_and_scan(client, sample)
    img = find_image(client, "orient.jpg")
    assert img["orientation"] == 6 and img["width"] == 120 and img["height"] == 60
    im = Image.open(io.BytesIO(client.get(f"/api/images/{img['id']}/thumbnail").content))
    assert im.height > im.width

def test_animated_webp_first_frame(client, sample):
    register_and_scan(client, sample)
    img = find_image(client, "anim.webp")
    im = Image.open(io.BytesIO(client.get(f"/api/images/{img['id']}/thumbnail").content)).convert("RGB")
    r, g, b = im.getpixel((im.width // 2, im.height // 2))
    assert r > 150 and b < 100

def test_thumb_autoregenerate(client, sample):
    register_and_scan(client, sample)
    img = find_image(client, "solid.png")
    cfg = client.app.state.cfg
    (cfg.thumbs_dir / img["id"][:2] / (img["id"] + ".webp")).unlink()
    assert client.get(f"/api/images/{img['id']}/thumbnail").status_code == 200

def test_original_read_does_not_mark_disappeared_file_missing(client, sample):
    vid, _ = register_and_scan(client, sample)
    img = find_image(client, "solid.png")
    row = client.app.state.db.conn().execute(
        "SELECT v.anchor, i.relative_path FROM images i "
        "JOIN volumes v ON v.id=i.volume_id WHERE i.id=?",
        (img["id"],),
    ).fetchone()
    from pathlib import Path
    (Path(row["anchor"]) / row["relative_path"]).unlink()

    response = client.get(f"/api/images/{img['id']}/original")
    assert response.status_code == 404

    status = client.app.state.db.conn().execute(
        "SELECT scan_status FROM images WHERE id=?", (img["id"],)
    ).fetchone()["scan_status"]
    assert status == "ok"


def test_thumbnail_job_skips_offline_volume(client, sample):
    vid, _ = register_and_scan(client, sample)
    img = find_image(client, "solid.png")
    client.app.state.db.conn().execute(
        "UPDATE volumes SET status='offline' WHERE id=?", (vid,)
    )

    result = client.app.state.catalog.run_thumbnail({"image_id": img["id"]}, None)
    assert result == {"skipped": "offline"}
