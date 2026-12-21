"""Generative-format parsers (stage B): A1111, ComfyUI, WanGP, AIGC.

Every parser returns a *partial* normalized core (only the fields the
source actually provides) plus ``extra`` for unknown keys — unknown fields
are never dropped, they ride along in the raw source and in ``extra``.
JSON is parsed with a depth cap (``limits.MAX_JSON_DEPTH``); strings that
look like JSON (prompt-as-JSON, comment-as-JSON) get at most one nested
decode attempt. No arbitrary code is ever executed from workflows.
"""

from __future__ import annotations

import json
import re

from .limits import MAX_JSON_DEPTH


class JsonLimitError(ValueError):
    """Nested JSON exceeded the depth cap."""


def json_depth(obj) -> int:
    """Iterative depth measurement (no recursion limit games)."""
    depth = 0
    stack = [(obj, 1)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, dict):
            depth = max(depth, level)
            stack.extend((v, level + 1) for v in node.values())
        elif isinstance(node, list):
            depth = max(depth, level)
            stack.extend((v, level + 1) for v in node)
    return depth


def loads_capped(raw: bytes | str) -> object:
    """json.loads with a depth cap; raises JsonLimitError when exceeded."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    obj = json.loads(text)
    if json_depth(obj) > MAX_JSON_DEPTH:
        raise JsonLimitError(f"nested JSON deeper than {MAX_JSON_DEPTH}")
    return obj


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return None


def _as_float(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _as_text(value):
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


# --- A1111 ------------------------------------------------------------------

def parse_a1111(text: str) -> dict:
    """Parse the A1111 ``parameters`` layout into a partial core."""
    core: dict = {}
    params_m = re.search(r"(?:^|\n)(Steps:.*)", text)
    neg_m = re.search(r"Negative prompt:", text)
    pre = text[: neg_m.start()] if neg_m else (
        text[: params_m.start()] if params_m else text)
    prompt = pre.strip()
    if prompt:
        core["prompt"] = prompt
    if neg_m:
        start = neg_m.end()
        end = params_m.start() if params_m and params_m.start() > start else len(text)
        negative = text[start:end].strip()
        if negative:
            core["negative_prompt"] = negative
    if params_m:
        line = params_m.group(1)

        def grab(pattern):
            m = re.search(pattern, line)
            return m.group(1).strip() if m else None

        sampler = grab(r"Sampler:\s*([^,]+)")
        cfg = _as_float(grab(r"(?:CFG scale|Guidance Scale):\s*([0-9.]+)"))
        seed = _as_int(grab(r"Seed:\s*(-?\d+)"))
        steps = _as_int(grab(r"Steps:\s*(\d+)"))
        size = re.search(r"Size:\s*(\d+)x(\d+)", line)
        model = grab(r"Model:\s*([^,]+)")
        lora_m = re.search(r"LoRA:\s*([^\n]+)", line)
        if sampler:
            core["sampler"] = sampler
        if cfg is not None:
            core["cfg_scale"] = cfg
        if seed is not None:
            core["seed_text"], core["seed_int"] = str(seed), seed
        if steps is not None:
            core["steps"] = steps
        if size:
            core["resolution_width"], core["resolution_height"] = \
                int(size.group(1)), int(size.group(2))
        if model:
            core["model"] = model
        if lora_m:
            core["loras_text"] = lora_m.group(1).strip()
    return core


# --- ComfyUI ----------------------------------------------------------------

_COMFY_SAMPLERS = ("KSampler", "KSamplerAdvanced")


def parse_comfy_prompt(raw: bytes) -> dict:
    """Extract the core from a ComfyUI API-graph (prompt) JSON."""
    obj = loads_capped(raw)
    if not isinstance(obj, dict):
        return {}
    core: dict = {}
    models: list[str] = []
    loras: list[dict] = []
    for _nid, node in obj.items():
        if not isinstance(node, dict):
            continue
        ctype = node.get("class_type")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if ctype in _COMFY_SAMPLERS and not any(
                k in core for k in ("seed_int", "steps", "cfg_scale")):
            seed = _as_int(inputs.get("seed", inputs.get("noise_seed")))
            if seed is not None:
                core["seed_text"], core["seed_int"] = str(seed), seed
            steps = _as_int(inputs.get("steps", inputs.get("num_steps")))
            if steps is not None:
                core["steps"] = steps
            cfg = _as_float(inputs.get("cfg"))
            if cfg is not None:
                core["cfg_scale"] = cfg

            def text_of(ref):
                if isinstance(ref, list) and ref and isinstance(ref[0], str):
                    other = obj.get(ref[0])
                    if isinstance(other, dict) and \
                            other.get("class_type") == "CLIPTextEncode":
                        other_inputs = other.get("inputs")
                        if isinstance(other_inputs, dict):
                            return _as_text(other_inputs.get("text"))
                return None

            core["prompt"] = text_of(inputs.get("positive"))
            core["negative_prompt"] = text_of(inputs.get("negative"))
        elif ctype == "EmptyLatentImage":
            w, h = _as_int(inputs.get("width")), _as_int(inputs.get("height"))
            if w is not None:
                core["resolution_width"] = w
            if h is not None:
                core["resolution_height"] = h
        elif ctype in ("UNETLoader", "CheckpointLoaderSimple", "CLIPLoader",
                       "VAELoader"):
            name = inputs.get("unet_name") or inputs.get("ckpt_name") or \
                inputs.get("clip_name") or inputs.get("vae_name")
            if isinstance(name, str):
                models.append(name)
        elif ctype in ("LoraLoaderModelOnly", "LoraLoader"):
            name = _as_text(inputs.get("lora_name"))
            if name:
                loras.append({"name": name,
                              "weight": _as_float(inputs.get("strength_model"))
                              if inputs.get("strength_model") is not None
                              else _as_float(inputs.get("strength_clip"))})
    if models:
        core["model"] = models[0]
        core["models_all"] = models
    if loras:
        core["loras"] = loras
    return core


# --- WanGP sidecar ----------------------------------------------------------

WANGP_KNOWN_KEYS = {
    "prompt", "alt_prompt", "negative_prompt", "seed", "num_inference_steps",
    "guidance_scale", "guidance_phases", "activated_loras",
    "loras_multipliers", "settings_version", "type", "model_type",
    "model_filename", "image_mode", "batch_size", "creation_date",
    "creation_timestamp", "output_role", "workflow", "video_length",
    "override_profile", "override_attention", "override_compile",
    "overrides", "base_model_type", "image_quality", "repeat_generation",
    "spatial_upsampling", "sample_solver", "flow_shift",
}


_WANGP_CONSUMED_KEYS = frozenset({
    "prompt", "alt_prompt", "negative_prompt", "seed",
    "num_inference_steps", "guidance_scale", "batch_size",
    "settings_version", "type", "model_filename", "model_type",
    "creation_date", "creation_timestamp", "activated_loras",
    "loras_multipliers"})


def looks_like_wangp(obj) -> bool:
    """Recognized WanGP structure: dict with >=2 known keys and a
    generation-bearing key. Unknown JSON does NOT qualify."""
    if not isinstance(obj, dict):
        return False
    known = set(obj) & WANGP_KNOWN_KEYS
    if len(known) < 2:
        return False
    return bool(known & {"prompt", "seed", "num_inference_steps",
                         "settings_version", "type", "model_type",
                         "image_mode", "negative_prompt"})


def parse_wangp(obj: dict) -> dict:
    """Normalize a recognized WanGP sidecar object into a partial core."""
    core: dict = {}
    for key in ("prompt", "negative_prompt", "alt_prompt"):
        if key in obj:
            text = _as_text(obj[key])
            if text is not None:
                core[key if key != "alt_prompt" else "alt_prompt"] = text
    seed = _as_int(obj.get("seed"))
    if seed is not None:
        core["seed_text"], core["seed_int"] = str(seed), seed
    steps = _as_int(obj.get("num_inference_steps"))
    if steps is not None:
        core["steps"] = steps
    cfg = _as_float(obj.get("guidance_scale"))
    if cfg is not None:
        core["cfg_scale"] = cfg
    batch = _as_int(obj.get("batch_size"))
    if batch is not None:
        core["batch_size"] = batch
    if obj.get("settings_version") is not None:
        core["settings_version"] = _as_text(obj["settings_version"])
    if obj.get("type") is not None:
        core["generator_application"] = _as_text(obj["type"])
    model = _as_text(obj.get("model_filename")) or _as_text(obj.get("model_type"))
    if model:
        core["model"] = model
    created = obj.get("creation_timestamp")
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        from datetime import datetime, timezone
        core["generated_at"] = datetime.fromtimestamp(
            created / 1000.0 if created > 1e12 else created,
            tz=timezone.utc).isoformat()
    elif obj.get("creation_date") is not None:
        core["generated_at"] = _as_text(obj["creation_date"])
    loras = obj.get("activated_loras")
    if isinstance(loras, list):
        multipliers = obj.get("loras_multipliers")
        parts = [s for s in str(multipliers or "").split(",") if s.strip()]
        core["loras"] = [
            {"name": str(name),
             "weight": _as_float(parts[i]) if i < len(parts) else None}
            for i, name in enumerate(loras) if str(name).strip()]
    # prompt-as-JSON: try one nested decode and mark the form; the original
    # string is preserved verbatim either way.
    prompt_val = obj.get("prompt")
    prompt_form = None
    if isinstance(prompt_val, str) and prompt_val.strip().startswith(("{", "[")):
        try:
            loads_capped(prompt_val)
            prompt_form = "json"
        except (json.JSONDecodeError, JsonLimitError):
            prompt_form = None
    # Unknown keys are kept verbatim in ``extra`` (never dropped).
    extra = {k: v for k, v in obj.items() if k not in _WANGP_CONSUMED_KEYS}
    if extra or prompt_form:
        if prompt_form:
            extra["prompt_form"] = prompt_form
        core["extra"] = extra
    return core


# --- AIGC marker (Civitai tEXt "AIGC") --------------------------------------

def parse_aigc(raw: bytes) -> dict:
    """AIGC JSON marker: origin marker only, no generation proof."""
    try:
        obj = loads_capped(raw)
    except (json.JSONDecodeError, JsonLimitError):
        return {}
    if not isinstance(obj, dict):
        return {}
    core: dict = {}
    producer = _as_text(obj.get("ContentProducer") or obj.get("contentProducer"))
    if producer:
        core["origin_marker"] = producer
    return core