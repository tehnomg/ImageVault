from tests.util import register_and_scan


def test_created_date_sort_orders_values_and_keeps_nulls_last(client, sample):
    volume_id, _ = register_and_scan(client, sample)
    conn = client.app.state.db.conn()
    rows = conn.execute(
        "SELECT id FROM images WHERE volume_id=? ORDER BY id LIMIT 2", (volume_id,)
    ).fetchall()
    older_id, newer_id = rows[0]["id"], rows[1]["id"]
    conn.execute("UPDATE images SET created_at_fs=NULL WHERE volume_id=?", (volume_id,))
    conn.execute(
        "UPDATE images SET created_at_fs=? WHERE id=?",
        ("2020-01-02T03:04:05+00:00", older_id),
    )
    conn.execute(
        "UPDATE images SET created_at_fs=? WHERE id=?",
        ("2024-06-07T08:09:10+00:00", newer_id),
    )

    ascending = client.get(
        "/api/images",
        params={"volume_id": volume_id, "order": "created", "direction": "asc", "page_size": 200},
    )
    descending = client.get(
        "/api/images",
        params={"volume_id": volume_id, "order": "created", "direction": "desc", "page_size": 200},
    )
    assert ascending.status_code == descending.status_code == 200
    asc_ids = [item["id"] for item in ascending.json()["items"]]
    desc_ids = [item["id"] for item in descending.json()["items"]]
    assert asc_ids[:2] == [older_id, newer_id]
    assert desc_ids[:2] == [newer_id, older_id]
    assert all(item["created_at_fs"] is None for item in ascending.json()["items"][2:])
    assert all(item["created_at_fs"] is None for item in descending.json()["items"][2:])
