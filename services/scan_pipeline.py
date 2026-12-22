from __future__ import annotations

import json
import logging

from core import embeddings
from core.paths import path_key
from database import repository as repo

log = logging.getLogger("imagevault.scan_pipeline")
EMBEDDING_BATCH_SIZE = 500


def run_scan_with_auto_embeddings(catalog, payload, ctx):
    """Run a normal scan, then queue only images without a current embedding.

    Embedding failures are deliberately isolated in their own jobs: they must
    never turn a successful filesystem scan into a failed scan job.
    """
    stats = catalog.run_scan(payload, ctx)
    conn = catalog.db.conn()
    root = repo.get_root(conn, payload["root_id"])
    if not root:
        log.warning("cannot queue automatic embeddings: root disappeared")
        return stats

    # C3b/C3c: FFprobe-индексация и генерация постеров новых или изменённых
    # видео. Неизменённый повторный скан задачу не создаёт; дубль активной
    # задачи исключён.
    needs_video_work = (stats.get("videos_new", 0)
                        + stats.get("videos_changed", 0)) > 0
    if not needs_video_work:
        # Автоматическое восстановление: записи, брошенные в 'unavailable'
        # после недоступного runtime, повторяются на следующем сканировании
        # даже без изменений файлов. 'failed' сюда не входит — только
        # ручной повтор (решение C).
        rec_prefix = path_key((root["relative_path"] or "").strip("/"))
        rec_rows = conn.execute(
            "SELECT relative_path FROM videos "
            "WHERE volume_id=? AND index_status!='missing' "
            "AND (ffprobe_status='unavailable' OR poster_status='unavailable')",
            (root["volume_id"],)).fetchall()
        needs_video_work = any(
            not rec_prefix
            or path_key(r["relative_path"]) == rec_prefix
            or path_key(r["relative_path"]).startswith(rec_prefix + "/")
            for r in rec_rows)
    if needs_video_work:
        active_probe = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='video_probe_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1",
            (root["id"],),
        ).fetchone()
        if active_probe:
            stats["video_probe_queued"] = 0
        else:
            try:
                repo.create_job(conn, "video_probe_root",
                                {"root_id": root["id"], "retry_failed": False},
                                priority=4)
                stats["video_probe_queued"] = 1
            except Exception:
                log.exception("automatic video probe enqueue failed for root %s",
                              root["id"])
                stats["video_probe_queued"] = 0

        # C3c: генерация постеров ставится параллельно с FFprobe (решение E):
        # задачи независимы и пишут в разные колонки/файлы. Триггер тот же.
        active_poster = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='video_poster_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1",
            (root["id"],),
        ).fetchone()
        if active_poster:
            stats["video_poster_queued"] = 0
        else:
            try:
                repo.create_job(conn, "video_poster_root",
                                {"root_id": root["id"], "retry_failed": False},
                                priority=4)
                stats["video_poster_queued"] = 1
            except Exception:
                log.exception("automatic video poster enqueue failed for root %s",
                              root["id"])
                stats["video_poster_queued"] = 0

    prefix = path_key((root["relative_path"] or "").strip("/"))
    rows = conn.execute(
        "SELECT i.id, i.relative_path FROM images i "
        "WHERE i.volume_id=? AND i.scan_status='ok' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM image_embeddings e WHERE e.image_id=i.id "
        "  AND e.model_id=? AND e.model_revision=? AND e.vector_dim=? "
        "  AND e.preprocess_version=? AND e.prompt_version=? AND e.stale=0"
        ") ORDER BY i.relative_path",
        (
            root["volume_id"],
            catalog.cfg.embedding_model_id,
            catalog.cfg.embedding_model_revision,
            int(catalog.cfg.embedding_dimension),
            embeddings.IMAGE_PREPROCESS_VERSION,
            embeddings.IMAGE_PROMPT_VERSION,
        ),
    ).fetchall()

    image_ids = [
        row["id"] for row in rows
        if not prefix or path_key(row["relative_path"]) == prefix
        or path_key(row["relative_path"]).startswith(prefix + "/")
    ]

    # Avoid scheduling the same image twice when a previous automatic or
    # manual selection job is still pending/running.
    active_rows = conn.execute(
        "SELECT payload_json FROM jobs WHERE kind='embedding_images' "
        "AND status IN ('pending','running')"
    ).fetchall()
    active_ids = set()
    for active in active_rows:
        try:
            active_ids.update(json.loads(active["payload_json"]).get("image_ids") or [])
        except (TypeError, ValueError, AttributeError):
            log.warning("ignoring malformed active embedding job payload")
    image_ids = [iid for iid in image_ids if iid not in active_ids]

    if not image_ids:
        stats["embedding_queued"] = 0
        stats["embedding_jobs"] = 0
        return stats

    try:
        job_ids = []
        with catalog.db.tx() as tx:
            for start in range(0, len(image_ids), EMBEDDING_BATCH_SIZE):
                batch = image_ids[start:start + EMBEDDING_BATCH_SIZE]
                job_ids.append(repo.create_job(
                    tx, "embedding_images", {"image_ids": batch}, priority=5
                ))
        stats["embedding_queued"] = len(image_ids)
        stats["embedding_jobs"] = len(job_ids)
    except Exception:
        log.exception("automatic embedding enqueue failed for root %s", root["id"])
        stats["embedding_queued"] = 0
        stats["embedding_jobs"] = 0
        stats["embedding_enqueue_error"] = "see ImageVault log"

    return stats
