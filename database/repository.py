from __future__ import annotations
import json, os, uuid
from .db import utcnow

def _row(r): return dict(r) if r is not None else None
def _rows(rs): return [dict(r) for r in rs]

NOCASE = " COLLATE NOCASE" if os.name == "nt" else ""

_IMAGE_COLS = {"file_size","mtime_ns","width","height","format","mode","exif_json",
               "orientation","created_at_fs","scanned_at","scan_status"}
_VIDEO_COLS = {"file_size","mtime_ns","duration_s","width","height","fps",
               "video_codec","audio_codec","bitrate","audio_streams_json",
               "created_at_fs","sha256","sidecar_relative_path",
               "index_status","ffprobe_status","poster_status","scanned_at"}
_VOL_COLS = {"marker_uuid","volume_guid","fs_serial","label","fs_type","media_type",
             "anchor","status","last_seen_at","last_scan_at","identity_warning"}

def _update(conn, table, pk, id_, fields, allowed):
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields: return
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE {table} SET {sets} WHERE {pk}=?", (*fields.values(), id_))

def insert_volume(conn, vol: dict) -> str:
    vid = vol.get("id") or uuid.uuid4().hex
    cols = ["id"] + [k for k in _VOL_COLS if k in vol]
    conn.execute(f"INSERT INTO volumes ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
                 [vid] + [vol[k] for k in cols[1:]])
    return vid

def update_volume(conn, vid, **f): _update(conn, "volumes", "id", vid, f, _VOL_COLS)
def get_volume(conn, vid): return _row(conn.execute("SELECT * FROM volumes WHERE id=?", (vid,)).fetchone())
def list_volumes(conn): return _rows(conn.execute("SELECT * FROM volumes ORDER BY label, anchor"))

def insert_root(conn, vid, rel) -> str:
    rid = uuid.uuid4().hex
    conn.execute("INSERT INTO roots (id, volume_id, relative_path) VALUES (?,?,?)", (rid, vid, rel))
    return rid

def get_root(conn, rid): return _row(conn.execute("SELECT * FROM roots WHERE id=?", (rid,)).fetchone())

def set_root_enabled(conn, rid, enabled):
    conn.execute("UPDATE roots SET enabled=? WHERE id=?", (int(bool(enabled)), rid))
def list_roots(conn, vid=None):
    if vid: return _rows(conn.execute("SELECT * FROM roots WHERE volume_id=?", (vid,)))
    return _rows(conn.execute("SELECT * FROM roots"))

def set_root_scanned(conn, rid):
    conn.execute("UPDATE roots SET last_scan_at=? WHERE id=?", (utcnow(), rid))

def insert_image(conn, row: dict) -> str:
    iid = row.get("id") or uuid.uuid4().hex
    cols = list(row.keys())
    if "id" not in cols: cols = ["id"] + cols
    vals = [iid] + [row[k] for k in cols if k != "id"]
    conn.execute(f"INSERT INTO images ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})", vals)
    return iid

def update_image(conn, iid, **f): _update(conn, "images", "id", iid, f, _IMAGE_COLS)

def get_image(conn, iid):
    return _row(conn.execute(
        "SELECT i.*, v.status AS volume_status, v.label AS volume_label, v.anchor AS volume_anchor "
        "FROM images i JOIN volumes v ON v.id=i.volume_id WHERE i.id=?", (iid,)).fetchone())

def get_image_by_path(conn, vid, rel):
    return _row(conn.execute(
        f"SELECT * FROM images WHERE volume_id=? AND relative_path=?{NOCASE}",
        (vid, rel)).fetchone())

def images_under_root(conn, vid):
    return _rows(conn.execute(
        "SELECT id, relative_path FROM images WHERE volume_id=? AND scan_status!='missing'", (vid,)))

def mark_images_missing(conn, image_ids) -> int:
    """Mark image rows missing in bounded SQL batches; caller owns the transaction."""
    ids = list(image_ids)
    updated = 0
    batch_size = 500  # Stay below SQLite's traditional 999 bind-variable limit.
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cur = conn.execute(
            f"UPDATE images SET scan_status='missing' "
            f"WHERE scan_status!='missing' AND id IN ({placeholders})",
            batch,
        )
        updated += cur.rowcount
    return updated

def insert_video(conn, row: dict) -> str:
    vid = row.get("id") or uuid.uuid4().hex
    # Explicit column order: correct for any key order of the input dict.
    cols = ["id"] + [k for k in row if k != "id"]
    vals = [vid] + [row[k] for k in cols if k != "id"]
    conn.execute(f"INSERT INTO videos ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})", vals)
    return vid

def update_video(conn, vid, **f): _update(conn, "videos", "id", vid, f, _VIDEO_COLS)

def get_video_by_path(conn, vid, rel):
    return _row(conn.execute(
        f"SELECT * FROM videos WHERE volume_id=? AND relative_path=?{NOCASE}",
        (vid, rel)).fetchone())

def videos_under_root(conn, vid):
    return _rows(conn.execute(
        "SELECT id, relative_path FROM videos WHERE volume_id=? AND index_status!='missing'", (vid,)))

def mark_videos_missing(conn, video_ids) -> int:
    """Mark video rows missing in bounded SQL batches; caller owns the transaction."""
    ids = list(video_ids)
    updated = 0
    batch_size = 500  # Stay below SQLite's traditional 999 bind-variable limit.
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cur = conn.execute(
            f"UPDATE videos SET index_status='missing' "
            f"WHERE index_status!='missing' AND id IN ({placeholders})",
            batch,
        )
        updated += cur.rowcount
    return updated

def videos_needing_probe(conn, vid, statuses):
    # index_status='missing' исключается непосредственно в SQL: C3a помечает
    # исчезнувшие файлы как missing, не трогая ffprobe_status, и такие
    # записи не должны попадать в FFprobe-выборку вообще.
    ph = ",".join("?" for _ in statuses)
    return _rows(conn.execute(
        "SELECT id, relative_path, filename, file_size, mtime_ns FROM videos "
        f"WHERE volume_id=? AND ffprobe_status IN ({ph}) "
        "AND index_status!='missing' ORDER BY relative_path",
        (vid, *statuses)))

def mark_videos_unavailable(conn, video_ids) -> int:
    """Park target rows as 'unavailable' when the FFmpeg runtime is down."""
    ids = list(video_ids)
    updated = 0
    batch_size = 500  # Stay below SQLite's traditional 999 bind-variable limit.
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cur = conn.execute(
            f"UPDATE videos SET ffprobe_status='unavailable' "
            f"WHERE id IN ({placeholders}) AND ffprobe_status!='ok' "
            # Список целей мог быть собран до того, как параллельный скан
            # пометил запись отсутствующей: missing-строки не трогаем.
            "AND index_status!='missing'",
            batch,
        )
        updated += cur.rowcount
    return updated

_PROBE_UPDATE_COLS = {"duration_s","width","height","fps","video_codec","audio_codec",
                      "bitrate","audio_streams_json","ffprobe_status"}

def update_video_probe_if_unchanged(conn, vid, expected_size, expected_mtime, **fields) -> bool:
    """Write probe results only while the row still describes the same bytes.

    Защита от гонки «устаревший результат FFprobe»: если параллельный скан
    уже обновил file_size/mtime_ns строки, запись отклоняется (False).
    Записи ``index_status='missing'`` также не трогаем: сканер мог пометить
    файл отсутствующим, не изменив размер/mtime (зеркало постер-хелпера).
    """
    updates = {k: v for k, v in fields.items() if k in _PROBE_UPDATE_COLS}
    if not updates:
        return False
    sets = ", ".join(f"{k}=?" for k in updates)
    cur = conn.execute(
        f"UPDATE videos SET {sets} WHERE id=? AND file_size IS ? AND mtime_ns IS ? "
        "AND index_status!='missing'",
        (*updates.values(), vid, expected_size, expected_mtime))
    return cur.rowcount > 0

def videos_needing_poster(conn, vid, statuses):
    # index_status='missing' исключается непосредственно в SQL (урок C3b):
    # исчезнувшие файлы не должны попадать в выборку генерации постеров.
    ph = ",".join("?" for _ in statuses)
    return _rows(conn.execute(
        "SELECT id, relative_path, filename, file_size, mtime_ns FROM videos "
        f"WHERE volume_id=? AND poster_status IN ({ph}) "
        "AND index_status!='missing' ORDER BY relative_path",
        (vid, *statuses)))

def mark_videos_poster_unavailable(conn, video_ids) -> int:
    """Park target rows as poster 'unavailable' when the runtime is down."""
    ids = list(video_ids)
    updated = 0
    batch_size = 500  # Stay below SQLite's traditional 999 bind-variable limit.
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cur = conn.execute(
            f"UPDATE videos SET poster_status='unavailable' "
            f"WHERE id IN ({placeholders}) AND poster_status!='ready' "
            # Список целей мог быть собран до того, как параллельный скан
            # пометил запись отсутствующей: missing-строки не трогаем.
            "AND index_status!='missing'",
            batch,
        )
        updated += cur.rowcount
    return updated

def update_video_poster_status_if_unchanged(conn, vid, expected_size, expected_mtime,
                                            poster_status) -> bool:
    """Set poster_status only while the row still describes the same bytes.

    Условная защита от устаревшего результата (урок C3b): если параллельный
    скан уже обновил file_size/mtime_ns строки, запись отклоняется (False).
    Записи ``index_status='missing'`` также не трогаем: сканер мог пометить
    файл отсутствующим, не изменив размер/mtime.
    """
    cur = conn.execute(
        "UPDATE videos SET poster_status=? "
        "WHERE id=? AND file_size IS ? AND mtime_ns IS ? "
        "AND index_status!='missing'",
        (poster_status, vid, expected_size, expected_mtime))
    return cur.rowcount > 0

def upsert_video_poster_frame(conn, video_id, relative_path) -> None:
    """One poster row per video (partial unique index ux_vf_poster).

    Повторная генерация обновляет строку, а не создаёт дубликат.
    """
    conn.execute(
        "INSERT INTO video_frames (id, video_id, ts_ms, relative_path, kind) "
        "VALUES (?,?,0,?,'poster') "
        "ON CONFLICT(video_id) WHERE kind='poster' DO UPDATE SET "
        "relative_path=excluded.relative_path, ts_ms=0",
        (uuid.uuid4().hex, video_id, relative_path))

def get_video(conn, vid):
    """C3d: карточка видео с полями тома (зеркало get_image)."""
    return _row(conn.execute(
        "SELECT v.*, vol.status AS volume_status, vol.label AS volume_label, "
        "vol.anchor AS volume_anchor FROM videos v "
        "JOIN volumes vol ON vol.id=v.volume_id WHERE v.id=?", (vid,)).fetchone())

def list_videos(conn, volume_id=None, prefix=None, page=1, page_size=60):
    """C3d: список видео для UI. Зеркало list_images, но без поиска и без
    фильтра состояния (решение C3d: папки и текст — вне объёма этапа)."""
    where, params = ["1=1"], []
    if volume_id: where.append("v.volume_id=?"); params.append(volume_id)
    if prefix:
        where.append("(v.relative_path=? OR v.relative_path LIKE ? ESCAPE '\\')")
        params += [prefix, prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"]
    w = " AND ".join(where)
    total = conn.execute(f"SELECT COUNT(*) n FROM videos v WHERE {w}", params).fetchone()["n"]
    page, page_size = max(1, page), min(200, max(1, page_size))
    rows = _rows(conn.execute(
        f"SELECT v.*, vol.status AS volume_status, vol.label AS volume_label, "
        f"vol.anchor AS volume_anchor FROM videos v "
        f"JOIN volumes vol ON vol.id=v.volume_id WHERE {w} "
        f"ORDER BY v.filename COLLATE NOCASE, v.id LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size)))
    return {"total": total, "page": page, "page_size": page_size, "items": rows}

_ORDERS = {"name": "filename COLLATE NOCASE", "mtime": "mtime_ns",
           "size": "file_size", "scanned": "scanned_at",
           "created": "i.created_at_fs"}

def _image_filters(volume_id=None, status=None, q=None, prefix=None):
    """Shared WHERE fragments; list_images and image_rank must describe one selection."""
    where, params = ["1=1"], []
    if volume_id: where.append("i.volume_id=?"); params.append(volume_id)
    if status: where.append("i.scan_status=?"); params.append(status)
    if q:
        where.append("i.filename LIKE ? ESCAPE '\\'")
        params.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if prefix:
        where.append("(i.relative_path=? OR i.relative_path LIKE ? ESCAPE '\\')")
        params += [prefix, prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"]
    return " AND ".join(where), params

def list_images(conn, volume_id=None, status=None, q=None, prefix=None,
                order="name", direction="asc", page=1, page_size=60):
    w, params = _image_filters(volume_id, status, q, prefix)
    total = conn.execute(f"SELECT COUNT(*) n FROM images i WHERE {w}", params).fetchone()["n"]
    col = _ORDERS.get(order, _ORDERS["name"])
    d = "DESC" if direction == "desc" else "ASC"
    page, page_size = max(1, page), min(200, max(1, page_size))
    order_clause = f"{col} {d}"
    if order == "created":
        # Keep rows without a usable EXIF/filesystem date at the end in both directions.
        order_clause = f"(i.created_at_fs IS NULL) ASC, i.created_at_fs {d}"
    rows = _rows(conn.execute(
        f"SELECT i.*, v.status AS volume_status, v.label AS volume_label FROM images i "
        f"JOIN volumes v ON v.id=i.volume_id WHERE {w} ORDER BY {order_clause}, i.id LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size)))
    return {"total": total, "page": page, "page_size": page_size, "items": rows}

def image_rank(conn, image_id, volume_id=None, status=None, q=None, prefix=None,
               order="name", direction="asc"):
    """0-based rank of image_id inside the list_images selection, or None.

    The rank is the number of selection rows that sort strictly before
    image_id. list_images ends with ORDER BY <key>, i.id, so its ordering is
    total and that count equals the image's index — no full scan or paging is
    needed. Every comparison mirrors list_images: the shared WHERE fragments,
    the _ORDERS expression with its collation, the sort direction, SQLite's
    NULL placement and the i.id tie-breaker.
    """
    w, params = _image_filters(volume_id, status, q, prefix)
    row = _row(conn.execute(
        "SELECT i.filename, i.mtime_ns, i.file_size, i.scanned_at, i.created_at_fs "
        "FROM images i JOIN volumes v ON v.id=i.volume_id "
        f"WHERE {w} AND i.id=?", (*params, image_id)).fetchone())
    if row is None:
        return None
    desc = direction == "desc"
    op = ">" if desc else "<"
    if order == "created":
        # list_images keeps the NULL group last via (created_at_fs IS NULL) ASC
        # in both directions; inside a group i.id breaks ties.
        kx = row["created_at_fs"]
        if kx is None:
            cond = "i.created_at_fs IS NOT NULL OR (i.created_at_fs IS NULL AND i.id < ?)"
            count_params = [image_id]
        else:
            cond = ("i.created_at_fs IS NOT NULL AND (i.created_at_fs " + op +
                    " ? OR (i.created_at_fs = ? AND i.id < ?))")
            count_params = [kx, kx, image_id]
    else:
        keys = {"name": row["filename"], "mtime": row["mtime_ns"],
                "size": row["file_size"], "scanned": row["scanned_at"]}
        key = order if order in keys else "name"
        col, kx = _ORDERS[key], keys[key]
        if kx is None:
            # SQLite sorts NULLs first on ASC and last on DESC; inside the
            # NULL group only the i.id tie-breaker remains.
            cond = (col + " IS NOT NULL OR (" + col + " IS NULL AND i.id < ?)") if desc \
                else (col + " IS NULL AND i.id < ?")
            count_params = [image_id]
        else:
            parts = [col + " " + op + " ?"]
            if not desc:
                parts.append(col + " IS NULL")  # NULLs sort first on ASC.
            parts.append(col + " = ? AND i.id < ?")
            cond = "(" + " OR ".join(parts) + ")"
            count_params = [kx, kx, image_id]
    n = conn.execute(
        "SELECT COUNT(*) n FROM images i JOIN volumes v ON v.id=i.volume_id "
        f"WHERE {w} AND ({cond})", (*params, *count_params)).fetchone()["n"]
    return n

def list_image_folders(conn, volume_id, prefix=None):
    """List indexed child folders, including paths whose originals are now missing."""
    prefix = (prefix or "").replace("\\", "/").strip("/")
    prefix_key = prefix.casefold() if os.name == "nt" else prefix
    folders = {}
    for row in conn.execute(
        "SELECT relative_path, scan_status FROM images WHERE volume_id=?", (volume_id,)
    ):
        rel = row["relative_path"].replace("\\", "/")
        rel_key = rel.casefold() if os.name == "nt" else rel
        if prefix:
            marker = prefix_key + "/"
            if not rel_key.startswith(marker):
                continue
            suffix = rel[len(prefix) + 1:]
        else:
            suffix = rel
        parts = suffix.split("/")
        if len(parts) < 2 or not parts[0]:
            continue
        name = parts[0]
        path = f"{prefix}/{name}" if prefix else name
        key = path.casefold() if os.name == "nt" else path
        item = folders.setdefault(key, {
            "name": name, "path": path, "indexed_count": 0, "present_count": 0,
        })
        item["indexed_count"] += 1
        if row["scan_status"] != "missing":
            item["present_count"] += 1
    return sorted(folders.values(), key=lambda item: (item["name"].casefold(), item["path"].casefold()))


def image_ids_under_path(conn, volume_id, relative_path: str) -> list[str]:
    """Return indexed image IDs at a path and below it; never touches source files."""
    rel = (relative_path or "").replace("\\", "/").strip("/")
    if not rel:
        rows = conn.execute("SELECT id FROM images WHERE volume_id=?", (volume_id,))
    else:
        escaped = rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = conn.execute(
            f"SELECT id FROM images WHERE volume_id=? AND "
            f"(relative_path{NOCASE}=? OR relative_path{NOCASE} LIKE ? ESCAPE '\\')",
            (volume_id, rel, escaped + "/%"),
        )
    return [row["id"] for row in rows]


def delete_images(conn, image_ids) -> int:
    """Delete catalog rows and dependent records in caller-owned transaction."""
    ids = list(image_ids)
    deleted = 0
    batch_size = 400
    now = utcnow()
    for offset in range(0, len(ids), batch_size):
        batch = ids[offset:offset + batch_size]
        marks = ",".join("?" for _ in batch)
        # metadata_fts rows for deleted images are removed by the
        # AFTER DELETE trigger on image_metadata (cascade from images).
        # Queued thumbnails must not run after catalog removal. A running worker
        # gets a cancellation request and performs a post-write existence check.
        conn.execute(
            f"UPDATE jobs SET status='cancelled', finished_at=?, heartbeat_at=? "
            f"WHERE kind='thumbnail' AND status='pending' "
            f"AND json_extract(payload_json,'$.image_id') IN ({marks})",
            (now, now, *batch),
        )
        conn.execute(
            f"UPDATE jobs SET cancel_requested=1 "
            f"WHERE kind='thumbnail' AND status='running' "
            f"AND json_extract(payload_json,'$.image_id') IN ({marks})",
            batch,
        )
        cur = conn.execute(f"DELETE FROM images WHERE id IN ({marks})", batch)
        deleted += cur.rowcount
    return deleted


def delete_fingerprints(conn, iid):
    conn.execute("DELETE FROM fingerprints WHERE image_id=?", (iid,))

def mark_analyses_stale(conn, iid):
    """Invalidate derived analysis data when the source image changes.

    User-authored classifications are retained; machine/import-derived results
    are marked stale and excluded from search until recomputed.
    """
    conn.execute("UPDATE analyses SET stale=1 WHERE image_id=?", (iid,))
    conn.execute(
        "UPDATE image_classifications SET stale=1 "
        "WHERE image_id=? AND source IN ('rule','ai','import')", (iid,))
    conn.execute("UPDATE image_ocr SET stale=1 WHERE image_id=?", (iid,))
    conn.execute("UPDATE image_embeddings SET stale=1 WHERE image_id=?", (iid,))
    conn.execute("UPDATE duplicate_confirmations SET stale=1 WHERE left_image_id=? OR right_image_id=?", (iid, iid))

def create_job(conn, kind, payload: dict, priority=0) -> str:
    jid = uuid.uuid4().hex
    conn.execute("INSERT INTO jobs (id, kind, payload_json, priority) VALUES (?,?,?,?)",
                 (jid, kind, json.dumps(payload), priority))
    return jid

def claim_job(conn, worker: str):
    now = utcnow()
    return _row(conn.execute(
        "UPDATE jobs SET status='running', claimed_by=?, started_at=?, heartbeat_at=? "
        "WHERE id=(SELECT id FROM jobs WHERE status='pending' AND pause_requested=0 "
        "          ORDER BY priority DESC, created_at ASC LIMIT 1) "
        "AND status='pending' RETURNING *", (worker, now, now)).fetchone())

def get_job(conn, jid): return _row(conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())

def list_jobs(conn, status=None, limit=100):
    if status:
        return _rows(conn.execute("SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?",
                                  (status, limit)))
    return _rows(conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)))

def job_progress(conn, jid, value, msg):
    conn.execute("UPDATE jobs SET progress=?, progress_msg=?, heartbeat_at=? WHERE id=?",
                 (value, msg, utcnow(), jid))

def job_heartbeat(conn, jid):
    conn.execute("UPDATE jobs SET heartbeat_at=? WHERE id=?", (utcnow(), jid))

def job_cancel_requested(conn, jid) -> bool:
    r = conn.execute("SELECT cancel_requested FROM jobs WHERE id=?", (jid,)).fetchone()
    return bool(r and r["cancel_requested"])

def finish_job(conn, jid, status, error=None, result=None):
    conn.execute("UPDATE jobs SET status=?, error=?, result_json=?, finished_at=?, heartbeat_at=? "
                 "WHERE id=?", (status, error, json.dumps(result) if result is not None else None,
                                utcnow(), utcnow(), jid))

def latest_scan_job(conn, root_id):
    return _row(conn.execute(
        "SELECT status, error, finished_at FROM jobs WHERE kind='scan_root' "
        "AND json_extract(payload_json,'$.root_id')=? ORDER BY created_at DESC LIMIT 1",
        (root_id,),
    ).fetchone())

def has_active_scan(conn, root_id) -> bool:
    r = conn.execute("SELECT 1 FROM jobs WHERE kind='scan_root' AND status IN ('pending','running') "
                     "AND json_extract(payload_json,'$.root_id')=? LIMIT 1", (root_id,)).fetchone()
    return r is not None

def get_setting(conn, key, default=None):
    r = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r["value_json"]) if r else default

def set_setting(conn, key, value):
    conn.execute("INSERT INTO settings (key, value_json, updated_at) VALUES (?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                 "updated_at=excluded.updated_at", (key, json.dumps(value), utcnow()))

GALLERY_STATE_KEY = "gallery_state_v1"

def get_gallery_state(conn):
    """Gallery state saved for this library, or None when never saved."""
    return get_setting(conn, GALLERY_STATE_KEY)

def set_gallery_state(conn, state):
    set_setting(conn, GALLERY_STATE_KEY, state)

def create_session(conn, sid, expires_at, user_agent):
    conn.execute("INSERT INTO auth_sessions (id, expires_at, user_agent) VALUES (?,?,?)",
                 (sid, expires_at, (user_agent or "")[:300]))

def get_session(conn, sid):
    return _row(conn.execute("SELECT * FROM auth_sessions WHERE id=?", (sid,)).fetchone())

def delete_session(conn, sid):
    conn.execute("DELETE FROM auth_sessions WHERE id=?", (sid,))

def touch_session(conn, sid):
    conn.execute("UPDATE auth_sessions SET last_seen_at=? WHERE id=?", (utcnow(), sid))

def purge_expired_sessions(conn):
    conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (utcnow(),))

# ---------------------------------------------------------------------------
# Metadata infrastructure (stage A1): sources, projections, conflicts.
# Raw-bytes storage itself lives in core/metadata/store.py.
# ---------------------------------------------------------------------------

_METADATA_SOURCE_TABLE = {
    "image": "image_metadata_sources",
    "video": "video_metadata_sources",
}

_PROJECTION_TABLE = {"image": "image_metadata", "video": "video_metadata"}
_CONFLICT_TABLE = {"image": "image_metadata_conflicts", "video": "video_metadata_conflicts"}
_PROJECTION_MEDIA_COL = {"image": "image_id", "video": "video_id"}

_PROJECTION_COLS = [
    "prompt", "negative_prompt", "seed_text", "seed_int", "steps", "cfg_scale",
    "resolution_width", "resolution_height", "model", "model_provider",
    "generator_application", "exif_software", "origin_marker", "settings_version",
    "generated_at", "captured_at", "modified_at", "container_created_at",
    "filesystem_created_at", "filesystem_time_kind", "sort_date", "sort_date_source",
    "batch_size", "loras_json", "extra_json", "field_sources_json",
    "parser_name", "parser_version",
]


def insert_metadata_source(conn, media, row: dict) -> str:
    row = dict(row)
    row.setdefault("id", uuid.uuid4().hex)
    table = _METADATA_SOURCE_TABLE[media]
    cols = list(row.keys())
    conn.execute(
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
        [row[k] for k in cols])
    return row["id"]


def list_metadata_sources(conn, media, media_id):
    table = _METADATA_SOURCE_TABLE[media]
    col = _PROJECTION_MEDIA_COL[media]
    return _rows(conn.execute(
        f"SELECT * FROM {table} WHERE {col}=? ORDER BY source_type, locator, occurrence",
        (media_id,)))


def get_metadata_source(conn, media, sid):
    table = _METADATA_SOURCE_TABLE[media]
    return _row(conn.execute(f"SELECT * FROM {table} WHERE id=?", (sid,)).fetchone())


def set_metadata_source_status(conn, media, sid, source_status, checked_at=None):
    table = _METADATA_SOURCE_TABLE[media]
    conn.execute(f"UPDATE {table} SET source_status=?, checked_at=? WHERE id=?",
                 (source_status, checked_at or utcnow(), sid))


def set_metadata_source_parse(conn, media, sid, parse_status,
                              parser_name=None, parser_version=None):
    table = _METADATA_SOURCE_TABLE[media]
    conn.execute(
        f"UPDATE {table} SET parse_status=?, parser_name=?, parser_version=? WHERE id=?",
        (parse_status, parser_name, parser_version, sid))


def upsert_image_metadata(conn, row: dict):
    _upsert_projection(conn, "image", row)


def upsert_video_metadata(conn, row: dict):
    _upsert_projection(conn, "video", row)


def _upsert_projection(conn, media, row: dict):
    table = _PROJECTION_TABLE[media]
    mcol = _PROJECTION_MEDIA_COL[media]
    media_id = row[mcol]
    sets = ", ".join(f"{c}=excluded.{c}" for c in _PROJECTION_COLS)
    conn.execute(
        f"INSERT INTO {table} ({mcol}, {', '.join(_PROJECTION_COLS)}, updated_at) "
        f"VALUES (?, {', '.join('?'*len(_PROJECTION_COLS))}, ?) "
        f"ON CONFLICT({mcol}) DO UPDATE SET {sets}, updated_at=excluded.updated_at",
        [media_id] + [row.get(c) for c in _PROJECTION_COLS] + [utcnow()])


def get_image_metadata(conn, iid):
    return _row(conn.execute(
        "SELECT * FROM image_metadata WHERE image_id=?", (iid,)).fetchone())


def get_video_metadata(conn, vid):
    return _row(conn.execute(
        "SELECT * FROM video_metadata WHERE video_id=?", (vid,)).fetchone())


def insert_metadata_conflict(conn, media, row: dict) -> str:
    row = dict(row)
    row.setdefault("id", uuid.uuid4().hex)
    table = _CONFLICT_TABLE[media]
    cols = list(row.keys())
    conn.execute(
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
        [row[k] for k in cols])
    return row["id"]


def list_metadata_conflicts(conn, media, media_id):
    table = _CONFLICT_TABLE[media]
    mcol = _PROJECTION_MEDIA_COL[media]
    return _rows(conn.execute(
        f"SELECT * FROM {table} WHERE {mcol}=? ORDER BY detected_at, field_name",
        (media_id,)))


def delete_metadata_for(conn, media, media_id):
    """Remove sources, conflicts and projection for one media item.

    Conflicts cascade with their sources; the projection row is removed
    explicitly. Used when an image's metadata is discarded entirely; the
    stage-B extractor's re-runs use the update model instead (rows are
    replaced in place or marked missing/stale, never bulk-deleted).
    """
    mcol = _PROJECTION_MEDIA_COL[media]
    conn.execute(f"DELETE FROM {_METADATA_SOURCE_TABLE[media]} WHERE {mcol}=?",
                 (media_id,))
    conn.execute(f"DELETE FROM {_CONFLICT_TABLE[media]} WHERE {mcol}=?",
                 (media_id,))
    conn.execute(f"DELETE FROM {_PROJECTION_TABLE[media]} WHERE {mcol}=?",
                 (media_id,))


def update_metadata_source_content(conn, media, sid, raw_size, raw_sha256,
                                   raw_inline, blob_sha256, parse_status,
                                   parser_name, parser_version,
                                   source_status="ok"):
    """Replace the stored content of one source row in place.

    Keeps the row id (and therefore conflict/projection references) stable
    while the raw bytes, their hash and the parse outcome change. Used by
    the stage-B extractor when a source's content changed and the new
    parse succeeded.
    """
    table = _METADATA_SOURCE_TABLE[media]
    conn.execute(
        f"UPDATE {table} SET raw_size=?, raw_sha256=?, raw_inline=?, "
        f"blob_sha256=?, parse_status=?, parser_name=?, parser_version=?, "
        f"source_status=?, checked_at=? WHERE id=?",
        (raw_size, raw_sha256, raw_inline, blob_sha256, parse_status,
         parser_name, parser_version, source_status, utcnow(), sid))


def delete_metadata_conflicts(conn, media, media_id):
    """Remove derived conflict rows for one media item.

    Conflicts are recomputed from the current source set on every
    extraction; source rows (the history) are not touched.
    """
    mcol = _PROJECTION_MEDIA_COL[media]
    conn.execute(f"DELETE FROM {_CONFLICT_TABLE[media]} WHERE {mcol}=?",
                 (media_id,))


def set_metadata_conflict_status(conn, media, cid, status):
    table = _CONFLICT_TABLE[media]
    conn.execute(f"UPDATE {table} SET status=? WHERE id=?", (status, cid))