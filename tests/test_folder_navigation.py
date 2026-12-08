import os
import shutil

from tests.util import register_and_scan


def test_folder_navigation_lists_indexed_child_folders_and_filters_images(client, sample):
    nested = sample / "Album" / "Trip"
    nested.mkdir(parents=True)
    shutil.copyfile(sample / "solid.png", nested / "reference.png")

    volume_id, _ = register_and_scan(client, sample)
    volume = next(v for v in client.get("/api/volumes").json()["items"] if v["id"] == volume_id)
    root_prefix = os.path.relpath(sample, volume["anchor"]).replace("\\\\", "/")
    if root_prefix == ".":
        root_prefix = ""

    root_folders = client.get(
        "/api/images/folders",
        params={"volume_id": volume_id, "prefix": root_prefix},
    )
    assert root_folders.status_code == 200, root_folders.text
    album = next(folder for folder in root_folders.json()["items"]
                 if folder["name"].casefold() == "album")
    album_prefix = album["path"]

    album_folders = client.get(
        "/api/images/folders",
        params={"volume_id": volume_id, "prefix": album_prefix},
    )
    assert album_folders.status_code == 200, album_folders.text
    trip = next(folder for folder in album_folders.json()["items"]
                if folder["name"].casefold() == "trip")

    images = client.get(
        "/api/images",
        params={"volume_id": volume_id, "prefix": trip["path"], "page_size": 200},
    )
    assert images.status_code == 200, images.text
    assert [item["filename"] for item in images.json()["items"]] == ["reference.png"]


def test_folder_navigation_requires_volume_id(client):
    response = client.get("/api/images/folders")
    assert response.status_code == 422
