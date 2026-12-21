"""Image metadata extraction orchestrator (stage B).

Reads the file once, parses the container by signature, parses the WanGP
sidecar when present, normalizes per-source cores into the single
``image_metadata`` projection and persists everything through the A1
infrastructure (``attach_source`` inside one transaction, sources,
conflicts, projection). A failing source never aborts the image.

Re-runs use an UPDATE model, not a bulk delete (stage B review item 4):

* unchanged source content (same raw SHA-256) — the existing row is kept
  and refreshed (``source_status='ok'``, ``checked_at``);
* changed content with a successful parse — the row is replaced IN PLACE
  (``update_metadata_source_content``), so ids referenced by conflicts and
  the projection stay stable;
* changed content whose new parse FAILED — the previous valid record is
  kept and marked ``stale``, and the failed variant is appended under the
  next occurrence; the projection keeps the last valid values (the stale
  row is re-parsed from its stored bytes) until a successful replacement;
* sources that vanished (removed sidecar, re-encoded image without a
  segment) — the row is kept and marked ``missing``; history is never
  bulk-deleted. Exception: a stale row whose locator still has a current
  source that fails to parse stays ``stale`` and keeps feeding the
  projection (it is the last valid record of an existing source);
* re-encountering a known failed variant (same SHA) does NOT refresh its
  status to ``ok`` — the parse still failed (review round 3).

Because every step happens inside one transaction, a crash or exception
rolls the whole update back and the previous valid records survive intact.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from database import repository as repo

from . import generative, normalize, parsers, sidecar
from .store import MetadataStore, attach_source

PARSER_NAME = "imagevault.metadata.extract"
PARSER_VERSION = "b1"

log = logging.getLogger("imagevault.metadata.extract")

_AIGC_KEYWORD = "AIGC"


def _parse_entry(entry: dict, exif_out: dict, xmp_out: dict) -> dict:
    """Attach a normalized partial core to a raw source; never raises.

    Parsing uses ``entry['text']`` (the semantic content — decompressed for
    compressed chunks) when present, falling back to ``entry['raw']``.
    """
    stype = entry["source_type"]
    text = entry.get("text")
    if text is None:
        text = entry["raw"]
    try:
        if stype == "a1111":
            entry["core"] = generative.parse_a1111(text.decode("utf-8", "replace"))
        elif stype == "comfyui_prompt":
            entry["core"] = generative.parse_comfy_prompt(text)
        elif stype == "sidecar_wangp":
            entry["core"] = generative.parse_wangp(generative.loads_capped(text))
        elif stype == "other" and entry["locator"].endswith(_AIGC_KEYWORD):
            entry["core"] = generative.parse_aigc(text)
        elif stype == "exif":
            fields = parsers.exif_fields(parsers.load_exif(text))
            exif_out.update(fields)
            core: dict = {}
            if fields.get("software"):
                core["exif_software"] = fields["software"]
            if fields.get("artist") and fields["artist"].strip().lower() == "ai":
                core["origin_marker"] = "ai"
            entry["core"] = core
        elif stype == "xmp":
            xmp_out.update(normalize.xmp_fields(text))
            entry["core"] = {}
        else:
            entry["core"] = {}
    except Exception as exc:  # isolated per source
        log.debug("source %s parse failed: %s", entry["locator"], exc)
        entry["parse_status"] = "failed"
        entry["core"] = {}
    if entry["parse_status"] == "ok" and not entry["core"] and stype in (
            "a1111", "comfyui_prompt"):
        # parsed but nothing recognized: keep raw, mark partial
        entry["parse_status"] = "partial"
    return entry


def extract_for_image(db, cfg, image_path: Path, image_id: str) -> dict:
    stats = {"sources": 0, "failed": 0, "stale": 0, "missing": 0,
             "conflicts": 0}
    data = image_path.read_bytes()
    try:
        kind, container_sources = parsers.parse_container(data)
    except parsers.ParseError as exc:
        log.warning("metadata: unsupported container %s: %s", image_path, exc)
        return stats

    entries = [dict(src) for src in container_sources]
    exif_out: dict = {}
    xmp_out: dict = {}
    for entry in entries:
        _parse_entry(entry, exif_out, xmp_out)

    # WanGP sidecar association. One JSON may serve several images: when
    # several media files share the stem the sidecar is attached to all of
    # them as a shared source (stage B review item 8); its hash is not an
    # image identity.
    sidecar_path, status = sidecar.find_sidecar(image_path)
    if sidecar_path is not None and status == "present":
        obj, read_status = sidecar.read_sidecar(sidecar_path)
        if read_status == "ok":
            entry = {
                "source_type": "sidecar_wangp", "source_origin": "sidecar",
                "locator": sidecar_path.name, "occurrence": 0,
                "raw": sidecar_path.read_bytes(),
                "parse_status": "ok",
            }
            entry["core"] = generative.parse_wangp(obj)
            entries.append(entry)
        elif read_status == "failed":
            # broken JSON: raw bytes preserved, parse failed, image not blocked
            try:
                raw = sidecar_path.read_bytes()
            except OSError:
                raw = b""
            entries.append({
                "source_type": "sidecar_wangp", "source_origin": "sidecar",
                "locator": sidecar_path.name, "occurrence": 0,
                "raw": raw, "parse_status": "failed", "core": {},
            })
        # "unknown" JSON stays a plain file: no source, no card.

    store = MetadataStore(cfg.data_dir)
    with db.tx() as conn:
        existing = repo.list_metadata_sources(conn, "image", image_id)
        by_key = {(r["source_type"], r["locator"], r["occurrence"]): r
                  for r in existing}
        seen_keys: set = set()
        stale_rows: list = []
        ids: list[str] = []
        per_source: list[dict] = []

        for entry in entries:
            stype, loc = entry["source_type"], entry["locator"]
            sha = hashlib.sha256(entry["raw"]).hexdigest()
            # A failed parse is recorded as source_status='failed' too, not
            # the schema default 'ok' (review round 3).
            sstatus = ("failed" if entry["parse_status"] == "failed"
                       else "ok")
            # The exact same content may already be stored under this
            # locator at another occurrence (e.g. a previously appended
            # failed variant): reuse that row instead of appending again.
            twin = next((r for r in existing
                         if r["source_type"] == stype and r["locator"] == loc
                         and r["raw_sha256"] == sha), None)
            key = (stype, loc, entry["occurrence"])
            ex = by_key.get(key)
            if twin is not None:
                # Known content already stored under this locator. A failed
                # variant keeps its failed status: refreshing it to "ok"
                # would pretend the parse succeeded (review round 3).
                if entry["parse_status"] != "failed":
                    repo.set_metadata_source_status(conn, "image",
                                                    twin["id"], "ok")
                seen_keys.add((stype, loc, twin["occurrence"]))
                ids.append(twin["id"])
                per_source.append({"source_type": stype, "locator": loc,
                                   "occurrence": twin["occurrence"],
                                   "source_id": twin["id"],
                                   "core": entry.get("core") or {}})
            elif ex is not None and ex["raw_sha256"] == sha:
                # unchanged content: keep the row, refresh it.
                repo.set_metadata_source_status(conn, "image", ex["id"], "ok")
                seen_keys.add(key)
                ids.append(ex["id"])
                per_source.append({"source_type": stype, "locator": loc,
                                   "occurrence": ex["occurrence"],
                                   "source_id": ex["id"],
                                   "core": entry.get("core") or {}})
            elif (ex is not None
                  and ex["parse_status"] in ("ok", "partial", "limit_exceeded")
                  and entry["parse_status"] == "failed"):
                # content changed but the new parse failed: keep the old
                # valid record (stale), append the failed variant under the
                # next occurrence (review item 4).
                repo.set_metadata_source_status(conn, "image", ex["id"],
                                                "stale")
                stale_rows.append(ex)
                seen_keys.add(key)
                stats["stale"] += 1
                new_occ = max(o for (t, l, o) in by_key
                              if t == stype and l == loc) + 1
                attach_source(
                    conn, store, "image", image_id, entry["raw"],
                    source_type=stype, source_origin=entry["source_origin"],
                    locator=loc, occurrence=new_occ,
                    parser_name=PARSER_NAME, parser_version=PARSER_VERSION,
                    parse_status="failed", source_status="failed")
            elif ex is not None:
                # content changed, new parse succeeded: replace in place.
                size, sha2, inline, blob = store.store(conn, entry["raw"])
                repo.update_metadata_source_content(
                    conn, "image", ex["id"], size, sha2, inline, blob,
                    entry["parse_status"], PARSER_NAME, PARSER_VERSION,
                    source_status=sstatus)
                seen_keys.add(key)
                ids.append(ex["id"])
                per_source.append({"source_type": stype, "locator": loc,
                                   "occurrence": ex["occurrence"],
                                   "source_id": ex["id"],
                                   "core": entry.get("core") or {}})
            else:
                sid = attach_source(
                    conn, store, "image", image_id, entry["raw"],
                    source_type=stype, source_origin=entry["source_origin"],
                    locator=loc, occurrence=entry["occurrence"],
                    parser_name=PARSER_NAME, parser_version=PARSER_VERSION,
                    parse_status=entry["parse_status"], source_status=sstatus)
                seen_keys.add(key)
                ids.append(sid)
                per_source.append({"source_type": stype, "locator": loc,
                                   "occurrence": entry["occurrence"],
                                   "source_id": sid,
                                   "core": entry.get("core") or {}})

        # Sources that vanished (removed sidecar, re-encoded image without
        # a segment): keep the row, mark it missing — history is preserved.
        # Exception: a stale row whose locator still has a CURRENT source
        # that fails to parse is the last valid record of that source — it
        # stays stale and keeps feeding the projection instead of being
        # demoted to missing (review round 3: re-processing a known broken
        # sidecar must not lose the previously stored prompt).
        current_locators = {(e["source_type"], e["locator"]) for e in entries}
        for r in existing:
            key = (r["source_type"], r["locator"], r["occurrence"])
            if key in seen_keys:
                continue
            if (r["source_status"] == "stale"
                    and (r["source_type"], r["locator"]) in current_locators):
                stale_rows.append(r)
                continue
            repo.set_metadata_source_status(conn, "image", r["id"],
                                            "missing")
            stats["missing"] += 1

        # Stale rows: re-parse their stored bytes so the projection keeps
        # the last valid values until a successful replacement.
        for r in stale_rows:
            raw = (bytes(r["raw_inline"]) if r["raw_inline"] is not None
                   else store.load(None, r["blob_sha256"]))
            pseudo = {"source_type": r["source_type"], "locator": r["locator"],
                      "raw": raw, "parse_status": "ok"}
            _parse_entry(pseudo, exif_out, xmp_out)
            per_source.append({"source_type": r["source_type"],
                               "locator": r["locator"],
                               "occurrence": r["occurrence"],
                               "source_id": r["id"],
                               "core": pseudo.get("core") or {}})

        stats["sources"] = len(ids)
        stats["failed"] = sum(1 for e in entries
                              if e["parse_status"] == "failed")

        # Conflicts are derived from the current source set: recompute.
        repo.delete_metadata_conflicts(conn, "image", image_id)
        core, field_sources, conflicts = normalize.merge_cores(per_source)

        st = image_path.stat()
        dates = normalize.compute_dates(exif_out, xmp_out, st, core)

        for conflict in conflicts:
            a, b = conflict["a_id"], conflict["b_id"]
            if a > b:
                a, b = b, a
            repo.insert_metadata_conflict(conn, "image", {
                "image_id": image_id, "field_name": conflict["field_name"],
                "source_a_id": a, "source_b_id": b,
                "values_json": normalize.dumps_json(conflict["values"])})
        stats["conflicts"] = len(conflicts)

        row = {"image_id": image_id}
        for field in ("prompt", "negative_prompt", "seed_text", "seed_int",
                      "steps", "cfg_scale", "resolution_width",
                      "resolution_height", "model", "model_provider",
                      "generator_application", "exif_software",
                      "origin_marker", "settings_version", "batch_size"):
            row[field] = core.get(field)
        row["loras_json"] = normalize.dumps_json(core.get("loras"))
        row["extra_json"] = normalize.dumps_json(core.get("extra"))
        row.update(dates)
        row["field_sources_json"] = normalize.dumps_json(field_sources)
        row["parser_name"] = PARSER_NAME
        row["parser_version"] = PARSER_VERSION
        repo.upsert_image_metadata(conn, row)
    return stats


def sidecar_state_changed(db, image_path: Path, image_id: str) -> bool:
    """True when the sidecar changed or vanished relative to the stored
    sidecar sources, or a plain JSON became a recognized WanGP structure.

    Used by the scanner for images whose own bytes did not change: the
    sidecar may change independently (matrix §7 — its re-index key is its
    own content, not the media mtime). Comparison is by content SHA-256,
    which is exact and needs no extra schema.

    The current SHA is compared against the CURRENT state of the source,
    not the whole history (review round 4): only an ``ok`` record means
    the stored metadata matches the file. A match with a stale/failed/
    missing record is a return to a previously known version — re-extract
    only when the file is again a recognized WanGP structure.

    A change is also reported only while re-extraction would still DO
    something (review round 5): once a vanished sidecar's rows are all
    ``missing``, or an unknown/broken JSON has already retired the old
    record, the scanner stops reworking the unchanged image instead of
    re-extracting on every scan.
    """
    conn = db.conn()
    rows = [r for r in repo.list_metadata_sources(conn, "image", image_id)
            if r["source_origin"] == "sidecar"]
    sc_path = image_path.with_suffix(".json")
    if not sc_path.is_file():
        # The sidecar is gone. Report a change only while a live record
        # still needs retiring; once every sidecar row is missing the
        # absence is recorded and the scanner must stop reworking.
        return any(r["source_status"] != "missing" for r in rows)
    try:
        file_sha = hashlib.sha256(sc_path.read_bytes()).hexdigest()
    except OSError:
        # The file exists but cannot be read: its content is unknowable, so
        # re-extraction could learn nothing new. Keep the recorded state
        # instead of reworking on every scan.
        return False
    if rows:
        if any(r["raw_sha256"] == file_sha and r["source_status"] == "ok"
               for r in rows):
            return False
        if any(r["raw_sha256"] == file_sha for r in rows):
            # Return to a known historical version: it matters only if the
            # file is again a recognized WanGP structure.
            _obj, read_status = sidecar.read_sidecar(sc_path)
            return read_status == "ok"
        # Brand-new content that matches no stored record.
        _obj, read_status = sidecar.read_sidecar(sc_path)
        if read_status == "ok":
            return True
        # Unknown or broken JSON stays a plain file (nothing to attach).
        # Report a change only while a live sidecar record still needs
        # retiring; once it is missing, stop reworking.
        return any(r["source_status"] != "missing" for r in rows)
    # No stored sidecar source yet: only a transition into a recognized
    # WanGP structure matters; unknown or broken JSON stays a plain file.
    _obj, read_status = sidecar.read_sidecar(sc_path)
    return read_status == "ok"
