from __future__ import annotations
import json, logging, math, uuid
from pathlib import Path

from PIL import Image
from core import image_loader, scanner, volume_manager as vm, fingerprints, duplicate_finder, duplicate_confirmation, ocr, embeddings
from core import global_sample, video_probe, video_poster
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


# --- Gallery state: persisted per library under a single settings key. ---

_GALLERY_STATE_VERSION = 1
_GALLERY_VIEW_MODES = ("all", "folders")
_GALLERY_DIRECTIONS = ("asc", "desc")
_GALLERY_STATUSES = ("", "ok", "corrupt", "missing")  # scan_status values plus "no filter"
_GALLERY_MAX_Q = 200
_GALLERY_MAX_SEARCH_Q = 200
_GALLERY_MAX_SAMPLE_NAME = 200
# Режимы поиска «модель C»: три взаимоисключающих режима в одном поле.
_GALLERY_SEARCH_MODES = ("text", "semantic", "sample")
# Вкладки интерфейса, которые можно сохранить как активную для библиотеки.
_GALLERY_TABS = ("volumes", "gallery", "jobs")

def _gallery_default_state():
    return {"version": _GALLERY_STATE_VERSION, "volume_id": None, "root_id": None,
            "prefix": "", "view_mode": "all", "order": "name", "direction": "asc",
            "status": "", "q": "", "active_tab": "volumes", "anchor_image_id": None,
            "anchor_offset_px": 0, "updated_at": None,
            # Состояние поиска «модель C»: режим, текст запроса, участие
            # образца и сам образец {image_id, name}. Хранится на библиотеку
            # вместе с остальным состоянием галереи; сам факт запуска поиска
            # не хранится — результаты всегда пересобираются явным запуском.
            "search_mode": "text", "search_q": "", "search_with_sample": False,
            "sample": None}

def _gallery_choice(value, allowed, name):
    if not isinstance(value, str) or value not in allowed:
        raise ServiceError("bad_request", f"{name} must be one of: {', '.join(allowed)}")
    return value

def _gallery_id(value, name):
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ServiceError("bad_request", f"{name} must be a non-empty string or null")
    return value

def _validate_gallery_state(conn, payload, base):
    """Overlay validated payload fields onto the current state; reject anything else.

    Validation is complete before the caller writes, so a bad request can never
    corrupt the stored state. Membership checks run against the merged result so
    a partial update cannot leave a root pointing at a different volume.
    """
    known = set(base) | {"updated_at"}
    unknown = sorted(set(payload) - known)
    if unknown:
        raise ServiceError("bad_request",
                           "unknown gallery state field(s): " + ", ".join(unknown))
    state = dict(base)

    if "version" in payload:
        version = payload["version"]
        if isinstance(version, bool) or version != _GALLERY_STATE_VERSION:
            raise ServiceError("bad_request",
                               f"unsupported gallery state version: {version!r}")
        state["version"] = version
    if "volume_id" in payload:
        state["volume_id"] = _gallery_id(payload["volume_id"], "volume_id")
    if "root_id" in payload:
        state["root_id"] = _gallery_id(payload["root_id"], "root_id")
    if "anchor_image_id" in payload:
        state["anchor_image_id"] = _gallery_id(payload["anchor_image_id"],
                                               "anchor_image_id")
    if "prefix" in payload:
        if not isinstance(payload["prefix"], str):
            raise ServiceError("bad_request", "prefix must be a string")
        state["prefix"] = payload["prefix"]
    if "view_mode" in payload:
        state["view_mode"] = _gallery_choice(payload["view_mode"],
                                             _GALLERY_VIEW_MODES, "view_mode")
    if "active_tab" in payload:
        state["active_tab"] = _gallery_choice(payload["active_tab"],
                                              _GALLERY_TABS, "active_tab")
    if "order" in payload:
        state["order"] = _gallery_choice(payload["order"],
                                         tuple(sorted(repo._ORDERS)), "order")
    if "direction" in payload:
        state["direction"] = _gallery_choice(payload["direction"],
                                             _GALLERY_DIRECTIONS, "direction")
    if "status" in payload:
        state["status"] = _gallery_choice(payload["status"],
                                          _GALLERY_STATUSES, "status")
    if "q" in payload:
        q = payload["q"]
        if not isinstance(q, str) or len(q) > _GALLERY_MAX_Q:
            raise ServiceError("bad_request",
                               f"q must be a string of at most {_GALLERY_MAX_Q} characters")
        state["q"] = q
    if "anchor_offset_px" in payload:
        offset = payload["anchor_offset_px"]
        if isinstance(offset, bool) or not isinstance(offset, (int, float)) \
                or not math.isfinite(offset):
            raise ServiceError("bad_request",
                               "anchor_offset_px must be a finite number")
        state["anchor_offset_px"] = offset
    if "search_mode" in payload:
        state["search_mode"] = _gallery_choice(payload["search_mode"],
                                               _GALLERY_SEARCH_MODES, "search_mode")
    if "search_q" in payload:
        sq = payload["search_q"]
        if not isinstance(sq, str) or len(sq) > _GALLERY_MAX_SEARCH_Q:
            raise ServiceError("bad_request", "search_q must be a string of at most "
                               f"{_GALLERY_MAX_SEARCH_Q} characters")
        state["search_q"] = sq
    if "search_with_sample" in payload:
        with_sample = payload["search_with_sample"]
        if not isinstance(with_sample, bool):
            raise ServiceError("bad_request", "search_with_sample must be a boolean")
        state["search_with_sample"] = with_sample
    if "sample" in payload:
        sample = payload["sample"]
        if sample is not None:
            # image_id может быть null: глобальный образец хранится вне
            # библиотеки и может не иметь локального идентификатора.
            image_id = sample.get("image_id") if isinstance(sample, dict) else None
            if not isinstance(sample, dict) \
                    or (image_id is not None and (not isinstance(image_id, str) or not image_id)) \
                    or not isinstance(sample.get("name"), str) \
                    or not sample.get("name") \
                    or len(sample["name"]) > _GALLERY_MAX_SAMPLE_NAME:
                raise ServiceError("bad_request", "sample must be null or an object "
                                   "with an optional image_id and a non-empty name of at most "
                                   f"{_GALLERY_MAX_SAMPLE_NAME} characters")
            # Сохраняем только известные поля, отбрасывая лишнее.
            sample = {"image_id": image_id, "name": sample["name"]}
        state["sample"] = sample

    vid, rid = state["volume_id"], state["root_id"]
    if vid is not None and repo.get_volume(conn, vid) is None:
        raise ServiceError("not_found", "volume not found")
    if rid is not None:
        root = repo.get_root(conn, rid)
        if root is None:
            raise ServiceError("not_found", "root not found")
        if state["volume_id"] is None or root["volume_id"] != state["volume_id"]:
            raise ServiceError("bad_request",
                               "root does not belong to the selected volume")
    return state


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

    def set_root_enabled(self, root_id, enabled: bool):
        with self.db.tx() as tx:
            root = repo.get_root(tx, root_id)
            if not root:
                raise ServiceError("not_found", "root not found")
            if not enabled and repo.has_active_scan(tx, root_id):
                raise ServiceError(
                    "conflict",
                    "cannot disable a root while its scan is pending or running",
                )
            repo.set_root_enabled(tx, root_id, enabled)
            return repo.get_root(tx, root_id)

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
            current_root = repo.get_root(tx, root_id)
            if not current_root:
                raise ServiceError("not_found", "root not found")
            if not current_root["enabled"]:
                raise ServiceError("conflict", "root is disabled")
            if repo.has_active_scan(tx, root_id):
                raise ServiceError("conflict", "scan already queued or running for this root")
            return repo.create_job(tx, "scan_root", {"root_id": root_id}, priority=10)

    def run_scan(self, payload, ctx):
        conn = self.db.conn()
        root = repo.get_root(conn, payload["root_id"])
        if not root:
            raise ServiceError("not_found", "root not found")
        if not root["enabled"]:
            log.info("skip scan for disabled root %s", root["id"])
            return {"skipped": "disabled"}
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume went offline")
        stats = scanner.scan_root(self.db, self.cfg, volume, root, ctx)
        repo.set_root_scanned(conn, root["id"])
        repo.update_volume(conn, volume["id"], last_scan_at=utcnow())
        return stats

    def run_thumbnail(self, payload, ctx):
        if ctx is not None:
            ctx.checkpoint()
        iid = payload["image_id"]
        row = repo.get_image(self.db.conn(), iid)
        if not row or row["scan_status"] == "missing":
            return {"skipped": "missing"}
        try:
            src = self.image_file(iid)
        except ServiceError as e:
            if e.code == "offline":
                return {"skipped": "offline"}
            if e.code == "not_found":
                return {"skipped": "missing"}
            raise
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

    def request_video_probe_root(self, root_id, retry_failed: bool = False) -> str:
        """Постановка FFprobe-индексации root в очередь (C3b).

        Защита от параллельной обработки: пока для этого root есть задача
        video_probe_root в состоянии pending/running, повторный запрос
        отклоняется конфликтом.
        """
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        v = repo.get_volume(conn, root["volume_id"])
        if not v or v["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        if not root["enabled"]:
            raise ServiceError("conflict", "root is disabled")
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='video_probe_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1",
            (root_id,),
        ).fetchone()
        if active:
            raise ServiceError("conflict",
                               "video probe already queued or running for this root")
        return repo.create_job(
            conn, "video_probe_root",
            {"root_id": root_id, "retry_failed": bool(retry_failed)}, priority=4,
        )

    def run_video_probe_root(self, payload, ctx):
        conn = self.db.conn()
        root = repo.get_root(conn, payload["root_id"])
        if not root:
            raise ServiceError("not_found", "root not found")
        if not root["enabled"]:
            log.info("skip video probe for disabled root %s", root["id"])
            return {"skipped": "disabled"}
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume went offline")
        return video_probe.probe_root(self.db, self.cfg, volume, root, ctx,
                                      retry_failed=bool(payload.get("retry_failed")))

    def request_video_poster_root(self, root_id, retry_failed: bool = False) -> str:
        """Постановка генерации постеров root в очередь (C3c).

        Защита от параллельной обработки: пока для этого root есть задача
        video_poster_root в состоянии pending/running, повторный запрос
        отклоняется конфликтом.
        """
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        v = repo.get_volume(conn, root["volume_id"])
        if not v or v["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        if not root["enabled"]:
            raise ServiceError("conflict", "root is disabled")
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='video_poster_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1",
            (root_id,),
        ).fetchone()
        if active:
            raise ServiceError("conflict",
                               "video poster already queued or running for this root")
        return repo.create_job(
            conn, "video_poster_root",
            {"root_id": root_id, "retry_failed": bool(retry_failed)}, priority=4,
        )

    def run_video_poster_root(self, payload, ctx):
        conn = self.db.conn()
        root = repo.get_root(conn, payload["root_id"])
        if not root:
            raise ServiceError("not_found", "root not found")
        if not root["enabled"]:
            log.info("skip video poster for disabled root %s", root["id"])
            return {"skipped": "disabled"}
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume went offline")
        return video_poster.poster_root(self.db, self.cfg, volume, root, ctx,
                                        retry_failed=bool(payload.get("retry_failed")))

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
                    # A previous similarity lookup may have marked this
                    # embedding stale while the source volume was temporarily
                    # unavailable. Restore only vectors proven to match the
                    # current source bytes and the active embedding profile.
                    stale_vector = conn.execute(
                        "SELECT 1 FROM image_embeddings WHERE image_id=? AND stale=1 "
                        "AND source_sha256=? AND model_id=? AND model_revision=? "
                        "AND vector_dim=? AND preprocess_version=? AND prompt_version=? "
                        "LIMIT 1",
                        (iid, current_sha, self.cfg.embedding_model_id,
                         self.cfg.embedding_model_revision,
                         int(self.cfg.embedding_dimension),
                         embeddings.IMAGE_PREPROCESS_VERSION,
                         embeddings.IMAGE_PROMPT_VERSION),
                    ).fetchone()
                    if stale_vector and fingerprints.verify_source_hash(source, current_sha):
                        with self.db.tx() as tx:
                            tx.execute(
                                "UPDATE image_embeddings SET stale=0 "
                                "WHERE image_id=? AND source_sha256=? AND model_id=? "
                                "AND model_revision=? AND vector_dim=? AND stale=1 "
                                "AND preprocess_version=? AND prompt_version=?",
                                (iid, current_sha, self.cfg.embedding_model_id,
                                 self.cfg.embedding_model_revision,
                                 int(self.cfg.embedding_dimension),
                                 embeddings.IMAGE_PREPROCESS_VERSION,
                                 embeddings.IMAGE_PROMPT_VERSION),
                            )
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
                                "(SELECT group_id FROM duplicate_members "
                                "GROUP BY group_id HAVING COUNT(*) >= 2)"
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

    def request_duplicate_confirmation_root(self, root_id: str) -> str:
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='confirm_duplicates_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1", (root_id,)
        ).fetchone()
        if active:
            raise ServiceError("conflict", "duplicate confirmation already queued or running")
        return repo.create_job(conn, "confirm_duplicates_root", {"root_id": root_id}, priority=4)

    def run_duplicate_confirmation_root(self, payload, ctx):
        conn = self.db.conn()
        root = repo.get_root(conn, payload["root_id"])
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        prefix = path_key(root["relative_path"].strip("/"))
        rows = conn.execute(
            "SELECT id, relative_path FROM images WHERE volume_id=? AND scan_status='ok'",
            (volume["id"],),
        ).fetchall()
        root_ids = {
            row["id"] for row in rows
            if not prefix or path_key(row["relative_path"]) == prefix
            or path_key(row["relative_path"]).startswith(prefix + "/")
        }
        if not root_ids:
            return {"images_in_root": 0, "indexed_images": 0, "unfingerprinted_images": 0,
                    "candidates": 0, "candidates_truncated": False,
                    "confirmed": 0, "rejected": 0, "uncertain": 0,
                    "unchanged": 0, "stale": 0, "failed": 0}
        # Join by volume and filter the selected root in Python. Building one
        # SQL IN clause from every image ID hits SQLite's variable limit on
        # large roots (and needlessly constructs a huge query string).
        indexed_rows = conn.execute(
            "SELECT f.image_id, f.sha256, f.pixel_width, f.pixel_height, "
            "f.pixel_mode, f.phash, f.dhash FROM fingerprints f "
            "JOIN images i ON i.id=f.image_id "
            "WHERE i.volume_id=? AND i.scan_status='ok' ORDER BY f.image_id",
            (volume["id"],),
        ).fetchall()
        root_fingerprints = [
            dict(row) for row in indexed_rows if row["image_id"] in root_ids
        ]
        candidate_pairs = duplicate_finder.visual_candidate_pairs(
            root_fingerprints, max_aspect_ratio_delta=0.15, max_pairs=2001
        )
        candidates_truncated = len(candidate_pairs) > 2000
        root_hashes = {row["image_id"]: row["sha256"] for row in root_fingerprints}
        pairs = [p for p in candidate_pairs[:2000]
                 if root_hashes.get(p.left_id) != root_hashes.get(p.right_id)]
        stats = {"images_in_root": len(root_ids), "indexed_images": len(root_fingerprints),
                 "unfingerprinted_images": len(root_ids) - len(root_fingerprints),
                 "candidates": len(pairs), "candidates_truncated": candidates_truncated,
                 "confirmed": 0, "rejected": 0, "uncertain": 0,
                 "unchanged": 0, "stale": 0, "failed": 0}
        for index, pair in enumerate(pairs, 1):
            ctx.checkpoint()
            left_id, right_id = pair.left_id, pair.right_id
            left_fp = conn.execute("SELECT sha256 FROM fingerprints WHERE image_id=?",
                                   (left_id,)).fetchone()
            right_fp = conn.execute("SELECT sha256 FROM fingerprints WHERE image_id=?",
                                    (right_id,)).fetchone()
            if not left_fp or not right_fp:
                stats["stale"] += 1
                continue
            left_sha, right_sha = left_fp["sha256"], right_fp["sha256"]
            cached = conn.execute(
                "SELECT outcome FROM duplicate_confirmations WHERE left_image_id=? "
                "AND right_image_id=? AND stale=0 AND algorithm_version=? "
                "AND left_sha256=? AND right_sha256=?",
                (left_id, right_id, duplicate_confirmation.CONFIRMATION_VERSION,
                 left_sha, right_sha),
            ).fetchone()
            if cached:
                stats["unchanged"] += 1
                stats[cached["outcome"]] += 1
                continue
            try:
                left_path, right_path = self.image_file(left_id), self.image_file(right_id)
                stale_ids = []
                if not fingerprints.verify_source_hash(left_path, left_sha):
                    stale_ids.append(left_id)
                if not fingerprints.verify_source_hash(right_path, right_sha):
                    stale_ids.append(right_id)
                if stale_ids:
                    stats["stale"] += 1
                    with self.db.tx() as tx:
                        for stale_id in stale_ids:
                            repo.mark_analyses_stale(tx, stale_id)
                            repo.delete_fingerprints(tx, stale_id)
                            tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (stale_id,))
                        tx.execute(
                            "DELETE FROM duplicate_groups WHERE id NOT IN "
                            "(SELECT group_id FROM duplicate_members "
                            "GROUP BY group_id HAVING COUNT(*) >= 2)"
                        )
                    continue
                result = duplicate_confirmation.confirm_visual_duplicate(left_path, right_path)
                changed_ids = []
                if not fingerprints.verify_source_hash(left_path, left_sha):
                    changed_ids.append(left_id)
                if not fingerprints.verify_source_hash(right_path, right_sha):
                    changed_ids.append(right_id)
                if changed_ids:
                    stats["stale"] += 1
                    with self.db.tx() as tx:
                        for changed_id in changed_ids:
                            repo.mark_analyses_stale(tx, changed_id)
                            repo.delete_fingerprints(tx, changed_id)
                            tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (changed_id,))
                        tx.execute(
                            "DELETE FROM duplicate_groups WHERE id NOT IN "
                            "(SELECT group_id FROM duplicate_members "
                            "GROUP BY group_id HAVING COUNT(*) >= 2)"
                        )
                    continue
                outcome = ("confirmed" if result.confirmed else
                           "uncertain" if result.overlap_fraction is None else "rejected")
                with self.db.tx() as tx:
                    tx.execute(
                        "INSERT INTO duplicate_confirmations "
                        "(id,left_image_id,right_image_id,left_sha256,right_sha256,outcome,"
                        "method,confidence,overlap_fraction,inliers,good_matches,reason,"
                        "algorithm_version,stale,checked_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?) "
                        "ON CONFLICT(left_image_id,right_image_id) DO UPDATE SET "
                        "left_sha256=excluded.left_sha256,right_sha256=excluded.right_sha256,"
                        "outcome=excluded.outcome,method=excluded.method,"
                        "confidence=excluded.confidence,overlap_fraction=excluded.overlap_fraction,"
                        "inliers=excluded.inliers,good_matches=excluded.good_matches,"
                        "reason=excluded.reason,algorithm_version=excluded.algorithm_version,"
                        "stale=0,checked_at=excluded.checked_at",
                        (uuid.uuid4().hex, left_id, right_id, left_sha, right_sha, outcome,
                         result.method, result.confidence, result.overlap_fraction,
                         result.inliers, result.good_matches, result.reason,
                         result.version, utcnow()),
                    )
                stats[outcome] += 1
            except Exception as exc:
                stats["failed"] += 1
                log.warning("duplicate confirmation failed for %s/%s: %s",
                            left_id, right_id, exc)
            ctx.progress(index / max(1, len(pairs)),
                         f"Проверка дубликатов: {index}/{len(pairs)}; "
                         f"подтверждено {stats['confirmed']}; ошибок {stats['failed']}")
        return stats

    def request_ocr_images(self, image_ids: list[str]) -> str:
        ids = list(dict.fromkeys(str(i) for i in image_ids if i))
        if not ids:
            raise ServiceError("bad_request", "select at least one image for OCR")
        if len(ids) > 500:
            raise ServiceError("bad_request", "OCR selection is limited to 500 images per job")
        try:
            ocr.tesseract_info(self.cfg.tesseract_cmd, self.cfg.ocr_languages)
        except ocr.OCRUnavailableError as exc:
            raise ServiceError("unavailable", str(exc)) from exc
        except ValueError as exc:
            raise ServiceError("bad_request", str(exc)) from exc
        for iid in ids:
            row = repo.get_image(self.db.conn(), iid)
            if not row:
                raise ServiceError("not_found", f"image not found: {iid}")
            if row["volume_status"] != "online":
                raise ServiceError("offline", f"image volume is offline: {iid}")
            if row["scan_status"] != "ok":
                raise ServiceError("bad_request", f"image is not readable in catalog: {iid}")
        return repo.create_job(
            self.db.conn(), "ocr_images",
            {"image_ids": ids, "languages": self.cfg.ocr_languages}, priority=6,
        )

    def request_ocr_root(self, root_id: str) -> str:
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='ocr_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1", (root_id,)
        ).fetchone()
        if active:
            raise ServiceError("conflict", "OCR already queued or running for this root")
        try:
            ocr.tesseract_info(self.cfg.tesseract_cmd, self.cfg.ocr_languages)
        except ocr.OCRUnavailableError as exc:
            raise ServiceError("unavailable", str(exc)) from exc
        except ValueError as exc:
            raise ServiceError("bad_request", str(exc)) from exc
        return repo.create_job(
            conn, "ocr_root", {"root_id": root_id, "languages": self.cfg.ocr_languages},
            priority=6,
        )

    def run_ocr_images(self, payload, ctx):
        conn = self.db.conn()
        languages = payload.get("languages") or self.cfg.ocr_languages
        info = ocr.tesseract_info(self.cfg.tesseract_cmd, languages)
        if "root_id" in payload:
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
            image_ids = [
                row["id"] for row in rows
                if not prefix or path_key(row["relative_path"]) == prefix
                or path_key(row["relative_path"]).startswith(prefix + "/")
            ]
        else:
            image_ids = list(dict.fromkeys(payload.get("image_ids") or []))

        stats = {"total": len(image_ids), "processed": 0, "unchanged": 0,
                 "stale": 0, "failed": 0, "characters": 0}
        for index, iid in enumerate(image_ids, 1):
            ctx.checkpoint()
            try:
                row = repo.get_image(conn, iid)
                if not row or row["volume_status"] != "online" or row["scan_status"] != "ok":
                    stats["failed"] += 1
                    continue
                source = self.image_file(iid)
                source_sha = fingerprints.sha256_file(source)
                cached = conn.execute(
                    "SELECT 1 FROM image_ocr WHERE image_id=? AND engine='tesseract' "
                    "AND engine_version=? AND language=? AND source_sha256=? "
                    "AND stale=0 AND status='completed' LIMIT 1",
                    (iid, info["version"], languages, source_sha),
                ).fetchone()
                if cached:
                    stats["unchanged"] += 1
                    continue

                try:
                    result = ocr.recognize_image(
                        source, executable=info["executable"], languages=languages,
                        timeout_seconds=self.cfg.ocr_timeout_seconds,
                    )
                except Exception as exc:
                    if not fingerprints.verify_source_hash(source, source_sha):
                        with self.db.tx() as tx:
                            repo.mark_analyses_stale(tx, iid)
                            repo.delete_fingerprints(tx, iid)
                            tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (iid,))
                            tx.execute(
                                "DELETE FROM duplicate_groups WHERE id NOT IN "
                                "(SELECT group_id FROM duplicate_members "
                                "GROUP BY group_id HAVING COUNT(*) >= 2)"
                            )
                        stats["stale"] += 1
                    else:
                        with self.db.tx() as tx:
                            tx.execute(
                                "DELETE FROM image_ocr WHERE image_id=? AND engine='tesseract' "
                                "AND engine_version=? AND language=?",
                                (iid, info["version"], languages),
                            )
                            tx.execute(
                                "INSERT INTO image_ocr "
                                "(id,image_id,engine,engine_version,language,text_content,"
                                "confidence,source_sha256,status,error,stale) "
                                "VALUES (?,?,?,?,?,'',NULL,?,'failed',?,0)",
                                (uuid.uuid4().hex, iid, "tesseract", info["version"],
                                 languages, source_sha, f"{type(exc).__name__}: {exc}"[:2000]),
                            )
                        stats["failed"] += 1
                    log.warning("OCR failed for image %s: %s", iid, exc)
                    continue

                if not fingerprints.verify_source_hash(source, source_sha):
                    with self.db.tx() as tx:
                        repo.mark_analyses_stale(tx, iid)
                        repo.delete_fingerprints(tx, iid)
                        tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (iid,))
                        tx.execute(
                            "DELETE FROM duplicate_groups WHERE id NOT IN "
                            "(SELECT group_id FROM duplicate_members "
                            "GROUP BY group_id HAVING COUNT(*) >= 2)"
                        )
                    stats["stale"] += 1
                    continue

                with self.db.tx() as tx:
                    tx.execute(
                        "DELETE FROM image_ocr WHERE image_id=? AND engine='tesseract' "
                        "AND engine_version=? AND language=?",
                        (iid, info["version"], languages),
                    )
                    tx.execute(
                        "INSERT INTO image_ocr "
                        "(id,image_id,engine,engine_version,language,text_content,"
                        "confidence,source_sha256,status,error,stale) "
                        "VALUES (?,?,?,?,?,?,?,?, 'completed',NULL,0)",
                        (uuid.uuid4().hex, iid, "tesseract", info["version"],
                         languages, result.text, result.confidence, source_sha),
                    )
                stats["processed"] += 1
                stats["characters"] += len(result.text)
            except Exception as exc:
                stats["failed"] += 1
                log.warning("OCR processing failed for image %s: %s", iid, exc)
            finally:
                ctx.progress(
                    index / max(1, len(image_ids)),
                    f"OCR: {index}/{len(image_ids)}; готово {stats['processed']}; "
                    f"без изменений {stats['unchanged']}; ошибок {stats['failed']}",
                )
        return stats

    def search_ocr(self, query: str, limit: int = 100):
        import re
        tokens = re.findall(r"[\w]+", query or "", flags=re.UNICODE)
        if not tokens:
            return {"total": 0, "items": []}
        match = " AND ".join('"' + token.replace('"', '""') + '"' for token in tokens[:12])
        rows = self.db.conn().execute(
            "SELECT o.id AS ocr_id,o.image_id,o.text_content,o.confidence,o.engine,"
            "o.engine_version,o.language,o.source_sha256,i.filename,i.relative_path,"
            "v.status AS volume_status FROM image_ocr_fts f "
            "JOIN image_ocr o ON o.id=f.ocr_id "
            "JOIN images i ON i.id=o.image_id "
            "JOIN volumes v ON v.id=i.volume_id "
            "WHERE image_ocr_fts MATCH ? AND o.status='completed' AND o.stale=0 "
            "ORDER BY rank LIMIT ?",
            (match, min(200, max(1, int(limit)))),
        ).fetchall()
        items, stale_ids = [], set()
        for row in rows:
            item = dict(row)
            if row["volume_status"] == "online":
                try:
                    source = self.image_file(row["image_id"])
                    if not fingerprints.verify_source_hash(source, row["source_sha256"] or ""):
                        stale_ids.add(row["image_id"])
                        continue
                    item["source_verified"] = True
                except (OSError, ServiceError):
                    continue
            else:
                item["source_verified"] = False
            item.pop("source_sha256", None)
            item.pop("volume_status", None)
            items.append(item)
        if stale_ids:
            with self.db.tx() as tx:
                for iid in sorted(stale_ids):
                    repo.mark_analyses_stale(tx, iid)
                    repo.delete_fingerprints(tx, iid)
                    tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (iid,))
                tx.execute(
                    "DELETE FROM duplicate_groups WHERE id NOT IN "
                    "(SELECT group_id FROM duplicate_members "
                    "GROUP BY group_id HAVING COUNT(*) >= 2)"
                )
        return {"total": len(items), "items": items}

    def export_ocr_text(self, image_ids: list[str]) -> str:
        ids = list(dict.fromkeys(str(i) for i in image_ids if i))[:500]
        if not ids:
            raise ServiceError("bad_request", "select at least one image for OCR export")
        conn = self.db.conn()
        blocks, stale_ids = [], set()
        for iid in ids:
            row = repo.get_image(conn, iid)
            if not row:
                continue
            result = conn.execute(
                "SELECT engine,engine_version,language,text_content,source_sha256 "
                "FROM image_ocr WHERE image_id=? AND status='completed' AND stale=0 "
                "ORDER BY created_at DESC LIMIT 1", (iid,)
            ).fetchone()
            if not result:
                continue
            verified = False
            if row["volume_status"] == "online":
                try:
                    source = self.image_file(iid)
                    if not fingerprints.verify_source_hash(source, result["source_sha256"] or ""):
                        stale_ids.add(iid)
                        continue
                    verified = True
                except (OSError, ServiceError):
                    continue
            marker = "verified" if verified else "offline-cache-unverified"
            blocks.append(
                f"===== {row['filename']} =====\n"
                f"Path: {row['relative_path']}\n"
                f"OCR: {result['engine']} {result['engine_version'] or ''} "
                f"[{result['language'] or 'unspecified'}; {marker}]\n\n"
                f"{result['text_content']}\n"
            )
        if stale_ids:
            with self.db.tx() as tx:
                for iid in sorted(stale_ids):
                    repo.mark_analyses_stale(tx, iid)
                    repo.delete_fingerprints(tx, iid)
                    tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (iid,))
                tx.execute(
                    "DELETE FROM duplicate_groups WHERE id NOT IN "
                    "(SELECT group_id FROM duplicate_members "
                    "GROUP BY group_id HAVING COUNT(*) >= 2)"
                )
        return "\n".join(blocks)

    def request_embedding_images(self, image_ids: list[str]) -> str:
        ids = list(dict.fromkeys(str(i) for i in image_ids if i))
        if not ids:
            raise ServiceError("bad_request", "select at least one image for embeddings")
        if len(ids) > 500:
            raise ServiceError("bad_request", "embedding selection is limited to 500 images per job")
        for iid in ids:
            row = repo.get_image(self.db.conn(), iid)
            if not row:
                raise ServiceError("not_found", f"image not found: {iid}")
            if row["volume_status"] != "online":
                raise ServiceError("offline", f"image volume is offline: {iid}")
            if row["scan_status"] != "ok":
                raise ServiceError("bad_request", f"image is not readable in catalog: {iid}")
        # Dedup guard для одиночных запросов (путь UI «поставить образец в
        # очередь»): пока изображение уже pending/running внутри
        # embedding_images-задания, повторный запрос возвращает id этого
        # задания вместо дубля (идемпотентная повторная постановка).
        # Пакетные запросы сохраняют прежнюю семантику: одно новое задание
        # содержит весь переданный список, поэтому один запрос всегда
        # соответствует одному заданию со всеми запрошенными изображениями.
        # BEGIN IMMEDIATE сериализует проверку с конкурентными вставками.
        with self.db.tx() as conn:
            if len(ids) == 1:
                rows = conn.execute(
                    "SELECT id, payload_json FROM jobs WHERE kind='embedding_images' "
                    "AND status IN ('pending','running') ORDER BY created_at"
                ).fetchall()
                for row in rows:
                    try:
                        qids = [str(q) for q in
                                json.loads(row["payload_json"]).get("image_ids", [])]
                    except (TypeError, ValueError):
                        continue
                    if ids[0] in qids:
                        return row["id"]
            return repo.create_job(conn, "embedding_images", {"image_ids": ids}, priority=5)

    def request_embedding_root(self, root_id: str) -> str:
        conn = self.db.conn()
        root = repo.get_root(conn, root_id)
        if not root:
            raise ServiceError("not_found", "root not found")
        volume = repo.get_volume(conn, root["volume_id"])
        if not volume or volume["status"] != "online":
            raise ServiceError("offline", "volume is offline")
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE kind='embedding_root' "
            "AND status IN ('pending','running') "
            "AND json_extract(payload_json,'$.root_id')=? LIMIT 1", (root_id,)
        ).fetchone()
        if active:
            raise ServiceError("conflict", "embeddings already queued or running for this root")
        return repo.create_job(
            conn, "embedding_root", {"root_id": root_id}, priority=5,
        )

    def run_embedding_images(self, payload, ctx):
        import numpy as np

        conn = self.db.conn()
        client = embeddings.EmbeddingClient(self.cfg)
        if "root_id" in payload:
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
            image_ids = [
                row["id"] for row in rows
                if not prefix or path_key(row["relative_path"]) == prefix
                or path_key(row["relative_path"]).startswith(prefix + "/")
            ]
        else:
            image_ids = list(dict.fromkeys(payload.get("image_ids") or []))

        model_id = self.cfg.embedding_model_id
        revision = self.cfg.embedding_model_revision
        dimension = int(self.cfg.embedding_dimension)
        stats = {"total": len(image_ids), "processed": 0, "unchanged": 0,
                 "stale": 0, "failed": 0}
        for index, iid in enumerate(image_ids, 1):
            ctx.checkpoint()
            try:
                row = repo.get_image(conn, iid)
                if not row or row["volume_status"] != "online" or row["scan_status"] != "ok":
                    stats["failed"] += 1
                    continue
                source = self.image_file(iid)
                source_sha = fingerprints.sha256_file(source)
                cached = conn.execute(
                    "SELECT 1 FROM image_embeddings WHERE image_id=? AND model_id=? "
                    "AND model_revision=? AND vector_dim=? AND preprocess_version=? "
                    "AND prompt_version=? AND source_sha256=? AND stale=0 LIMIT 1",
                    (iid, model_id, revision, dimension,
                     embeddings.IMAGE_PREPROCESS_VERSION,
                     embeddings.IMAGE_PROMPT_VERSION, source_sha),
                ).fetchone()
                if cached:
                    stats["unchanged"] += 1
                    continue

                try:
                    vector = client.embed_image(source)
                except embeddings.EmbeddingProtocolError as exc:
                    # A server/protocol failure affects every image; fail the job
                    # immediately instead of repeating a long timeout per file.
                    raise ServiceError("unavailable", str(exc)) from exc
                except Exception as exc:
                    stats["failed"] += 1
                    log.warning("Embedding failed for image %s: %s", iid, exc)
                    continue

                if not fingerprints.verify_source_hash(source, source_sha):
                    with self.db.tx() as tx:
                        repo.mark_analyses_stale(tx, iid)
                        repo.delete_fingerprints(tx, iid)
                        tx.execute("DELETE FROM duplicate_members WHERE image_id=?", (iid,))
                        tx.execute(
                            "DELETE FROM duplicate_groups WHERE id NOT IN "
                            "(SELECT group_id FROM duplicate_members "
                            "GROUP BY group_id HAVING COUNT(*) >= 2)"
                        )
                    stats["stale"] += 1
                    continue

                vector_data = np.asarray(vector, dtype="<f4").tobytes(order="C")
                with self.db.tx() as tx:
                    tx.execute(
                        "INSERT INTO image_embeddings "
                        "(id,image_id,model_id,model_revision,backend,vector_dim,"
                        "vector_dtype,vector_data,normalized,preprocess_version,"
                        "prompt_version,source_sha256,stale) "
                        "VALUES (?,?,?,?,?,?, 'float32', ?,1,?,?,?,0) "
                        "ON CONFLICT(image_id,model_id,model_revision,"
                        "preprocess_version,prompt_version) DO UPDATE SET "
                        "backend=excluded.backend,vector_dim=excluded.vector_dim,"
                        "vector_dtype=excluded.vector_dtype,vector_data=excluded.vector_data,"
                        "normalized=1,source_sha256=excluded.source_sha256,"
                        "stale=0,created_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
                        (uuid.uuid4().hex, iid, model_id, revision,
                         self.cfg.embedding_backend, dimension, vector_data,
                         embeddings.IMAGE_PREPROCESS_VERSION,
                         embeddings.IMAGE_PROMPT_VERSION, source_sha),
                    )
                stats["processed"] += 1
            except ServiceError as exc:
                if exc.code == "unavailable":
                    raise
                stats["failed"] += 1
                log.warning("Embedding processing failed for image %s: %s", iid, exc)
            except Exception as exc:
                stats["failed"] += 1
                log.warning("Embedding processing failed for image %s: %s", iid, exc)
            finally:
                ctx.progress(
                    index / max(1, len(image_ids)),
                    f"Эмбеддинги: {index}/{len(image_ids)}; готово {stats['processed']}; "
                    f"без изменений {stats['unchanged']}; ошибок {stats['failed']}",
                )
        return stats

    def search_semantic(self, query: str, limit: int = 100):
        if not (query or "").strip():
            raise ServiceError("bad_request", "semantic search query must not be empty")
        try:
            client = embeddings.EmbeddingClient(self.cfg)
            query_vector = client.embed_query(query)
        except (ValueError, embeddings.EmbeddingProtocolError) as exc:
            raise ServiceError("unavailable", str(exc)) from exc

        result = self._search_embedding_vector(query_vector, limit=limit)
        result["query"] = query
        return result

    def _search_embedding_vector(self, query_vector, limit=24, exclude_image_id=None):
        import numpy as np

        limit = min(200, max(1, int(limit)))
        query_vector = np.asarray(query_vector, dtype=np.float32)
        if query_vector.ndim != 1 or query_vector.size != int(self.cfg.embedding_dimension):
            raise ServiceError("bad_request", "image embedding has an unexpected dimension")
        if not np.isfinite(query_vector).all():
            raise ServiceError("bad_request", "image embedding contains non-finite values")
        query_norm = float(np.linalg.norm(query_vector))
        if not np.isfinite(query_norm) or query_norm <= 1e-12:
            raise ServiceError("bad_request", "image embedding has an invalid norm")
        query_vector = query_vector / query_norm

        # Stream vector batches from SQLite. Original files are checked only
        # for the best candidates, never during the full-catalog ranking pass.
        cursor = self.db.conn().execute(
            "SELECT e.image_id,e.vector_data,e.vector_dtype,e.source_sha256,"
            "i.filename,i.relative_path,v.anchor,v.status AS volume_status "
            "FROM image_embeddings e JOIN images i ON i.id=e.image_id "
            "JOIN volumes v ON v.id=i.volume_id "
            "WHERE e.model_id=? AND e.model_revision=? AND e.vector_dim=? "
            "AND e.preprocess_version=? AND e.prompt_version=? AND e.stale=0 "
            "AND i.scan_status='ok' ORDER BY e.image_id",
            (self.cfg.embedding_model_id, self.cfg.embedding_model_revision,
             int(self.cfg.embedding_dimension), embeddings.IMAGE_PREPROCESS_VERSION,
             embeddings.IMAGE_PROMPT_VERSION),
        )
        dimension = query_vector.size
        candidate_count = 0
        keep = min(800, max(limit, limit * 4))
        best_scores = np.empty(0, dtype=np.float32)
        best_rows = []
        stale_ids = set()

        while True:
            batch = cursor.fetchmany(2048)
            if not batch:
                break
            vectors, records = [], []
            for row in batch:
                if row["image_id"] == exclude_image_id:
                    continue
                if row["vector_dtype"] == "float32":
                    dtype = "<f4"
                elif row["vector_dtype"] == "float16":
                    dtype = "<f2"
                else:
                    log.warning("Ignoring unsupported embedding dtype for image %s", row["image_id"])
                    continue
                try:
                    vector = np.frombuffer(row["vector_data"], dtype=dtype)
                    if vector.size != dimension:
                        continue
                    # Promote float16 before any reduction: its accumulator is
                    # not precise enough for a 768-dimensional L2 norm.
                    vectors.append(vector.astype(np.float32, copy=False))
                    records.append(row)
                except (TypeError, ValueError):
                    log.warning("Ignoring invalid embedding row for image %s", row["image_id"])
            if not vectors:
                continue

            matrix = np.vstack(vectors)
            norms = np.linalg.norm(matrix, axis=1)
            valid = np.isfinite(matrix).all(axis=1) & np.isfinite(norms) & (norms > 1e-12)
            if not valid.all():
                log.warning("Ignoring %d invalid embedding vector(s)", int((~valid).sum()))
                matrix = matrix[valid]
                norms = norms[valid]
                records = [row for row, keep_row in zip(records, valid) if keep_row]
            if not records:
                continue
            matrix /= norms[:, None]
            scores = matrix @ query_vector
            candidate_count += len(records)
            take = min(keep, len(scores))
            batch_ids = np.asarray([row["image_id"] for row in records])
            indices = np.lexsort((batch_ids, -scores))[:take]
            merged_scores = np.concatenate((best_scores, scores[indices]))
            merged_rows = best_rows + [records[int(index)] for index in indices]
            take = min(keep, len(merged_scores))
            merged_ids = np.asarray([row["image_id"] for row in merged_rows])
            chosen = np.lexsort((merged_ids, -merged_scores))[:take]
            best_scores = merged_scores[chosen]
            best_rows = [merged_rows[int(index)] for index in chosen]

        best_ids = np.asarray([row["image_id"] for row in best_rows])
        order = np.lexsort((best_ids, -best_scores))
        items = []
        sources_checked = 0
        for index in order:
            row = best_rows[int(index)]
            verified = False
            if row["volume_status"] == "online":
                sources_checked += 1
                try:
                    source = safe_join(Path(row["anchor"]), row["relative_path"])
                    if not source.is_file():
                        # An unavailable source is not evidence that its bytes
                        # changed. Skip it for this request, but preserve all
                        # content-derived data (OCR, confirmations, embeddings).
                        continue
                    if not fingerprints.verify_source_hash(source, row["source_sha256"]):
                        stale_ids.add(row["image_id"])
                        continue
                    verified = True
                except (OSError, ServiceError):
                    continue
            items.append({
                "image_id": row["image_id"], "filename": row["filename"],
                "relative_path": row["relative_path"],
                "score": float(best_scores[int(index)]),
                "source_verified": verified,
            })
            if len(items) >= limit:
                break

        if stale_ids:
            # Search is observational: invalidate derived analyses, but leave
            # fingerprints and duplicate membership for the fingerprint job
            # to reconcile. A file may be changing while it is being hashed.
            with self.db.tx() as tx:
                for iid in sorted(stale_ids):
                    repo.mark_analyses_stale(tx, iid)

        candidate_window = len(best_rows)
        candidate_window_exhausted = (
            len(items) < limit
            and candidate_window == keep
            and candidate_count > candidate_window
        )
        return {
            "total": len(items),
            "candidate_vectors": candidate_count,
            "candidate_window": candidate_window,
            "sources_checked": sources_checked,
            "verification_window_exhausted": candidate_window_exhausted,
            "items": items,
        }

    def search_similar_image(self, image_id: str, limit: int = 24):
        import numpy as np

        row = repo.get_image(self.db.conn(), image_id)
        if not row:
            raise ServiceError("not_found", "image not found")
        if row["volume_status"] != "online" or row["scan_status"] != "ok":
            raise ServiceError("offline", "source image is not currently accessible")
        source = self.image_file(image_id)
        source_sha = fingerprints.sha256_file(source)
        cached = self.db.conn().execute(
            "SELECT vector_data,vector_dtype,vector_dim,source_sha256 FROM image_embeddings "
            "WHERE image_id=? AND model_id=? AND model_revision=? AND vector_dim=? "
            "AND preprocess_version=? AND prompt_version=? AND stale=0 LIMIT 1",
            (image_id, self.cfg.embedding_model_id, self.cfg.embedding_model_revision,
             int(self.cfg.embedding_dimension), embeddings.IMAGE_PREPROCESS_VERSION,
             embeddings.IMAGE_PROMPT_VERSION),
        ).fetchone()
        if not cached or cached["source_sha256"] != source_sha:
            if cached:
                with self.db.tx() as tx:
                    repo.mark_analyses_stale(tx, image_id)
            raise ServiceError(
                "embedding_not_ready",
                "This image has no current embedding. Run its embedding job, then retry."
            )
        dtype = "<f4" if cached["vector_dtype"] == "float32" else "<f2"
        vector = np.frombuffer(cached["vector_data"], dtype=dtype).astype(np.float32)
        if vector.size != int(self.cfg.embedding_dimension) or not np.isfinite(vector).all():
            raise ServiceError("conflict", "Stored image embedding is invalid; re-embed this image.")
        result = self._search_embedding_vector(
            vector, limit=limit, exclude_image_id=image_id
        )
        if not fingerprints.verify_source_hash(source, source_sha):
            with self.db.tx() as tx:
                repo.mark_analyses_stale(tx, image_id)
            raise ServiceError("conflict", "Source image changed during similarity search; re-embed it.")
        result["query_image_id"] = image_id
        result["query_source"] = "catalog"
        return result

    def search_similar_image_bytes(self, image_data: bytes, limit: int = 24):
        try:
            client = embeddings.EmbeddingClient(self.cfg)
            vector = client.embed_image_bytes(image_data)
        except embeddings.EmbeddingProtocolError as exc:
            raise ServiceError("unavailable", str(exc)) from exc
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ServiceError("bad_request", f"Unsupported or invalid image: {exc}") from exc
        result = self._search_embedding_vector(vector, limit=limit)
        result["query_source"] = "upload"
        return result

    # --- Глобальный образец (общий для всех библиотек) ---

    def global_sample_status(self):
        """Метаданные глобального образца или None."""
        return global_sample.load_meta()

    def search_sample_similar(self, limit: int = 24):
        """Похожие в ЭТОЙ библиотеке на глобальный образец.

        Образец хранится вне библиотек (общий конфиг-каталог), поэтому его
        можно применить в любой библиотеке: байты читаются из общего
        хранилища и эмбеддинг строится в модели текущей конфигурации.
        """
        # Пара читается из одной версии хранилища, чтобы мета и байты
        # не могли смешаться при одновременном новом назначении образца.
        meta, data = global_sample.load_pair()
        if meta is None:
            raise ServiceError("conflict", "No global sample is set; assign one first.")
        if not data:
            raise ServiceError("conflict",
                               "Global sample file is missing; reassign the sample.")
        result = self.search_similar_image_bytes(data, limit=limit)
        result["query_source"] = "global_sample"
        result["sample_name"] = meta.get("name")
        return result

    def embedding_status(self):
        try:
            client = embeddings.EmbeddingClient(self.cfg)
            vector = client.embed_query("ImageVault local embedding connection test")
            return {"available": True, "model": self.cfg.embedding_model_id,
                    "revision": self.cfg.embedding_model_revision,
                    "dimension": int(vector.size), "backend": self.cfg.embedding_backend}
        except (ValueError, embeddings.EmbeddingProtocolError) as exc:
            return {"available": False, "error": str(exc),
                    "model": self.cfg.embedding_model_id,
                    "revision": self.cfg.embedding_model_revision}

    def duplicate_candidates(
        self, phash_threshold=8, dhash_threshold=12, max_aspect_ratio_delta=0.15
    ):
        rows = self.db.conn().execute(
            "SELECT f.image_id, f.sha256, f.pixel_hash, f.pixel_width, "
            "f.pixel_height, f.pixel_mode, f.phash, f.dhash, f.algo_version, "
            "i.relative_path, v.anchor AS volume_anchor "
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

        # A cached fingerprint is not evidence that the file is still
        # unchanged. Re-hash every image participating in a candidate before
        # returning a hit. The probe is read-only: it resolves the path with
        # safe_join instead of image_file(), which would otherwise write
        # scan_status='missing' into the catalogue when the file vanished.
        # A vanished file or a hash mismatch only marks the image stale in
        # this response; the scan, fingerprint and confirmation jobs own the
        # persistent cleanup.
        by_id = {row["image_id"]: row for row in records}
        freshness = {}
        stale_ids = set()
        for pair in [*exact, *visual]:
            for iid in (pair.left_id, pair.right_id):
                if iid in freshness:
                    continue
                try:
                    source = safe_join(
                        Path(by_id[iid]["volume_anchor"]), by_id[iid]["relative_path"]
                    )
                    fresh = source.is_file() and fingerprints.verify_source_hash(
                        source, by_id[iid]["sha256"] or ""
                    )
                except (OSError, ServiceError):
                    fresh = False
                freshness[iid] = fresh
                if not fresh:
                    stale_ids.add(iid)

        # GET is read-only. Stale fingerprints are excluded from this
        # response, but they are removed only by the mutating operations that
        # own them: the scan job, the fingerprint job and the duplicate
        # confirmation job all mark analyses stale and drop the fingerprint
        # and membership rows. Repeated reads therefore cannot race a
        # background job or partially clean the catalogue.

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
        fingerprint_by_id = {row["image_id"]: row for row in records}
        visual_payload = []
        for pair in visual[:2000]:
            left_fp, right_fp = fingerprint_by_id[pair.left_id], fingerprint_by_id[pair.right_id]
            confirmation = self.db.conn().execute(
                "SELECT outcome,method,confidence,overlap_fraction,reason,checked_at "
                "FROM duplicate_confirmations WHERE left_image_id=? AND right_image_id=? "
                "AND stale=0 AND algorithm_version=? AND left_sha256=? AND right_sha256=?",
                (pair.left_id, pair.right_id, duplicate_confirmation.CONFIRMATION_VERSION,
                 left_fp["sha256"], right_fp["sha256"]),
            ).fetchone()
            visual_payload.append({
                "left_id": pair.left_id, "right_id": pair.right_id,
                "phash_distance": pair.phash_distance,
                "dhash_distance": pair.dhash_distance,
                "aspect_ratio_delta": pair.aspect_ratio_delta,
                "confirmed": bool(confirmation and confirmation["outcome"] == "confirmed"),
                "confirmation": dict(confirmation) if confirmation else None,
            })
        return {
            "indexed_images": len(records) - len(stale_ids),
            "stale_images": sorted(stale_ids),
            "exact_pairs": [
                {"left_id": p.left_id, "right_id": p.right_id, "kind": p.kind}
                for p in exact[:2000]
            ],
            "visual_candidates": visual_payload,
            "exact_truncated": exact_truncated,
            "visual_truncated": visual_truncated,
        }
    def list_images(self, **kw): return repo.list_images(self.db.conn(), **kw)

    def gallery_rank(self, **kw):
        """0-based position of an image in the list_images ordering; None if outside."""
        return repo.image_rank(self.db.conn(), **kw)

    def gallery_state(self):
        """Saved gallery state completed with defaults; safe on first run."""
        saved = repo.get_gallery_state(self.db.conn())
        state = _gallery_default_state()
        if isinstance(saved, dict):
            for key in state:
                if key in saved:
                    state[key] = saved[key]
        return state

    def save_gallery_state(self, payload):
        """Validate a partial or full state, merge it and persist; server stamps time."""
        if not isinstance(payload, dict):
            raise ServiceError("bad_request", "gallery state must be a JSON object")
        conn = self.db.conn()
        state = _validate_gallery_state(conn, payload, self.gallery_state())
        state["updated_at"] = utcnow()
        repo.set_gallery_state(conn, state)
        return state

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
            # A read request is not authoritative evidence for a catalog state
            # transition: removable/network volumes can disappear transiently.
            raise ServiceError("not_found", "file is currently unavailable")
        return p

    def thumb_file(self, iid) -> Path:
        row = self.get_image(iid)
        dst = image_loader.thumb_path(self.cfg, iid)
        if not dst.exists():
            if row["scan_status"] != "ok":
                raise ServiceError("not_found", "no thumbnail for corrupt/missing image")
            image_loader.make_thumbnail(self.image_file(iid), dst, self.cfg.thumb_size)
        return dst

    # --- C3d: Video Inspector (read-only API поверх каталога видео) ---

    def get_video(self, vid):
        row = repo.get_video(self.db.conn(), vid)
        if not row:
            raise ServiceError("not_found", "video not found")
        return row

    def list_videos(self, volume_id=None, prefix=None, page=1, page_size=60):
        """Список видео с флагом ``available`` (решение C3d E).

        Доступность — фактический ``is_file()`` оригинала при online-томе;
        ``index_status`` остаётся информационным статусом каталога и на
        доступность не влияет. Якорь тома в ответ не отдаётся.
        """
        data = repo.list_videos(self.db.conn(), volume_id=volume_id, prefix=prefix,
                                page=page, page_size=page_size)
        for item in data["items"]:
            item["available"] = self._video_available(item)
            item.pop("volume_anchor", None)
        return data

    def _video_available(self, row) -> bool:
        if row.get("volume_status") != "online":
            return False
        try:
            return safe_join(Path(row["volume_anchor"]), row["relative_path"]).is_file()
        except Exception:
            return False

    def video_file(self, vid) -> Path:
        """Путь оригинала видео по образцу image_file; Range обслуживает
        Starlette FileResponse (проверяется интеграционным тестом)."""
        row = self.get_video(vid)
        if row["volume_status"] != "online":
            raise ServiceError("offline", "volume is offline; file is indexed but not accessible")
        p = safe_join(Path(row["volume_anchor"]), row["relative_path"])
        if not p.is_file():
            # Фактический доступ — источник истины (решение C3d E): каталог
            # мог устареть в любую сторону; чтение состоянием не управляет.
            raise ServiceError("not_found", "file is currently unavailable")
        return p

    def video_poster_file(self, vid) -> Path:
        """Постер видео (C3c) по детерминированному пути.

        Отдаётся только при ``poster_status='ready'`` И физически
        существующем файле: при сбое генерации старый файл может
        сохраняться на диске, пока статус — 'failed'/'stale' (урок C3c);
        такой файл не выдаётся за актуальный.
        """
        row = self.get_video(vid)
        if row["poster_status"] != "ready":
            raise ServiceError("not_found", "poster is not available for this video")
        dst = video_poster.poster_path(self.cfg, vid)
        if not dst.is_file():
            raise ServiceError("not_found", "poster is not available for this video")
        return dst
