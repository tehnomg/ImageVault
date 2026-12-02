from __future__ import annotations
import logging
from pathlib import Path
from core import image_loader, scanner, volume_manager as vm, fingerprints, duplicate_finder
from core.errors import ServiceError
from core.paths import safe_join, path_key
from database import repository as repo
from database.db import utcnow

log = logging.getLogger("imagevault.catalog")


def _root_paths_overlap(a: str, b: str) -> bool:
    """True when either registered root is equal to or inside the other."""
    a, b = path_key(a), path_key(b)

    def contains(parent: str, child: str) -> bool:
        return not parent or child == parent or child.startswith(parent + "/")

    return contains(a, b) or contains(b, a)


class CatalogService:
    """Единый сервисный слой: Web UI, REST и (позже) MCP вызывают только его."""
    def __init__(self, db, cfg):
        self.db, self.cfg = db, cfg

    def volumes(self, refresh=True):
        return vm.refresh_volumes(self.db) if refresh else repo.list_volumes(self.db.conn())

    def register_volume(self, path, create_marker=False, allow_system_marker=False):
        return vm.register_volume(self.db, path, create_marker, allow_system_marker)

    def rebind_volume(self, vid, path, force=False):
        return vm.rebind_volume(self.db, vid, path, force)

    def add_root(self, vid, relative_path: str):
        conn = self.db.conn()
        v = repo.get_volume(conn, vid)
        if not v:
            raise ServiceError("not_found", "volume not found")
        raw = (relative_path or "").replace("\\", "/")
        if raw:
            p = safe_join(Path(v["anchor"]), raw)
            if not p.is_dir():
                raise ServiceError("bad_request", f"not a directory: {relative_path}")
            rel = "/".join(part for part in raw.split("/") if part not in ("", "."))
        else:
            rel = ""

        roots = repo.list_roots(conn, vid)
        for r in roots:
            existing = r["relative_path"]
            if path_key(existing) == path_key(rel):
                return r
            if _root_paths_overlap(existing, rel):
                raise ServiceError(
                    "conflict",
                    f"root overlaps an existing registered root: {existing or '.'}",
                )

        rid = repo.insert_root(conn, vid, rel)
        return repo.get_root(conn, rid)

    def list_roots(self, vid): return repo.list_roots(self.db.conn(), vid)

    def request_scan(self, root_id) -> str:
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        v = repo.get_volume(conn, root["volume_id"])
        if not v or v["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        if repo.has_active_scan(conn, root_id):
            raise ServiceError("conflict", "scan already queued or running for this root")
        return repo.create_job(conn, "scan_root", {"root_id": root_id}, priority=10)

    def run_scan(self, payload, ctx):
        conn = self.db.conn()
        root = repo.get_root(conn, payload["root_id"])
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume went offline")
        stats = scanner.scan_root(self.db, self.cfg, volume, root, ctx)
        repo.set_root_scanned(conn, root["id"])
        repo.update_volume(conn, volume["id"], last_scan_at=utcnow())
        return stats

    def run_thumbnail(self, payload, ctx):
        iid = payload["image_id"]
        row = repo.get_image(self.db.conn(), iid)
        if not row or row["scan_status"] == "missing":
            return {"skipped": "missing"}
        src = self.image_file(iid)
        dst = image_loader.thumb_path(self.cfg, iid)
        try:
            image_loader.make_thumbnail(src, dst, self.cfg.thumb_size)
        except Exception as e:
            repo.update_image(self.db.conn(), iid, scan_status="corrupt")
            log.warning("thumbnail failed for %s: %s", iid, e)
            return {"skipped": "corrupt"}
        return {"thumbnail": str(dst)}


    def request_fingerprint_root(self, root_id) -> str:
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='fingerprint_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1",
            (root_id,),
        ).fetchone()
        if active:
            raise ServiceError("conflict", "fingerprinting already queued or running")
        return repo.create_job(
            conn, "fingerprint_root", {"root_id": root_id}, priority=5
        )

    def run_fingerprint_root(self, payload, ctx):
        conn = self.db.conn()
        root = repo.get_root(conn, payload["root_id"])
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume went offline")

        prefix = path_key(root["relative_path"].strip("/"))
        rows = conn.execute(
            "SELECT id, relative_path FROM images "
            "WHERE volume_id=? AND scan_status='ok' ORDER BY relative_path",
            (volume["id"],),
        ).fetchall()
        targets = [
            row for row in rows
            if not prefix or path_key(row["relative_path"]) == prefix
            or path_key(row["relative_path"]).startswith(prefix + "/")
        ]
        stats = {"total": len(targets), "computed": 0, "unchanged": 0, "failed": 0}
        for index, row in enumerate(targets, 1):
            ctx.checkpoint()
            iid = row["id"]
            try:
                source = self.image_file(iid)
                current_sha = fingerprints.sha256_file(source)
                cached = conn.execute(
                    "SELECT sha256, algo_version FROM fingerprints WHERE image_id=?", (iid,)
                ).fetchone()
                if (
                    cached
                    and cached["sha256"] == current_sha
                    and cached["algo_version"] == fingerprints.ALGORITHM_VERSION
                ):
                    stats["unchanged"] += 1
                else:
                    result = fingerprints.compute_fingerprint(source)
                    if not fingerprints.verify_source_hash(source, result.sha256):
                        raise fingerprints.SourceChangedError(
                            f"source changed before fingerprint commit: {source}"
                        )
                    with self.db.tx() as tx:
                        if cached and cached["sha256"] != result.sha256:
                            repo.mark_analyses_stale(tx, iid)
                            tx.execute(
                                "DELETE FROM duplicate_members WHERE image_id=?", (iid,)
                            )
                            tx.execute(
                                "DELETE FROM duplicate_groups WHERE id NOT IN "
                                "(SELECT DISTINCT group_id FROM duplicate_members)"
                            )
                        fingerprints.store_fingerprint(tx, iid, result)
                    stats["computed"] += 1
            except Exception as exc:
                stats["failed"] += 1
                log.warning("fingerprint failed for image %s: %s", iid, exc)
            ctx.progress(
                index / max(1, len(targets)),
                f"Отпечатки: {index}/{len(targets)}; "
                f"новых/обновлённых {stats['computed']}; ошибок {stats['failed']}",
            )
        return stats

    def duplicate_candidates(
        self, phash_threshold=8, dhash_threshold=12, max_aspect_ratio_delta=0.03
    ):
        rows = self.db.conn().execute(
            "SELECT f.image_id, f.sha256, f.pixel_hash, f.pixel_width, "
            "f.pixel_height, f.pixel_mode, f.phash, f.dhash, f.algo_version "
            "FROM fingerprints f JOIN images i ON i.id=f.image_id "
            "JOIN volumes v ON v.id=i.volume_id "
            "WHERE i.scan_status='ok' AND v.status='online' "
            "ORDER BY f.image_id"
        ).fetchall()
        records = [dict(row) for row in rows]
        exact = duplicate_finder.exact_duplicate_pairs(records, max_pairs=2001)
        exact_truncated = len(exact) > 2000
        visual = duplicate_finder.visual_candidate_pairs(
            records,
            phash_threshold=phash_threshold,
            dhash_threshold=dhash_threshold,
            max_aspect_ratio_delta=max_aspect_ratio_delta,
            max_pairs=2001,
        )
        visual_truncated = len(visual) > 2000

        # A cached fingerprint is not evidence that the file is still unchanged.
        # Re-hash every image participating in a candidate before returning a hit.
        by_id = {row["image_id"]: row for row in records}
        freshness = {}
        stale_ids = set()
        for pair in [*exact, *visual]:
            for iid in (pair.left_id, pair.right_id):
                if iid in freshness:
                    continue
                try:
                    source = self.image_file(iid)
                    fresh = fingerprints.verify_source_hash(
                        source, by_id[iid]["sha256"] or ""
                    )
                except (OSError, ServiceError):
                    fresh = False
                freshness[iid] = fresh
                if not fresh:
                    stale_ids.add(iid)

        if stale_ids:
            with self.db.tx() as tx:
                for iid in sorted(stale_ids):
                    repo.mark_analyses_stale(tx, iid)
                    repo.delete_fingerprints(tx, iid)
                    tx.execute(
                        "DELETE FROM duplicate_members WHERE image_id=?", (iid,)
                    )
                tx.execute(
                    "DELETE FROM duplicate_groups WHERE id NOT IN "
                    "(SELECT DISTINCT group_id FROM duplicate_members)"
                )

        exact = [
            pair for pair in exact
            if freshness.get(pair.left_id, False)
            and freshness.get(pair.right_id, False)
        ]
        visual = [
            pair for pair in visual
            if freshness.get(pair.left_id, False)
            and freshness.get(pair.right_id, False)
        ]
        return {
            "indexed_images": len(records) - len(stale_ids),
            "stale_images": sorted(stale_ids),
            "exact_pairs": [
                {"left_id": p.left_id, "right_id": p.right_id, "kind": p.kind}
                for p in exact[:2000]
            ],
            "visual_candidates": [
                {
                    "left_id": p.left_id, "right_id": p.right_id,
                    "phash_distance": p.phash_distance,
                    "dhash_distance": p.dhash_distance,
                    "aspect_ratio_delta": p.aspect_ratio_delta,
                    "confirmed": False,
                }
                for p in visual[:2000]
            ],
            "exact_truncated": exact_truncated,
            "visual_truncated": visual_truncated,
        }
    def list_images(self, **kw): return repo.list_images(self.db.conn(), **kw)

    def get_image(self, iid):
        row = repo.get_image(self.db.conn(), iid)
        if not row:
            raise ServiceError("not_found", "image not found")
        return row

    def image_file(self, iid) -> Path:
        row = self.get_image(iid)
        if row["volume_status"] != "online":
            raise ServiceError("offline", "volume is offline; file is indexed but not accessible")
        if row["scan_status"] == "missing":
            raise ServiceError("not_found", "file is missing on disk")
        p = safe_join(Path(row["volume_anchor"]), row["relative_path"])
        if not p.is_file():
            repo.update_image(self.db.conn(), iid, scan_status="missing")
            raise ServiceError("not_found", "file disappeared; marked missing")
        return p

    def thumb_file(self, iid) -> Path:
        row = self.get_image(iid)
        dst = image_loader.thumb_path(self.cfg, iid)
        if not dst.exists():
            if row["scan_status"] != "ok":
                raise ServiceError("not_found", "no thumbnail for corrupt/missing image")
            image_loader.make_thumbnail(self.image_file(iid), dst, self.cfg.thumb_size)
        return dst
