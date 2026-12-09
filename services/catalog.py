from __future__ import annotations
import logging
from pathlib import Path
from core import image_loader, scanner, volume_manager as vm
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

    def add_roots(self, vid, relative_paths: list[str]):
        """Register a sibling set atomically with respect to overlap validation."""
        conn = self.db.conn()
        volume = repo.get_volume(conn, vid)
        if not volume:
            raise ServiceError("not_found", "volume not found")
        if not isinstance(relative_paths, list) or not relative_paths:
            raise ServiceError("bad_request", "select at least one folder")

        normalized = []
        seen = set()
        for raw in relative_paths:
            if not isinstance(raw, str):
                raise ServiceError("bad_request", "invalid folder path")
            raw = raw.replace("\\\\", "/").replace("\\", "/")
            p = safe_join(Path(volume["anchor"]), raw)
            if not p.is_dir():
                raise ServiceError("bad_request", f"not a directory: {raw}")
            rel = "/".join(part for part in raw.split("/") if part not in ("", "."))
            key = path_key(rel)
            if key not in seen:
                normalized.append((rel, key))
                seen.add(key)

        roots = repo.list_roots(conn, vid)
        existing = [(r, path_key(r["relative_path"])) for r in roots]
        # Validate the entire batch before inserting anything.
        for i, (rel, key) in enumerate(normalized):
            for root, root_key in existing:
                if root_key == key:
                    continue
                if _root_paths_overlap(root["relative_path"], rel):
                    raise ServiceError(
                        "conflict",
                        f"folder overlaps an existing registered root: {root['relative_path'] or '.'}",
                    )
            for other_rel, other_key in normalized[:i]:
                if _root_paths_overlap(other_rel, rel):
                    raise ServiceError("conflict", "selected folders overlap each other")
        added = []
        skipped = []
        with self.db.tx() as tx:
            for rel, key in normalized:
                match = next((r for r in roots if path_key(r["relative_path"]) == key), None)
                if match:
                    skipped.append(match)
                else:
                    rid = repo.insert_root(tx, vid, rel)
                    added.append(repo.get_root(tx, rid))
        return {"added": added, "skipped": skipped}

    def list_roots(self, vid):
        conn = self.db.conn()
        volume = repo.get_volume(conn, vid)
        if not volume:
            raise ServiceError("not_found", "volume not found")
        roots = repo.list_roots(conn, vid)
        for root in roots:
            latest_scan = repo.latest_scan_job(conn, root["id"])
            root["last_scan_status"] = latest_scan["status"] if latest_scan else None
            root["last_scan_error"] = latest_scan["error"] if latest_scan else None
            if volume["status"] != "online":
                root["availability"] = "offline"
            else:
                try:
                    root["availability"] = (
                        "available" if safe_join(Path(volume["anchor"]), root["relative_path"]).is_dir()
                        else "missing"
                    )
                except Exception:
                    root["availability"] = "missing"
        return roots

    def list_image_folders(self, volume_id, prefix=None, root_id=None):
        conn = self.db.conn()
        volume = repo.get_volume(conn, volume_id)
        if not volume:
            raise ServiceError("not_found", "volume not found")
        root = repo.get_root(conn, root_id) if root_id else None
        if root and root["volume_id"] != volume_id:
            raise ServiceError("bad_request", "root does not belong to this volume")
        folders = repo.list_image_folders(conn, volume_id, prefix)
        for folder in folders:
            if volume["status"] != "online":
                folder["availability"] = "offline"
                continue
            try:
                exists = safe_join(Path(volume["anchor"]), folder["path"]).is_dir()
            except Exception:
                exists = False
            if not exists:
                folder["availability"] = "missing"
            elif root and root["last_scan_at"] and folder["present_count"] == 0:
                folder["availability"] = "empty"
            else:
                folder["availability"] = "available"
        return folders

    def cleanup_preview(self, root_id):
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume:
            raise ServiceError("not_found", "volume not found")
        relative_path = "/".join(
            part for part in (root["relative_path"] or "").replace("\\", "/").split("/")
            if part not in ("", ".")
        )
        count = len(repo.image_ids_under_path(conn, root["volume_id"], relative_path))
        return {
            "root_id": root_id,
            "volume_id": root["volume_id"],
            "relative_path": relative_path,
            "image_count": count,
            "originals_untouched": True,
        }

    def remove_root(self, root_id):
        preview = self.cleanup_preview(root_id)
        thumb_ids = []
        with self.db.tx() as tx:
            root = repo.get_root(tx, root_id)
            if not root:
                raise ServiceError("not_found", "root not found")
            if repo.has_active_scan(tx, root_id):
                raise ServiceError("conflict", "Нельзя убирать папку из каталога во время сканирования. Дождитесь окончания задания.")
            thumb_ids = repo.image_ids_under_path(tx, root["volume_id"], preview["relative_path"])
            deleted = repo.delete_images(tx, thumb_ids)
            tx.execute("DELETE FROM roots WHERE id=?", (root_id,))

        thumb_errors = 0
        removed_thumbnails = 0
        for iid in thumb_ids:
            thumb = image_loader.thumb_path(self.cfg, iid)
            try:
                if thumb.exists():
                    thumb.unlink()
                    removed_thumbnails += 1
                try:
                    thumb.parent.rmdir()  # Remove an empty hash bucket only.
                except OSError:
                    pass
            except OSError:
                thumb_errors += 1
                log.exception("could not remove thumbnail for deleted catalog image %s", iid)
        return {
            **preview,
            "deleted_images": deleted,
            "deleted_thumbnails": removed_thumbnails,
            "thumbnail_cleanup_errors": thumb_errors,
        }

    def request_scan(self, root_id) -> str:
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        v = repo.get_volume(conn, root["volume_id"])
        if not v or v["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        with self.db.tx() as tx:
            # Serialize scan enqueue with catalog cleanup so a scan cannot start
            # against a root while it is being removed.
            if not repo.get_root(tx, root_id):
                raise ServiceError("not_found", "root not found")
            if repo.has_active_scan(tx, root_id):
                raise ServiceError("conflict", "scan already queued or running for this root")
            return repo.create_job(tx, "scan_root", {"root_id": root_id}, priority=10)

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
        # A catalog cleanup may have removed the image while this worker was
        # decoding it. Never leave a thumbnail for a row that no longer exists.
        if not repo.get_image(self.db.conn(), iid):
            dst.unlink(missing_ok=True)
            ctx.checkpoint()
            return {"skipped": "removed"}
        ctx.checkpoint()
        return {"thumbnail": str(dst)}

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
