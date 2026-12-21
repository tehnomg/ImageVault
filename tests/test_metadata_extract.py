"""Stage B tests: container parsers, generative formats, sidecar,
normalization, conflicts, limits, idempotency and pipeline integration.

All fixtures are synthetic (hand-built containers or Pillow output); no
real library scan is performed.
"""

import json
import struct
import zlib

import pytest
from PIL import Image

from core.metadata import extract as meta_extract
from core.metadata import parsers, sidecar
from database import repository as repo
from database.db import Database
from tests.conftest import make_cfg
from tests.util import find_image, register_and_scan, rescan


# --- container builders -----------------------------------------------------

def png_chunk(ctype: bytes, payload: bytes) -> bytes:
    # Real CRC: Pillow validates chunk CRCs while opening the file.
    return (struct.pack(">I", len(payload)) + ctype + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF))


def png_idat() -> bytes:
    raw = zlib.compress(b"\x00\xff\x00\x00")
    return png_chunk(b"IDAT", raw)


def make_png(chunks) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    body = png_chunk(b"IHDR", ihdr) + png_idat()
    for c in chunks:
        body += c
    return parsers.PNG_SIG + body + png_chunk(b"IEND", b"")


def text_chunk(keyword: str, text: str) -> bytes:
    return png_chunk(b"tEXt", keyword.encode("latin-1") + b"\0" + text.encode("utf-8"))


def itxt_chunk(keyword: str, text: str) -> bytes:
    payload = (keyword.encode("utf-8") + b"\0" + b"\0" + b"\0"
               + b"en-US\0" + keyword.encode("utf-8") + b"\0"
               + text.encode("utf-8"))
    return png_chunk(b"iTXt", payload)


def ztxt_chunk(keyword: str, text: str) -> bytes:
    return png_chunk(b"zTXt", keyword.encode("latin-1") + b"\0" + b"\0"
                     + zlib.compress(text.encode("utf-8")))


def itxt_chunk_compressed(keyword: str, text: str) -> bytes:
    # iTXt with compression flag = 1: flag and method are single bytes,
    # followed by language tag NUL, translated keyword NUL, then the
    # compressed text (review item 5).
    payload = (keyword.encode("utf-8") + b"\0" + b"\x01\x00"
               + b"en-US\0" + keyword.encode("utf-8") + b"\0"
               + zlib.compress(text.encode("utf-8")))
    return png_chunk(b"iTXt", payload)


def exif_bytes(software=None, artist=None, dt_original=None, offset=None,
               datetime_=None) -> bytes:
    ex = Image.Exif()
    if software:
        ex[305] = software
    if artist:
        ex[315] = artist
    if dt_original:
        ifd = ex.get_ifd(0x8769)
        ifd[36867] = dt_original
        if offset:
            # 0x9011 OffsetTimeOriginal (36868 is DateTimeDigitized).
            ifd[36881] = offset
    if datetime_:
        ex[306] = datetime_  # IFD0 DateTime: NOT the capture date
    return ex.tobytes()


def jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def make_jpeg(exif=None, xmp=None, app13=None) -> bytes:
    out = b"\xff\xd8"
    if exif is not None:
        out += jpeg_segment(0xE1, b"Exif\0\0" + exif)
    if xmp is not None:
        out += jpeg_segment(0xE1, b"http://ns.adobe.com/xap/1.0/\0" + xmp)
    if app13 is not None:
        out += jpeg_segment(0xED, b"Photoshop 3.0\0" + app13)
    return out + b"\xff\xd9"


def riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    return fourcc + struct.pack("<I", len(payload)) + payload + (
        b"\0" if len(payload) % 2 else b"")


def make_webp(chunks) -> bytes:
    body = b"".join(chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


XMP_PACKET = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 5.6">'
    b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:xmp="adobe:ns:meta/" '
    b'xmp:CreateDate="2024-01-02T03:04:05" xmp:ModifyDate="2024-06-07T08:09:10"/>'
    b'</rdf:RDF></x:xmpmeta>')

A1111_PARAMS = (
    "a red fox on snow\n"
    "Negative prompt: blurry, low quality\n"
    "Steps: 20, Sampler: DPM++ 2M, CFG scale: 7.5, Seed: 123, "
    "Size: 512x768, Model: test_model.safetensors, Version: v1.0")

COMFY_PROMPT = {
    "3": {"class_type": "KSampler", "inputs": {
        "seed": 777, "steps": 30, "cfg": 6.5,
        "positive": ["4", 0], "negative": ["5", 0]}},
    "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "comfy positive"}},
    "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "comfy negative"}},
    "6": {"class_type": "EmptyLatentImage", "inputs": {"width": 640, "height": 896}},
    "7": {"class_type": "UNETLoader", "inputs": {"unet_name": "comfy_model.safetensors"}},
}

WANGP_JSON = {
    "prompt": "sidecar prompt",
    "negative_prompt": "sidecar negative",
    "seed": 4242,
    "num_inference_steps": 25,
    "guidance_scale": 3.5,
    "settings_version": "2.87",
    "type": "WanGP test",
    "model_filename": "wangp_model.safetensors",
    "activated_loras": ["lorA1"],
    "loras_multipliers": "0.8",
    "batch_size": 2,
    "creation_timestamp": 1700000000000,
    "unknown_wangp_key": "keep-me",
}


@pytest.fixture
def env(tmp_path):
    cfg = make_cfg(tmp_path / "data")
    lib = tmp_path / "lib"
    lib.mkdir()
    db = Database(cfg.data_dir / "imagevault.db")
    db.init()
    conn = db.conn()
    vol = repo.insert_volume(conn, {"anchor": str(lib), "status": "online"})
    repo.insert_root(conn, vol, "")
    return {"cfg": cfg, "db": db, "conn": conn, "lib": lib,
            "volume_id": vol}


def add_image(env, name: str, data: bytes, sidecar_json=None) -> str:
    path = env["lib"] / name
    path.write_bytes(data)
    if sidecar_json is not None:
        (env["lib"] / (path.stem + ".json")).write_text(
            json.dumps(sidecar_json), encoding="utf-8")
    iid = repo.insert_image(env["conn"], {
        "volume_id": env["volume_id"], "relative_path": name,
        "filename": name, "extension": ".png"})
    return iid


def sources_of(conn, iid):
    return repo.list_metadata_sources(conn, "image", iid)


def projection_of(conn, iid):
    return repo.get_image_metadata(conn, iid)


def run_extract(env, name) -> dict:
    return meta_extract.extract_for_image(
        env["db"], env["cfg"], env["lib"] / name,
        repo.get_image_by_path(env["conn"], env["volume_id"], name)["id"])


# --- container parsers -------------------------------------------------------

def test_png_all_chunk_types(env):
    data = make_png([
        text_chunk("Comment", "plain text"),
        ztxt_chunk("Raw profile type exif", "ztext content"),
        itxt_chunk("XML:com.adobe.xmp", XMP_PACKET.decode()),
        png_chunk(b"eXIf", exif_bytes(software="SoftX")),
        png_chunk(b"iCCP", b"icc-profile-bytes"),
    ])
    iid = add_image(env, "chunks.png", data)
    stats = run_extract(env, "chunks.png")
    srcs = {s["source_type"]: s for s in sources_of(env["conn"], iid)}
    assert stats["sources"] == 5
    assert {"png_text", "exif", "xmp", "icc"} <= set(srcs)
    # unknown keyword preserved verbatim, raw bytes intact
    tsrc = [s for s in sources_of(env["conn"], iid)
            if s["source_type"] == "png_text" and s["locator"] == "tEXt:Comment"]
    assert tsrc and bytes(tsrc[0]["raw_inline"]) == b"plain text"
    # zTXt raw is the ORIGINAL compressed stream (A1: SHA over source
    # bytes), not the decompressed text.
    zsrc = [s for s in sources_of(env["conn"], iid)
            if s["locator"].startswith("zTXt")]
    assert zsrc and bytes(zsrc[0]["raw_inline"]) == \
        zlib.compress(b"ztext content")
    assert zsrc[0]["parse_status"] == "ok"


def test_jpeg_exif_xmp_app13(env):
    data = make_jpeg(exif=exif_bytes(software="CamSoft", artist="ai",
                                     dt_original="2024:05:05 10:10:10",
                                     offset="+03:00"),
                     xmp=XMP_PACKET,
                     app13=b"\x08BIM\x04\x04\x00\x00\x00\x00")
    iid = add_image(env, "cam.jpg", data)
    # extension is .jpg but we inserted with .png extension row; fix it
    env["conn"].execute("UPDATE images SET extension='.jpg' WHERE id=?", (iid,))
    run_extract(env, "cam.jpg")
    srcs = sources_of(env["conn"], iid)
    types = {s["source_type"] for s in srcs}
    assert {"exif", "xmp", "jpeg_app"} <= types
    proj = projection_of(env["conn"], iid)
    assert proj["exif_software"] == "CamSoft"
    assert proj["origin_marker"] == "ai"
    assert proj["captured_at"] and proj["captured_at"].startswith("2024-05-05")
    # OffsetTimeOriginal (36881) is applied to the capture date.
    assert proj["captured_at"].endswith("+03:00")
    assert proj["modified_at"] and proj["modified_at"].startswith("2024-06-07")


def test_webp_exif_xmp_icc(env):
    data = make_webp([
        riff_chunk(b"VP8 ", b"\0" * 20),
        riff_chunk(b"EXIF", b"Exif\0\0" + exif_bytes(software="WebpSoft")),
        riff_chunk(b"XMP ", XMP_PACKET),
        riff_chunk(b"ICCP", b"webp-icc"),
    ])
    iid = add_image(env, "pic.webp", data)
    run_extract(env, "pic.webp")
    srcs = {s["source_type"] for s in sources_of(env["conn"], iid)}
    assert {"exif", "xmp", "icc"} <= srcs
    proj = projection_of(env["conn"], iid)
    assert proj["exif_software"] == "WebpSoft"


def test_detect_container_by_signature_not_extension(env):
    # JPEG content inside a .png name must still parse as JPEG.
    data = make_jpeg(exif=exif_bytes(software="Masked"))
    iid = add_image(env, "masked.png", data)
    run_extract(env, "masked.png")
    srcs = {s["source_type"] for s in sources_of(env["conn"], iid)}
    assert "exif" in srcs


# --- generative formats ------------------------------------------------------

def test_a1111_normalized(env):
    iid = add_image(env, "a1111.png", make_png([text_chunk("parameters", A1111_PARAMS)]))
    run_extract(env, "a1111.png")
    srcs = sources_of(env["conn"], iid)
    assert any(s["source_type"] == "a1111" for s in srcs)
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == "a red fox on snow"
    assert proj["negative_prompt"] == "blurry, low quality"
    assert proj["steps"] == 20
    assert proj["cfg_scale"] == 7.5
    assert proj["seed_int"] == 123 and proj["seed_text"] == "123"
    assert proj["resolution_width"] == 512 and proj["resolution_height"] == 768
    assert proj["model"] == "test_model.safetensors"
    assert proj["field_sources_json"] and "parameters" in proj["field_sources_json"]


def test_comfyui_prompt_and_workflow(env):
    iid = add_image(env, "comfy.png", make_png([
        text_chunk("prompt", json.dumps(COMFY_PROMPT)),
        text_chunk("workflow", json.dumps({"nodes": [1, 2, 3]})),
    ]))
    run_extract(env, "comfy.png")
    srcs = sources_of(env["conn"], iid)
    types = [s["source_type"] for s in srcs]
    assert "comfyui_prompt" in types and "comfyui_workflow" in types
    wf = next(s for s in srcs if s["source_type"] == "comfyui_workflow")
    assert bytes(wf["raw_inline"]) == json.dumps({"nodes": [1, 2, 3]}).encode()
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == "comfy positive"
    assert proj["negative_prompt"] == "comfy negative"
    assert proj["seed_int"] == 777
    assert proj["steps"] == 30
    assert proj["resolution_width"] == 640 and proj["resolution_height"] == 896
    assert proj["model"] == "comfy_model.safetensors"


def test_wangp_sidecar_associated(env):
    iid = add_image(env, "gen.png", make_png([text_chunk("Comment", "x")]),
                    sidecar_json=WANGP_JSON)
    run_extract(env, "gen.png")
    srcs = sources_of(env["conn"], iid)
    sc = [s for s in srcs if s["source_type"] == "sidecar_wangp"]
    assert sc and sc[0]["source_origin"] == "sidecar"
    assert sc[0]["locator"] == "gen.json"
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == "sidecar prompt"
    assert proj["seed_int"] == 4242
    assert proj["batch_size"] == 2
    assert proj["generator_application"] == "WanGP test"
    assert proj["extra_json"] and "unknown_wangp_key" in proj["extra_json"]
    assert proj["generated_at"] and proj["generated_at"].startswith("2023-11-14")
    # item 1: generated_at leads the sort_date chain
    assert proj["sort_date"] == proj["generated_at"]
    assert proj["sort_date_source"] == "generated"


def test_wangp_structured_prompt_json_marked(env):
    """prompt-as-JSON (Ideogram-style) is preserved verbatim and the form
    is marked in extra_json."""
    structured = json.dumps({"aspect_ratio": "4:3",
                             "high_level_description": "a fox"})
    iid = add_image(env, "structured.png", make_png([]),
                    sidecar_json=dict(WANGP_JSON, prompt=structured))
    run_extract(env, "structured.png")
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == structured
    assert json.loads(proj["extra_json"])["prompt_form"] == "json"


def test_sidecar_shared_between_same_stem_images(env):
    """One JSON may serve several images: with scene.png + scene.jpg the
    sidecar attaches to BOTH as a shared source (review item 8). The
    sidecar hash is not an image identity: distinct rows, same content."""
    add_image(env, "scene.png", make_png([]), sidecar_json=WANGP_JSON)
    (env["lib"] / "scene.jpg").write_bytes(make_jpeg())
    iid_png = repo.get_image_by_path(env["conn"], env["volume_id"], "scene.png")["id"]
    iid_jpg = repo.insert_image(env["conn"], {
        "volume_id": env["volume_id"], "relative_path": "scene.jpg",
        "filename": "scene.jpg", "extension": ".jpg"})
    path_png, status_png = sidecar.find_sidecar(env["lib"] / "scene.png")
    path_jpg, status_jpg = sidecar.find_sidecar(env["lib"] / "scene.jpg")
    assert status_png == "present" and status_jpg == "present"
    assert path_png == path_jpg == env["lib"] / "scene.json"
    run_extract(env, "scene.png")
    run_extract(env, "scene.jpg")
    srcs_png = [s for s in sources_of(env["conn"], iid_png)
                if s["source_type"] == "sidecar_wangp"]
    srcs_jpg = [s for s in sources_of(env["conn"], iid_jpg)
                if s["source_type"] == "sidecar_wangp"]
    assert srcs_png and srcs_jpg
    assert srcs_png[0]["id"] != srcs_jpg[0]["id"]  # distinct source rows
    assert srcs_png[0]["raw_sha256"] == srcs_jpg[0]["raw_sha256"]
    for iid in (iid_png, iid_jpg):
        proj = projection_of(env["conn"], iid)
        assert proj["prompt"] == "sidecar prompt"
        assert proj["seed_int"] == 4242


def test_sidecar_unknown_json_stays_plain_file(env):
    iid = add_image(env, "plain.png", make_png([]),
                    sidecar_json={"some": "random", "keys": 1})
    run_extract(env, "plain.png")
    srcs = sources_of(env["conn"], iid)
    assert not any(s["source_type"] == "sidecar_wangp" for s in srcs)
    # the JSON is not a gallery card: only image extensions are indexed
    assert repo.get_image_by_path(env["conn"], env["volume_id"], "plain.json") is None


def test_sidecar_broken_json_isolated(env):
    path = env["lib"] / "broken.png"
    path.write_bytes(make_png([]))
    (env["lib"] / "broken.json").write_text("{not json", encoding="utf-8")
    iid = repo.insert_image(env["conn"], {
        "volume_id": env["volume_id"], "relative_path": "broken.png",
        "filename": "broken.png", "extension": ".png"})
    stats = run_extract(env, "broken.png")  # must not raise
    srcs = sources_of(env["conn"], iid)
    assert any(s["source_type"] == "sidecar_wangp" and s["parse_status"] == "failed"
               for s in srcs)


# --- conflicts ---------------------------------------------------------------

def test_conflict_between_sources_recorded(env):
    a1111 = A1111_PARAMS.replace("Seed: 123", "Seed: 111")
    iid = add_image(env, "conf.png",
                    make_png([text_chunk("parameters", a1111)]),
                    sidecar_json=WANGP_JSON)
    run_extract(env, "conf.png")
    conflicts = repo.list_metadata_conflicts(env["conn"], "image", iid)
    fields = {c["field_name"] for c in conflicts}
    assert "seed_int" in fields and "prompt" in fields
    proj = projection_of(env["conn"], iid)
    # sidecar wins for display, the other source is preserved as its own row
    assert proj["seed_int"] == 4242
    types = [s["source_type"] for s in sources_of(env["conn"], iid)]
    assert "a1111" in types and "sidecar_wangp" in types


# --- limits and damage -------------------------------------------------------

def test_oversized_ztxt_capped_but_preserved(env):
    from core.metadata.limits import MAX_ZTXT_DECOMPRESSED_BYTES
    big = "x" * (4 * 1024 * 1024 + 1000)
    iid = add_image(env, "big.png", make_png([ztxt_chunk("parameters", big)]))
    run_extract(env, "big.png")
    src = [s for s in sources_of(env["conn"], iid)
           if s["source_type"] == "a1111"][0]
    assert src["parse_status"] == "limit_exceeded"
    # raw = the original compressed stream, not the decompressed text
    content = bytes(src["raw_inline"]) if src["raw_inline"] is not None else \
        (env["cfg"].data_dir / "metadata_blobs" /
         src["blob_sha256"][:2] / f"{src['blob_sha256']}.bin").read_bytes()
    assert content == zlib.compress(big.encode("utf-8"))
    # the decompressed text is capped, and the capped text still parses
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] and len(proj["prompt"]) == MAX_ZTXT_DECOMPRESSED_BYTES


def test_deep_json_capped(env):
    deep = {"a": 1}
    node = deep
    for _ in range(10):
        node["child"] = {"b": 2}
        node = node["child"]
    iid = add_image(env, "deep.png",
                    make_png([text_chunk("prompt", json.dumps(deep))]))
    run_extract(env, "deep.png")
    src = [s for s in sources_of(env["conn"], iid)
           if s["source_type"] == "comfyui_prompt"][0]
    assert src["parse_status"] == "failed"
    assert bytes(src["raw_inline"]) == json.dumps(deep).encode()


def test_corrupt_container_no_crash(env):
    iid = add_image(env, "corrupt.png",
                    parsers.PNG_SIG + b"\xff\x00garbage")
    stats = run_extract(env, "corrupt.png")
    assert stats["sources"] == 0


def test_raw_preserved_and_sha_matches(env):
    raw = b"parameters-raw-check"
    iid = add_image(env, "sha.png", make_png([text_chunk("parameters",
                                                         A1111_PARAMS)]))
    run_extract(env, "sha.png")
    import hashlib
    for s in sources_of(env["conn"], iid):
        content = bytes(s["raw_inline"]) if s["raw_inline"] is not None else \
            (env["cfg"].data_dir / "metadata_blobs" /
             s["blob_sha256"][:2] / f"{s['blob_sha256']}.bin").read_bytes()
        assert s["raw_sha256"] == hashlib.sha256(content).hexdigest()
        assert s["raw_size"] == len(content)


def test_idempotent_rerun(env):
    iid = add_image(env, "idem.png",
                    make_png([text_chunk("parameters", A1111_PARAMS)]),
                    sidecar_json=WANGP_JSON)
    first = run_extract(env, "idem.png")
    before = len(sources_of(env["conn"], iid))
    second = run_extract(env, "idem.png")
    assert len(sources_of(env["conn"], iid)) == before == first["sources"]
    assert second["sources"] == first["sources"]
    assert projection_of(env["conn"], iid) is not None


# --- regression tests for the stage B review (items 1-8) ---------------------

def test_compressed_itxt_parses(env):
    """Item 5: iTXt compression flag/method are single bytes; a compressed
    iTXt (flag=1) must parse, and its raw stays the compressed stream."""
    iid = add_image(env, "citxt.png",
                    make_png([itxt_chunk_compressed("parameters", A1111_PARAMS)]))
    run_extract(env, "citxt.png")
    srcs = sources_of(env["conn"], iid)
    a = [s for s in srcs if s["source_type"] == "a1111"]
    assert a and a[0]["parse_status"] == "ok"
    assert bytes(a[0]["raw_inline"]) == zlib.compress(A1111_PARAMS.encode("utf-8"))
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == "a red fox on snow"
    assert proj["seed_int"] == 123


def test_aigc_marker_reaches_parser(env):
    """Item 6: the Civitai AIGC marker is classified so parse_aigc runs."""
    iid = add_image(env, "aigc.png",
                    make_png([text_chunk("AIGC", json.dumps(
                        {"ContentProducer": "StableArt"}))]))
    run_extract(env, "aigc.png")
    srcs = sources_of(env["conn"], iid)
    aigc_src = [s for s in srcs if s["source_type"] == "other"]
    assert aigc_src and aigc_src[0]["locator"] == "tEXt:AIGC"
    proj = projection_of(env["conn"], iid)
    assert proj["origin_marker"] == "StableArt"


def test_duplicate_segments_get_occurrences(env):
    """Item 7: repeated segments of one type/locator get occurrence 0,1,...
    instead of colliding on the A1 UNIQUE(image, type, locator, occ)."""
    # JPEG: two APP1:Exif segments.
    data = (b"\xff\xd8"
            + jpeg_segment(0xE1, b"Exif\0\0" + exif_bytes(software="A"))
            + jpeg_segment(0xE1, b"Exif\0\0" + exif_bytes(software="B"))
            + b"\xff\xd9")
    iid = add_image(env, "dup.jpg", data)
    run_extract(env, "dup.jpg")
    occs = sorted(s["occurrence"] for s in sources_of(env["conn"], iid)
                  if s["source_type"] == "exif")
    assert occs == [0, 1]
    # PNG: two eXIf chunks.
    data = make_png([png_chunk(b"eXIf", exif_bytes(software="A")),
                     png_chunk(b"eXIf", exif_bytes(software="B"))])
    iid = add_image(env, "dup2.png", data)
    run_extract(env, "dup2.png")
    occs = sorted(s["occurrence"] for s in sources_of(env["conn"], iid)
                  if s["source_type"] == "exif")
    assert occs == [0, 1]
    # WebP: two EXIF chunks.
    data = make_webp([riff_chunk(b"EXIF", b"Exif\0\0" + exif_bytes(software="A")),
                      riff_chunk(b"EXIF", b"Exif\0\0" + exif_bytes(software="B"))])
    iid = add_image(env, "dup3.webp", data)
    run_extract(env, "dup3.webp")
    occs = sorted(s["occurrence"] for s in sources_of(env["conn"], iid)
                  if s["source_type"] == "exif")
    assert occs == [0, 1]


def test_sort_date_priority_unit(monkeypatch):
    """Item 1: sort_date = generated_at -> captured_at ->
    filesystem_created_at -> modified_at; NULL when all absent; mtime is
    NOT a silent fallback."""
    from types import SimpleNamespace

    from core.metadata import normalize
    import os

    st = SimpleNamespace(st_ctime=1000.0, st_mtime=5000.0)
    monkeypatch.setattr(os, "name", "nt")

    # generated beats captured, filesystem and xmp
    d = normalize.compute_dates(
        {"datetime_original": "2024:05:05 10:10:10"},
        {"modify_date": "2024-06-07T08:09:10"},
        st, {"generated_at": "2023-01-01T00:00:00+00:00"})
    assert d["sort_date"] == "2023-01-01T00:00:00+00:00"
    assert d["sort_date_source"] == "generated"

    # captured beats filesystem creation and xmp
    d = normalize.compute_dates(
        {"datetime_original": "2024:05:05 10:10:10"},
        {"create_date": "2020-01-01T00:00:00"}, st, {})
    assert d["sort_date"] == d["captured_at"]
    assert d["sort_date_source"] == "exif_datetime_original"

    # filesystem creation beats xmp; mtime is NOT used
    d = normalize.compute_dates({}, {"modify_date": "2024-06-07T08:09:10"}, st, {})
    assert d["sort_date"] == normalize._iso(1000.0)
    assert d["sort_date_source"] == "fs_creation"
    assert d["sort_date"] != normalize._iso(5000.0)

    # no filesystem creation (POSIX without birthtime): xmp modified wins
    monkeypatch.setattr(os, "name", "posix")
    d = normalize.compute_dates({}, {"modify_date": "2024-06-07T08:09:10"}, st, {})
    assert d["sort_date"] == "2024-06-07T08:09:10"
    assert d["sort_date_source"] == "xmp"

    # everything absent -> NULL, never the mtime
    d = normalize.compute_dates({}, {}, st, {})
    assert d["sort_date"] is None
    assert d["sort_date_source"] is None


def test_exif_datetime_not_confused_with_original(env):
    """Item 2: IFD0 DateTime (306) is not presented as the capture date;
    only DateTimeOriginal (36867) feeds captured_at."""
    data = make_jpeg(exif=exif_bytes(datetime_="2019:09:09 09:09:09"))
    iid = add_image(env, "dtonly.jpg", data)
    run_extract(env, "dtonly.jpg")
    proj = projection_of(env["conn"], iid)
    assert proj["captured_at"] is None

    data = make_jpeg(exif=exif_bytes(dt_original="2024:05:05 10:10:10"))
    iid = add_image(env, "dto.png", data)
    run_extract(env, "dto.png")
    proj = projection_of(env["conn"], iid)
    assert proj["captured_at"] and proj["captured_at"].startswith("2024-05-05")


def test_sidecar_change_detected_and_old_record_survives(env):
    """Items 3+4: a sidecar edited, broken or removed while the image
    stays unchanged is detected; the previous valid record survives a
    failed re-parse (stale) and a removal (missing)."""
    iid = add_image(env, "chg.png", make_png([]), sidecar_json=WANGP_JSON)
    run_extract(env, "chg.png")
    path = env["lib"] / "chg.png"
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False

    # sidecar edited independently of the image
    updated = dict(WANGP_JSON, seed=999, prompt="sidecar prompt v2")
    (env["lib"] / "chg.json").write_text(json.dumps(updated), encoding="utf-8")
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "chg.png")
    proj = projection_of(env["conn"], iid)
    assert proj["seed_int"] == 999 and proj["prompt"] == "sidecar prompt v2"
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    assert len(sc) == 1  # changed content replaced the row in place

    # now broken JSON: the old valid record survives as stale
    (env["lib"] / "chg.json").write_text("{broken", encoding="utf-8")
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "chg.png")
    sc_rows = [s for s in sources_of(env["conn"], iid)
               if s["source_type"] == "sidecar_wangp"]
    stale_rows = [s for s in sc_rows if s["source_status"] == "stale"]
    failed_rows = [s for s in sc_rows if s["parse_status"] == "failed"]
    assert len(stale_rows) == 1 and stale_rows[0]["parse_status"] == "ok"
    assert len(failed_rows) == 1
    # the projection keeps the last valid values from the stale record
    proj = projection_of(env["conn"], iid)
    assert proj["seed_int"] == 999 and proj["prompt"] == "sidecar prompt v2"

    # sidecar removed: rows remain, marked missing; projection clears
    (env["lib"] / "chg.json").unlink()
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "chg.png")
    sc_rows = [s for s in sources_of(env["conn"], iid)
               if s["source_type"] == "sidecar_wangp"]
    assert sc_rows and all(s["source_status"] == "missing" for s in sc_rows)
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] is None


def test_sidecar_state_transition_unknown_to_recognized(env):
    """Item 3: a plain JSON that becomes a recognized WanGP structure is
    detected even though no sidecar source row existed yet."""
    iid = add_image(env, "unk.png", make_png([]),
                    sidecar_json={"some": "random"})
    run_extract(env, "unk.png")
    path = env["lib"] / "unk.png"
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False
    (env["lib"] / "unk.json").write_text(json.dumps(WANGP_JSON),
                                         encoding="utf-8")
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "unk.png")
    assert any(s["source_type"] == "sidecar_wangp"
               for s in sources_of(env["conn"], iid))


def test_known_broken_sidecar_keeps_stale_record(env):
    """Round 3 review: re-processing an already known broken sidecar (same
    failed SHA while the image itself changed) must not lose the previous
    valid record: it stays stale, keeps feeding the projection, and the
    failed variant is not refreshed to ok."""
    iid = add_image(env, "rb.png", make_png([]), sidecar_json=WANGP_JSON)
    run_extract(env, "rb.png")
    # step 2: the sidecar becomes broken
    (env["lib"] / "rb.json").write_text("{broken", encoding="utf-8")
    # step 3: extraction -> stale valid record + failed variant
    run_extract(env, "rb.png")
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    assert sum(1 for s in sc if s["source_status"] == "stale") == 1
    assert sum(1 for s in sc if s["parse_status"] == "failed") == 1
    # step 4: the image itself changes, the JSON stays broken
    (env["lib"] / "rb.png").write_bytes(
        make_png([text_chunk("Comment", "re-encoded")]))
    # step 5: re-extraction meets the same broken content again
    run_extract(env, "rb.png")
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    stale = [s for s in sc if s["source_status"] == "stale"]
    failed = [s for s in sc if s["parse_status"] == "failed"]
    assert len(stale) == 1, "the old valid record must stay stale"
    assert len(failed) == 1
    assert failed[0]["source_status"] != "ok"  # failed parse stays failed
    assert not any(s["source_status"] == "missing" for s in sc)
    # the projection keeps the last valid values
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == "sidecar prompt"
    assert proj["seed_int"] == 4242


def test_duplicate_locator_conflicts_keep_both_values(env):
    """Round 3 review: two segments with the same locator but different
    occurrences must not overwrite each other's values in the conflict
    record (values are keyed locator#occurrence)."""
    params_b = A1111_PARAMS.replace("Seed: 123", "Seed: 456")
    iid = add_image(env, "dupconf.png", make_png([
        text_chunk("parameters", A1111_PARAMS),
        text_chunk("parameters", params_b),
    ]))
    run_extract(env, "dupconf.png")
    conflicts = repo.list_metadata_conflicts(env["conn"], "image", iid)
    seed_conf = [c for c in conflicts if c["field_name"] == "seed_int"]
    assert len(seed_conf) == 1
    values = json.loads(seed_conf[0]["values_json"])
    assert len(values) == 2
    assert sorted(values.values()) == [123, 456]
    assert all("#" in k for k in values)  # locator#occurrence keys


def test_sidecar_reverted_to_known_content_is_restored(env):
    """Round 4 review: A (valid) -> B (broken) -> A (restored) while the
    image stays unchanged. The change detection must notice the return to
    a historical SHA, extraction must restore the record to ok without an
    extra copy, and the projection must match A again."""
    iid = add_image(env, "rev.png", make_png([]), sidecar_json=WANGP_JSON)
    run_extract(env, "rev.png")
    path = env["lib"] / "rev.png"
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False

    # B: broken sidecar
    (env["lib"] / "rev.json").write_text("{broken", encoding="utf-8")
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "rev.png")
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    assert sum(1 for s in sc if s["source_status"] == "stale") == 1
    assert sum(1 for s in sc if s["parse_status"] == "failed") == 1
    # known broken content: no repeated rework on every scan
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False

    # restore A: the image file itself is never touched
    (env["lib"] / "rev.json").write_text(json.dumps(WANGP_JSON),
                                         encoding="utf-8")
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "rev.png")
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    ok_rows = [s for s in sc if s["source_status"] == "ok"]
    assert len(ok_rows) == 1      # the record is restored to ok ...
    assert len(sc) == 2           # ... without an extra copy
    assert not any(s["source_status"] == "stale" for s in sc)
    proj = projection_of(env["conn"], iid)
    assert proj["prompt"] == "sidecar prompt"
    assert proj["seed_int"] == 4242
    assert proj["generated_at"] and proj["generated_at"].startswith("2023-11-14")


def test_deleted_sidecar_is_not_reworked(env):
    """Round 5: once a recognized sidecar is deleted and its rows marked
    missing, the change detection must stop reporting True so the scanner
    stops re-extracting the unchanged image on every scan."""
    iid = add_image(env, "gone.png", make_png([]), sidecar_json=WANGP_JSON)
    run_extract(env, "gone.png")
    path = env["lib"] / "gone.png"
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False

    # delete the sidecar: the absence is not recorded yet -> change
    (env["lib"] / "gone.json").unlink()
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "gone.png")
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    assert sc and all(s["source_status"] == "missing" for s in sc)

    # the absence is now recorded: no further rework, ever
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False


def test_unknown_json_replacement_is_not_reworked(env):
    """Round 5: replacing a recognized sidecar with an unknown JSON retires
    the old record once; afterwards the JSON is a plain file and the scan
    must not reprocess the image on every scan."""
    iid = add_image(env, "swap.png", make_png([]), sidecar_json=WANGP_JSON)
    run_extract(env, "swap.png")
    path = env["lib"] / "swap.png"
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False

    # replace the recognized sidecar with an unknown JSON
    (env["lib"] / "swap.json").write_text(
        json.dumps({"some": "random", "keys": 1}), encoding="utf-8")
    # a live record still needs retiring -> one rework
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True
    run_extract(env, "swap.png")
    sc = [s for s in sources_of(env["conn"], iid)
          if s["source_type"] == "sidecar_wangp"]
    assert sc and all(s["source_status"] == "missing" for s in sc)

    # the unknown JSON is a plain file now: no more rework
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is False
    # and a later return to a recognized structure is still detected
    (env["lib"] / "swap.json").write_text(json.dumps(WANGP_JSON),
                                         encoding="utf-8")
    assert meta_extract.sidecar_state_changed(env["db"], path, iid) is True


def test_extra_key_conflict_recorded():
    """Additional note: differing values of the same unknown key are
    recorded as a conflict (field_name "extra.<key>") instead of being
    lost by setdefault; first-wins stays only a display choice."""
    from core.metadata import normalize
    per_source = [
        {"source_type": "sidecar_wangp", "locator": "a.json", "source_id": "s1",
         "core": {"extra": {"k": 1}}},
        {"source_type": "a1111", "locator": "tEXt:parameters", "source_id": "s2",
         "core": {"extra": {"k": 2}}},
    ]
    core, _fs, conflicts = normalize.merge_cores(per_source)
    assert any(c["field_name"] == "extra.k" for c in conflicts)
    # first-wins (sidecar priority) is still what the projection keeps
    assert core["extra"]["k"] == 1
    # normalized fields without a projection column survive in extra
    per_source2 = [
        {"source_type": "a1111", "locator": "tEXt:parameters", "source_id": "s2",
         "core": {"sampler": "DPM++ 2M", "alt_prompt": "alt",
                  "loras_text": "lora <a:1>", "models_all": ["m1"]}},
    ]
    core2, _fs2, _c2 = normalize.merge_cores(per_source2)
    assert core2["extra"]["sampler"] == "DPM++ 2M"
    assert core2["extra"]["alt_prompt"] == "alt"
    assert core2["extra"]["loras_text"] == "lora <a:1>"
    assert core2["extra"]["models_all"] == ["m1"]


# --- scanner integration -----------------------------------------------------

def test_scan_pipeline_extracts_metadata(client, tmp_path):
    lib = tmp_path / "lib2"
    lib.mkdir()
    (lib / "a1111.png").write_bytes(
        make_png([text_chunk("parameters", A1111_PARAMS)]))
    (lib / "gen.png").write_bytes(make_png([]))
    (lib / "gen.json").write_text(json.dumps(WANGP_JSON), encoding="utf-8")
    vid, _ = register_and_scan(client, lib)
    db = client.app.state.db
    img = find_image(client, "a1111.png")
    srcs = repo.list_metadata_sources(db.conn(), "image", img["id"])
    assert any(s["source_type"] == "a1111" for s in srcs)
    proj = repo.get_image_metadata(db.conn(), img["id"])
    assert proj and proj["prompt"] == "a red fox on snow"
    gen = find_image(client, "gen.png")
    gen_srcs = repo.list_metadata_sources(db.conn(), "image", gen["id"])
    assert any(s["source_type"] == "sidecar_wangp" for s in gen_srcs)
    # rescan without changes: no rework, sources stable
    before = len(srcs)
    rescan(client, vid)
    assert len(repo.list_metadata_sources(db.conn(), "image", img["id"])) == before
    # item 3: a sidecar-only change on an unchanged image is picked up
    # by a rescan and updates the projection
    (lib / "gen.json").write_text(json.dumps(dict(WANGP_JSON, seed=555)),
                                  encoding="utf-8")
    rescan(client, vid)
    proj = repo.get_image_metadata(db.conn(), gen["id"])
    assert proj["seed_int"] == 555
    # round 4: A -> broken B -> A (return to a historical SHA) while the
    # image stays unchanged: the scanner notices, restores ok, no extra copy
    (lib / "gen.json").write_text("{broken", encoding="utf-8")
    rescan(client, vid)
    gen_srcs = repo.list_metadata_sources(db.conn(), "image", gen["id"])
    assert any(s["source_status"] == "stale" for s in gen_srcs)
    (lib / "gen.json").write_text(json.dumps(dict(WANGP_JSON, seed=555)),
                                  encoding="utf-8")
    rescan(client, vid)
    gen_srcs = repo.list_metadata_sources(db.conn(), "image", gen["id"])
    ok_rows = [s for s in gen_srcs if s["source_type"] == "sidecar_wangp"
               and s["source_status"] == "ok"]
    assert len(ok_rows) == 1
    proj = repo.get_image_metadata(db.conn(), gen["id"])
    assert proj["seed_int"] == 555