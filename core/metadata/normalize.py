"""Normalization merge for image metadata sources (stage B).

Merges per-source partial cores into the single normalized projection row
(``image_metadata`` columns), keeping per-field provenance
(``field_sources_json``) and recording conflicts between sources that
disagree on the same field (``image_metadata_conflicts``).

Display priority for generative fields (owner decision, matrix §5/§10):
sidecar_wangp > comfyui_prompt > a1111 > other. Sources are never merged
silently: conflicting values are recorded, the winner is only a display
choice.

Dates follow the owner-approved ``sort_date`` priority (stage B review):
``generated_at -> captured_at -> filesystem_created_at -> modified_at``;
when every candidate is absent, ``sort_date`` is NULL. The file mtime is
NOT a silent fallback (it would disagree with the approved rule). POSIX
ctime is NOT a creation time.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from .limits import MAX_XMP_BYTES

# Lower value wins for display.
_PRIORITY = {"sidecar_wangp": 0, "comfyui_prompt": 1, "a1111": 2, "other": 3}

# Projection fields that may conflict between sources.
_CONFLICT_FIELDS = ("prompt", "negative_prompt", "seed_int", "steps",
                    "cfg_scale", "model", "generator_application")


def _priority(source_type: str) -> int:
    return _PRIORITY.get(source_type, 4)


def _source_key(src: dict) -> str:
    """Unique identity of a source inside a conflict's ``values`` map.

    The locator alone is NOT unique: repeated segments share it (e.g. two
    ``APP1:Exif`` or two ``tEXt:parameters`` chunks with different
    occurrences), and keying by locator would let one value overwrite the
    other. Review round 3, second finding.
    """
    return f"{src['locator']}#{src.get('occurrence', 0)}"


def merge_cores(per_source: list[dict]) -> tuple[dict, dict, list[dict]]:
    """Return (core, field_sources, conflicts).

    ``per_source`` entries: {"source_type", "locator", "occurrence",
    "source_id", "core"}.
    ``conflicts`` entries: {"field_name", "a": locator, "b": locator,
    "values": {"<locator>#<occurrence>": value}} for fields where sources
    disagree; the occurrence suffix keeps repeated-segment values from
    overwriting each other.
    """
    ordered = sorted(per_source, key=lambda s: _priority(s["source_type"]))
    core: dict = {}
    field_sources: dict = {}
    by_field: dict = {}
    for src in ordered:
        for field, value in src["core"].items():
            if field in ("extra", "sampler", "alt_prompt", "loras",
                         "loras_text", "models_all"):
                continue
            if value is None:
                continue
            by_field.setdefault(field, []).append((src, value))
    for field, entries in by_field.items():
        winner_src, winner_value = entries[0]
        core[field] = winner_value
        field_sources[field] = winner_src["locator"]
    # loras/loras_text/sampler/alt_prompt/models_all: first source
    # providing them wins.
    for field in ("loras", "loras_text", "sampler", "alt_prompt",
                  "models_all"):
        for src in ordered:
            if src["core"].get(field) is not None:
                core[field] = src["core"][field]
                field_sources[field] = src["locator"]
                break

    # extra: merge unknown keys from all generative sources; first writer
    # wins per key, later values kept under the key.
    extra: dict = {}
    extra_by_key: dict = {}
    for src in ordered:
        for key, value in (src["core"].get("extra") or {}).items():
            extra_by_key.setdefault(key, []).append((src, value))
            extra.setdefault(key, value)
    if extra:
        core["extra"] = extra

    # Normalized generative fields without a dedicated projection column
    # are folded into ``extra`` (after the merge, so they are not
    # overwritten) and survive into ``extra_json`` instead of being
    # computed and dropped (stage B review, additional notes).
    for field in ("sampler", "alt_prompt", "loras_text", "models_all"):
        if core.get(field) is not None:
            core.setdefault("extra", {})[field] = core[field]

    conflicts: list[dict] = []
    for field in _CONFLICT_FIELDS:
        entries = by_field.get(field) or []
        distinct = []
        for src, value in entries:
            if not any(value == v for _, v in distinct):
                distinct.append((src, value))
        for i in range(len(distinct)):
            for j in range(i + 1, len(distinct)):
                conflicts.append({
                    "field_name": field,
                    "a": distinct[i][0]["locator"],
                    "b": distinct[j][0]["locator"],
                    "a_id": distinct[i][0]["source_id"],
                    "b_id": distinct[j][0]["source_id"],
                    "values": {_source_key(distinct[i][0]): distinct[i][1],
                               _source_key(distinct[j][0]): distinct[j][1]},
                })
    # Differing values of the same unknown (extra) key are recorded as
    # conflicts too — first-wins is a display choice, never silent loss.
    for key, entries in extra_by_key.items():
        distinct = []
        for src, value in entries:
            if not any(value == v for _, v in distinct):
                distinct.append((src, value))
        if len(distinct) > 1:
            for i in range(len(distinct)):
                for j in range(i + 1, len(distinct)):
                    conflicts.append({
                        "field_name": f"extra.{key}",
                        "a": distinct[i][0]["locator"],
                        "b": distinct[j][0]["locator"],
                        "a_id": distinct[i][0]["source_id"],
                        "b_id": distinct[j][0]["source_id"],
                        "values": {_source_key(distinct[i][0]): distinct[i][1],
                                   _source_key(distinct[j][0]): distinct[j][1]},
                    })
    return core, field_sources, conflicts


def _parse_exif_datetime(text: str, offset: str | None) -> str | None:
    try:
        dt = datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    if offset:
        try:
            sign = 1 if offset[0] == "+" else -1
            hours, minutes = offset[1:].split(":")
            from datetime import timedelta
            dt = dt.replace(tzinfo=timezone(
                timedelta(seconds=sign * (int(hours) * 60 + int(minutes)) * 60)))
        except (ValueError, IndexError):
            pass
    return dt.isoformat()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def compute_dates(exif_fields: dict, xmp_fields: dict, stat,
                  merged_core: dict) -> dict:
    """Captured/modified/generated/sort dates with explicit provenance.

    ``merged_core`` is the merged normalized core: its ``generated_at``
    (from whichever source provides it — typically the WanGP sidecar, or a
    stale sidecar re-parsed during an update) feeds the sort_date chain.
    """
    dates: dict = {}
    if exif_fields.get("datetime_original"):
        captured = _parse_exif_datetime(exif_fields["datetime_original"],
                                        exif_fields.get("datetime_offset"))
        if captured:
            dates["captured_at"] = captured
    modified = xmp_fields.get("modify_date") or xmp_fields.get("create_date")
    if modified:
        dates["modified_at"] = modified
    if merged_core.get("generated_at"):
        dates["generated_at"] = merged_core["generated_at"]

    # filesystem creation: Windows st_ctime ~ creation; POSIX st_birthtime
    # when the platform provides it; st_ctime on POSIX is NOT creation.
    fs_created = None
    time_kind = None
    try:
        if os.name == "nt":
            fs_created = _iso(stat.st_ctime)
            time_kind = "creation"
        else:
            birth = getattr(stat, "st_birthtime", None)
            if birth is not None:
                fs_created = _iso(birth)
                time_kind = "creation"
    except OSError:
        pass
    if fs_created:
        dates["filesystem_created_at"] = fs_created
        dates["filesystem_time_kind"] = time_kind

    # sort_date: owner-approved priority (stage B review), explicitly
    # tagged. mtime is NOT a fallback: when every candidate is absent the
    # sort date stays NULL instead of pretending to be a capture/generation
    # date.
    for field, tag in (("generated_at", "generated"),
                       ("captured_at", "exif_datetime_original"),
                       ("filesystem_created_at", "fs_creation"),
                       ("modified_at", "xmp")):
        if dates.get(field):
            dates["sort_date"] = dates[field]
            dates["sort_date_source"] = tag
            break
    else:
        dates["sort_date"] = None
        dates["sort_date_source"] = None
    return dates


def xmp_fields(raw: bytes) -> dict:
    """Parse the XMP packet with defusedxml; never raises."""
    from defusedxml import ElementTree as DET
    out: dict = {}
    if not raw or len(raw) > MAX_XMP_BYTES:
        return out
    try:
        root = DET.fromstring(raw)
    except Exception:
        return out
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        local = tag.rsplit("}", 1)[-1]
        for attr_key, attr_val in el.attrib.items():
            attr_local = attr_key.rsplit("}", 1)[-1]
            if attr_local == "CreateDate" and "create_date" not in out:
                out["create_date"] = str(attr_val)
            elif attr_local == "ModifyDate" and "modify_date" not in out:
                out["modify_date"] = str(attr_val)
        if el.text and local in ("CreateDate", "ModifyDate"):
            if local == "CreateDate" and "create_date" not in out:
                out["create_date"] = str(el.text).strip()
            if local == "ModifyDate" and "modify_date" not in out:
                out["modify_date"] = str(el.text).strip()
    return out


def dumps_json(obj) -> str | None:
    if obj is None:
        return None
    return json.dumps(obj, ensure_ascii=False)
