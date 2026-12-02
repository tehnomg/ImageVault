from __future__ import annotations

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
        # The scan already completed; preserve its result if the root was
        # concurrently removed or otherwise became unavailable.
        log.warning("cannot queue automatic embeddings: root disappeared")
        return stats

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
    if not image_ids:
        stats["embedding_queued"] = 0
        stats["embedding_jobs"] = 0
        return stats

    try:
        # Keep individual payloads bounded just like the public selection API.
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
        # A queue/database problem must not retroactively fail the scan.
        log.exception("automatic embedding enqueue failed for root %s", root["id"])
        stats["embedding_queued"] = 0
        stats["embedding_jobs"] = 0
        stats["embedding_enqueue_error"] = "see ImageVault log"

    return stats
