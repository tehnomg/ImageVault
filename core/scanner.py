from __future__ import annotations
import json, logging, os, uuid
from pathlib import Path
from database import repository as repo
from database.db import utcnow
from . import image_loader
from .errors import ServiceError
from .metadata import extract as metadata_extract
from .paths import safe_join, path_key

log = logging.getLogger("imagevault.scanner")
DEFAULT_EXCLUDE = {"$recycle.bin", "system volume information", ".imagevault_quarantine",
                   "__pycache__", "node_modules", ".git"}
# C3a: supported video containers for discovery/registration only (no probe, no posters).
# `.3gp` is intentionally NOT part of the first version.
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi"}
REPARSE, HIDDEN = 0x400, 0x2

def _under(key: str, prefix_key: str) -> bool:
    return key == prefix_key or key.startswith(prefix_key + "/")


def _canonical(path) -> str:
    """Resolve links and normalize paths identically on both sides of a boundary check."""
    return os.path.normcase(os.path.realpath(path))


def _is_within(target: str, base: str) -> bool:
    """Return whether canonical target is base itself or a descendant of base."""
    try:
        return os.path.commonpath([target, base]) == base
    except ValueError:
        # Different Windows drives (or incompatible path roots) are outside.
        return False

def scan_root(db, cfg, volume: dict, root: dict, ctx) -> dict:
    conn = db.conn()
    anchor = Path(volume["anchor"])
    prefix = root["relative_path"] or ""
    root_abs = anchor if not prefix else safe_join(anchor, prefix)
    if not root_abs.is_dir():
        raise ServiceError("not_found", f"root directory missing: {root_abs}")

    def rel_of(p) -> str:
        return os.path.relpath(p, anchor).replace(os.sep, "/")

    excl = (DEFAULT_EXCLUDE | {n.lower() for n in cfg.extra_exclude_dirs}
            | {n.lower() for n in json.loads(root["exclusions_json"] or "[]")})
    data_norm = os.path.normcase(str(cfg.data_dir.resolve()))
    # The security boundary is the registered root, not the physical volume anchor.
    root_real = _canonical(root_abs)
    stats = {"files": 0, "new": 0, "changed": 0, "corrupt": 0, "missing": 0,
             "videos": 0, "videos_new": 0, "videos_changed": 0, "videos_missing": 0,
             "skipped_by_reason": {}, "aliases_created": 0,
             "protected_by_skipped_path": 0, "protected_by_alias": 0}
    seen: set[str] = set()
    walk_errors: list[str] = []
    # (relative path, skip reason). Reason decides whether an alias is allowed.
    skipped_dirs: list[tuple[str, str]] = []
    # Silent service-directory exclusions still protect prior catalog rows from
    # the missing-file pass, but never appear in skip statistics or logs.
    silent_skipped_dirs: list[str] = []
    # Directories whose contents were fully enumerated in this pass.
    walked_dirs: set[str] = set()
    st0 = root_abs.stat()
    visited = {(st0.st_dev, st0.st_ino)}
    stack = [root_abs]
    follow = cfg.follow_symlinks
    while stack:
        ctx.checkpoint()  # отмена прерывает скан ДО фазы missing
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError as e:
            walk_errors.append(rel_of(d))
            log.warning("cannot list %s: %s", d, e)
            continue
        walked_dirs.add(path_key(rel_of(d)))
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as e:
                walk_errors.append(rel_of(entry.path))
                log.warning("cannot stat %s: %s", entry.path, e)
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            is_reparse = bool(attrs & REPARSE)
            is_symlink = entry.is_symlink()
            is_link = is_reparse or is_symlink
            if is_link and not follow:
                # Preserve prior catalog rows for both directory and file links.
                skipped_dirs.append((rel_of(entry.path), "symlink"))
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=follow)
                is_file = entry.is_file(follow_symlinks=follow)
                # DirEntry.stat() does not provide usable st_dev/st_ino on Windows.
                # Fetch a real stat for directories there so the cycle guard works
                # across multiple sibling directories, not just for the first one.
                st_eff = os.stat(entry.path) if (is_link or (os.name == "nt" and is_dir)) else st
            except FileNotFoundError:
                skipped_dirs.append((rel_of(entry.path), "broken_link"))
                continue
            except OSError as e:
                walk_errors.append(rel_of(entry.path))
                log.warning("cannot access %s: %s", entry.path, e)
                continue

            if is_link and follow:
                rel_link = rel_of(entry.path)
                try:
                    target_real = _canonical(entry.path)
                except (OSError, ValueError) as e:
                    skipped_dirs.append((rel_link, "broken_link"))
                    log.warning("cannot resolve link %s: %s; skipped", entry.path, e)
                    continue
                if not _is_within(target_real, root_real):
                    skipped_dirs.append((rel_link, "outside_root"))
                    log.warning("link escapes registered root, skipped: %s -> %s",
                                entry.path, target_real)
                    continue
            if is_dir:
                name = entry.name
                rel_d = rel_of(entry.path)
                # ImageVault thumbnail stores can live inside any library folder,
                # on any volume, and are always named `thumbnails`. Ignore them
                # silently: no skip stats/logs, but preserve existing rows from
                # the missing-file pass in case this folder was indexed earlier.
                if name.casefold() == "thumbnails":
                    silent_skipped_dirs.append(rel_d)
                    continue
                # Same skip conditions as before; only the recorded reason differs.
                # data_dir and exclusions outrank the dot-name so `.git`, `.cache`
                # or a dot-named data dir can never be treated as a hidden rename.
                if os.path.normcase(os.path.realpath(entry.path)) == data_norm:
                    skipped_dirs.append((rel_d, "data_dir"))
                    continue
                if name.lower() in excl:
                    skipped_dirs.append((rel_d, "excluded"))
                    continue
                if name.startswith("."):
                    # A dot-named link is a link, not a renamed directory.
                    skipped_dirs.append((rel_d, "symlink" if is_link else "dot_name"))
                    continue
                if cfg.skip_hidden and attrs & HIDDEN:
                    skipped_dirs.append((rel_d, "windows_hidden"))
                    continue
                if follow:
                    key = (st_eff.st_dev, st_eff.st_ino)
                    if key in visited:
                        skipped_dirs.append((rel_d, "cycle"))
                        continue
                    visited.add(key)
                stack.append(Path(entry.path))
            elif is_file:
                ext = os.path.splitext(entry.name)[1].lower()
                if ext in VIDEO_EXTS:
                    rel = rel_of(entry.path)
                    seen.add(path_key(rel))
                    stats["videos"] += 1
                    try:
                        _process_video_file(db, cfg, volume, rel, entry, st_eff, stats)
                    except Exception:
                        log.exception("failed to process %s", entry.path)
                    continue
                if ext not in image_loader.IMAGE_EXTS:
                    continue
                rel = rel_of(entry.path)
                seen.add(path_key(rel))
                try:
                    _process_file(db, cfg, volume, rel, entry, st_eff, stats)
                except Exception:
                    log.exception("failed to process %s", entry.path)
                stats["files"] += 1
                if stats["files"] % 100 == 0:
                    ctx.progress(None, f"{stats['files']} файлов: +{stats['new']} новых, "
                                       f"~{stats['changed']} изменено")
    for _, reason in skipped_dirs:
        stats["skipped_by_reason"][reason] = stats["skipped_by_reason"].get(reason, 0) + 1
    if walk_errors:
        stats["missing_check"] = "skipped_incomplete_walk"
        log.warning("missing-check skipped: %d access errors under root %s",
                    len(walk_errors), root_abs)
    else:
        exact_keys = [path_key(p) for p in silent_skipped_dirs]
        alias_keys = []
        for skipped, reason in skipped_dirs:
            # Exact skipped paths keep protecting their subtree for every reason.
            exact_keys.append(path_key(skipped))

            # A plain directory may have been renamed to a hidden name.
            # `dot_name` is assigned only inside the is_dir branch, so it already
            # excludes files, links, exclusions, data_dir, hidden attr and cycles.
            if reason != "dot_name":
                continue
            parts = skipped.rsplit("/", 1)
            name = parts[-1]
            if not (name.startswith(".") and len(name) > 1):
                continue
            alias = (parts[0] + "/" if len(parts) == 2 else "") + name[1:]
            # If the visible counterpart was enumerated in this pass, the rename
            # hypothesis is disproved: its own rows must be judged normally.
            if path_key(alias) in walked_dirs:
                continue
            alias_keys.append(path_key(alias))
            stats["aliases_created"] += 1
        pkey = path_key(prefix)
        missing_ids = []
        for row in repo.images_under_root(conn, volume["id"]):
            k = path_key(row["relative_path"])
            if prefix and not _under(k, pkey):
                continue
            if k in seen:
                continue
            if any(_under(k, s) for s in exact_keys):
                stats["protected_by_skipped_path"] += 1
                continue
            if any(_under(k, s) for s in alias_keys):
                stats["protected_by_alias"] += 1
                continue
            missing_ids.append(row["id"])
        if missing_ids:
            # One transaction avoids an autocommit/fsync for every missing image.
            with db.tx():
                stats["missing"] = repo.mark_images_missing(conn, missing_ids)
        # Video rows follow the exact same protection rules as images: they are
        # only judged after a complete walk, and skipped directories (plus their
        # dot-name rename aliases) keep protecting prior video rows.
        video_missing_ids = []
        for row in repo.videos_under_root(conn, volume["id"]):
            k = path_key(row["relative_path"])
            if prefix and not _under(k, pkey):
                continue
            if k in seen:
                continue
            if any(_under(k, s) for s in exact_keys):
                continue
            if any(_under(k, s) for s in alias_keys):
                continue
            video_missing_ids.append(row["id"])
        if video_missing_ids:
            with db.tx():
                stats["videos_missing"] = repo.mark_videos_missing(conn, video_missing_ids)
        stats["missing_check"] = "complete"
    ctx.progress(1.0, f"готово: {stats}")
    return stats

def _process_file(db, cfg, volume, rel, entry, st, stats):
    conn = db.conn()
    existing = repo.get_image_by_path(conn, volume["id"], rel)
    if (existing and existing["scan_status"] == "ok"
            and existing["file_size"] == st.st_size
            and existing["mtime_ns"] == st.st_mtime_ns):
        # Unchanged image bytes, but the sidecar may have changed or
        # vanished independently (matrix §7: its re-index key is its own
        # content, not the media mtime). Re-extract only when the sidecar
        # state actually differs from what is stored. Isolated: a failure
        # here must never fail the scan.
        try:
            if metadata_extract.sidecar_state_changed(
                    db, Path(entry.path), existing["id"]):
                res = metadata_extract.extract_for_image(
                    db, cfg, Path(entry.path), existing["id"])
                stats["metadata_sources"] = \
                    stats.get("metadata_sources", 0) + res["sources"]
        except Exception:
            log.exception("metadata sidecar re-extraction failed for %s", rel)
        return
    meta, error = image_loader.read_metadata(Path(entry.path))
    common = {"file_size": st.st_size, "mtime_ns": st.st_mtime_ns,
              "scanned_at": utcnow(), "scan_status": "ok" if meta else "corrupt",
              **(meta or {})}
    if existing:
        iid = existing["id"]
        changed = (existing["file_size"] != st.st_size
                   or existing["mtime_ns"] != st.st_mtime_ns)
        repo.update_image(conn, iid, **common)
        thumb = image_loader.thumb_path(cfg, iid)
        if changed:
            with db.tx():
                repo.delete_fingerprints(conn, iid)
                repo.mark_analyses_stale(conn, iid)
            thumb.unlink(missing_ok=True)
            stats["changed"] += 1
        if meta and (changed or not thumb.exists()):
            repo.create_job(conn, "thumbnail", {"image_id": iid})
    else:
        iid = repo.insert_image(conn, {
            "id": uuid.uuid4().hex, "volume_id": volume["id"], "relative_path": rel,
            "filename": os.path.basename(rel), "extension": os.path.splitext(rel)[1].lower(),
            **common})
        stats["new"] += 1
        if meta:
            repo.create_job(conn, "thumbnail", {"image_id": iid})
    if not meta:
        stats["corrupt"] += 1
        log.warning("corrupt image %s: %s", rel, error)
    # Stage B: extract image metadata for new or changed images. Isolated:
    # an extraction failure must never fail the scan itself. Unchanged
    # images keep their previous sources (re-extraction is idempotent but
    # only needed when the file actually changed).
    if meta and (existing is None or changed):
        try:
            res = metadata_extract.extract_for_image(
                db, cfg, Path(entry.path), iid)
            stats["metadata_sources"] = \
                stats.get("metadata_sources", 0) + res["sources"]
        except Exception:
            log.exception("metadata extraction failed for %s", rel)

def _process_video_file(db, cfg, volume, rel, entry, st, stats):
    """Register or update one video file in `videos` (C3a: discovery only).

    Discovery never runs ffprobe and never creates posters (C3b/C3c). An
    unchanged file only refreshes `scanned_at` and keeps every processing
    status untouched. A changed file — or a previously missing one that has
    reappeared — is requeued for indexing: index_status and ffprobe_status
    become 'pending', poster_status becomes 'stale'.
    """
    conn = db.conn()
    existing = repo.get_video_by_path(conn, volume["id"], rel)
    if (existing and existing["index_status"] != "missing"
            and existing["file_size"] == st.st_size
            and existing["mtime_ns"] == st.st_mtime_ns):
        repo.update_video(conn, existing["id"], scanned_at=utcnow())
        return
    if existing is None:
        repo.insert_video(conn, {
            "id": uuid.uuid4().hex, "volume_id": volume["id"], "relative_path": rel,
            "filename": os.path.basename(rel),
            "extension": os.path.splitext(rel)[1].lower(),
            "file_size": st.st_size, "mtime_ns": st.st_mtime_ns,
            "scanned_at": utcnow()})
        stats["videos_new"] += 1
        return
    repo.update_video(conn, existing["id"],
                      file_size=st.st_size, mtime_ns=st.st_mtime_ns,
                      scanned_at=utcnow(),
                      index_status="pending", ffprobe_status="pending",
                      poster_status="stale")
    stats["videos_changed"] += 1
