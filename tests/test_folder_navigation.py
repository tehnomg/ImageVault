import shutil

from tests.util import register_and_scan


def test_folder_navigation_lists_indexed_child_folders_and_filters_images(client, sample):
    nested = sample / "Album" / "Trip"
    nested.mkdir(parents=True)
    shutil.copyfile(sample / "solid.png", nested / "reference.png")

    volume_id, _ = register_and_scan(client, sample)

    root_folders = client.get("/api/images/folders", params={"volume_id": volume_id})
    assert root_folders.status_code == 200, root_folders.text
    assert {"name": "Album", "path": "Album"} in root_folders.json()["items"]

    album_folders = client.get(
        "/api/images/folders",
        params={"volume_id": volume_id, "prefix": "Album"},
    )
    assert album_folders.status_code == 200, album_folders.text
    assert {"name": "Trip", "path": "Album/Trip"} in album_folders.json()["items"]

    images = client.get(
        "/api/images",
        params={"volume_id": volume_id, "prefix": "Album/Trip", "page_size": 200},
    )
    assert images.status_code == 200, images.text
    assert [item["filename"] for item in images.json()["items"]] == ["reference.png"]


def test_folder_navigation_requires_volume_id(client):
    response = client.get("/api/images/folders")
    assert response.status_code == 422
