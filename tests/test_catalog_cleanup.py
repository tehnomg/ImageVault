import shutil

from database import repository as repo
from tests.util import find_image, register_and_scan, rescan


def test_remove_root_cleans_catalog_and_thumbnails_but_keeps_originals(client, sample):
    volume_id, root_id = register_and_scan(client, sample)
    image = find_image(client, "solid.png")
    cfg = client.app.state.cfg
    thumb = cfg.thumbs_dir / image["id"][:2] / (image["id"] + ".webp")
    assert client.get(f"/api/images/{image['id']}/thumbnail").status_code == 200
    assert thumb.is_file()

    # A queued thumbnail must be cancelled by catalog cleanup.
    repo.set_setting(client.app.state.db.conn(), "queue_paused", True)
    queued_id = repo.create_job(
        client.app.state.db.conn(), "thumbnail", {"image_id": image["id"]}
    )

    preview = client.get(f"/api/volumes/roots/{root_id}/cleanup-preview")
    assert preview.status_code == 200
    assert preview.json()["image_count"] > 0
    assert preview.json()["originals_untouched"] is True

    removed = client.delete(f"/api/volumes/roots/{root_id}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["deleted_images"] == preview.json()["image_count"]
    assert sample.joinpath("solid.png").is_file()
    assert not thumb.exists()
    assert client.get("/api/images", params={"volume_id": volume_id}).json()["total"] == 0
    assert client.get(f"/api/volumes/{volume_id}/roots").json()["items"] == []
    assert repo.get_job(client.app.state.db.conn(), queued_id)["status"] == "cancelled"


def test_missing_folder_remains_browsable_in_catalog(client, sample):
    album = sample / "Album"
    album.mkdir()
    shutil.copyfile(sample / "solid.png", album / "nested.png")
    volume_id, root_id = register_and_scan(client, sample)
    old_image = find_image(client, "nested.png")
    assert client.get(f"/api/images/{old_image['id']}/thumbnail").status_code == 200

    shutil.rmtree(album)
    rescan(client, volume_id)
    # The catalog retains its cached preview until the user explicitly cleans it up.
    assert client.get(f"/api/images/{old_image['id']}/thumbnail").status_code == 200

    folders = client.get(
        "/api/images/folders",
        params={"volume_id": volume_id, "root_id": root_id,
                "prefix": client.app.state.catalog.list_roots(volume_id)[0]["relative_path"]},
    )
    assert folders.status_code == 200, folders.text
    album_row = next(item for item in folders.json()["items"] if item["name"] == "Album")
    assert album_row["availability"] == "missing"
    assert album_row["indexed_count"] == 1
    assert client.get("/api/images", params={"volume_id": volume_id,
                    "q": "nested.png"}).json()["total"] == 1


def test_offline_volume_keeps_roots_and_folder_state_unknown(client, sample):
    nested = sample / "Nested"
    nested.mkdir()
    shutil.copyfile(sample / "solid.png", nested / "nested.png")
    volume_id, root_id = register_and_scan(client, sample)
    db = client.app.state.db
    db.conn().execute("UPDATE volumes SET status='offline' WHERE id=?", (volume_id,))

    roots = client.get(f"/api/volumes/{volume_id}/roots").json()["items"]
    assert roots[0]["availability"] == "offline"
    root_path = roots[0]["relative_path"]
    folders = client.get(
        "/api/images/folders",
        params={"volume_id": volume_id, "root_id": root_id, "prefix": root_path},
    ).json()["items"]
    assert folders
    assert all(item["availability"] == "offline" for item in folders)
    assert client.get("/api/images", params={"volume_id": volume_id}).json()["total"] > 0

def test_root_cleanup_is_blocked_while_scan_is_queued(client, sample):
    volume_id, root_id = register_and_scan(client, sample)
    db = client.app.state.db
    repo.set_setting(db.conn(), "queue_paused", True)
    repo.create_job(db.conn(), "scan_root", {"root_id": root_id})

    removed = client.delete(f"/api/volumes/roots/{root_id}")
    assert removed.status_code == 409
    assert client.get(f"/api/volumes/{volume_id}/roots").json()["items"]
    assert client.get("/api/images", params={"volume_id": volume_id}).json()["total"] > 0
