"""Container-level parsers for image metadata sources (stage B).

The container is detected by byte signature, never by file extension (a
``.png`` file may hold JPEG content and vice versa). Each parser walks the
container itself — no library decompression limits are inherited — and
returns a list of raw sources::

    {"source_type": ..., "source_origin": "embedded", "locator": ...,
     "occurrence": 0, "raw": bytes, "parse_status": "ok"}

Each source carries TWO byte views:

* ``raw`` — the exact bytes of the source as they appear in the container
  (for zTXt / compressed iTXt the compressed stream, NOT the decompressed
  text). ``raw_sha256`` therefore hashes the original source bytes, per the
  A1 decision.
* ``text`` — the semantic content used for parsing (decompressed for the
  compressed chunks, capped by ``limits.MAX_ZTXT_DECOMPRESSED_BYTES``;
  truncation is reported as ``parse_status='limit_exceeded'``).

Unknown PNG text keywords are preserved as ``png_text`` sources so nothing
is lost; the Civitai ``AIGC`` keyword is classified as ``other`` so the AIGC
parser branch is reachable. Repeated segments of the same type and locator
(e.g. two APP1:Exif segments) get increasing ``occurrence`` counters.

EXIF bytes are parsed with Pillow's ``Exif.load`` only at the normalization
stage; this module never interprets them beyond locating the segment.
"""

from __future__ import annotations

import re
import struct
import zlib

from .limits import MAX_ZTXT_DECOMPRESSED_BYTES

PARSER_NAME = "imagevault.metadata.parsers"
PARSER_VERSION = "b1"

PNG_SIG = b"\x89PNG\r\n\x1a\n"
JPEG_SIG = b"\xff\xd8\xff"
RIFF = b"RIFF"
WEBP = b"WEBP"

# PNG text keyword -> generative source type. Everything else stays
# ``png_text`` with the keyword in the locator (unknown fields are kept).
_KEYWORD_SOURCE = {
    "parameters": "a1111",
    "prompt": "comfyui_prompt",
    "workflow": "comfyui_workflow",
    "AIGC": "other",
}
_XMP_KEYWORD = "XML:com.adobe.xmp"


class ParseError(ValueError):
    """A container is malformed beyond recovery."""


def detect_container(data: bytes) -> str:
    if data.startswith(PNG_SIG):
        return "png"
    if data.startswith(JPEG_SIG):
        return "jpeg"
    if data[:4] == RIFF and data[8:12] == WEBP:
        return "webp"
    raise ParseError("unsupported container signature")


def _zlib_decompress(data: bytes, cap: int) -> tuple[bytes, bool]:
    try:
        out = zlib.decompressobj().decompress(data, cap + 1)
    except zlib.error as exc:
        raise ParseError(f"zlib error: {exc}") from exc
    truncated = len(out) > cap
    return out[:cap], truncated


def _split_null(payload: bytes, at: int) -> tuple[bytes, bytes]:
    end = payload.find(b"\0", at)
    if end < 0:
        raise ParseError("unterminated null-terminated string")
    return payload[at:end], payload[end + 1:]


def _png_text_payload(ctype: bytes, payload: bytes) -> tuple[str, bytes, bytes, bool]:
    """Return (keyword, text bytes, raw source bytes, truncated).

    ``raw`` is the exact source content as stored in the chunk: for tEXt
    and uncompressed iTXt that is the text itself; for zTXt and compressed
    iTXt it is the compressed stream. ``text`` is the semantic content
    (decompressed when needed, capped).
    """
    if ctype == b"tEXt":
        keyword, rest = _split_null(payload, 0)
        return keyword.decode("latin-1"), rest, rest, False
    if ctype == b"zTXt":
        keyword, rest = _split_null(payload, 0)
        # One-byte compression method directly after the keyword's NUL.
        if not rest:
            raise ParseError("truncated zTXt header")
        method, rest = rest[:1], rest[1:]
        if method != b"\x00":
            raise ParseError(f"zTXt compression method {method!r}")
        text, truncated = _zlib_decompress(rest, MAX_ZTXT_DECOMPRESSED_BYTES)
        return keyword.decode("latin-1"), text, rest, truncated
    if ctype == b"iTXt":
        keyword, rest = _split_null(payload, 0)
        # Compression flag and method are SINGLE BYTES, not NUL-terminated
        # strings (spec: keyword NUL, flag, method, language NUL,
        # translated keyword NUL, text).
        if len(rest) < 2:
            raise ParseError("truncated iTXt header")
        flag, method, rest = rest[0], rest[1], rest[2:]
        lang, rest = _split_null(rest, 0)
        translated, rest = _split_null(rest, 0)
        if flag == 1:
            text, truncated = _zlib_decompress(rest, MAX_ZTXT_DECOMPRESSED_BYTES)
            return keyword.decode("utf-8", "replace"), text, rest, truncated
        return keyword.decode("utf-8", "replace"), rest, rest, False
    raise ParseError(f"unexpected text chunk {ctype!r}")


def parse_png(data: bytes) -> list[dict]:
    sources: list[dict] = []
    seen: dict[tuple[str, str], int] = {}
    pos = len(PNG_SIG)
    end = len(data)
    while pos + 8 <= end:
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        ctype = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        if len(payload) != length:
            raise ParseError("truncated chunk")
        if ctype in (b"tEXt", b"iTXt", b"zTXt"):
            keyword, text, raw, truncated = _png_text_payload(ctype, payload)
            stype = _KEYWORD_SOURCE.get(keyword, "png_text")
            locator = f"{ctype.decode('ascii')}:{keyword}"
            occurrence = seen.get((stype, locator), 0)
            seen[(stype, locator)] = occurrence + 1
            sources.append({
                "source_type": stype, "source_origin": "embedded",
                "locator": locator, "occurrence": occurrence,
                "raw": raw, "text": text,
                "parse_status": "limit_exceeded" if truncated else "ok",
            })
        elif ctype == b"eXIf":
            occurrence = seen.get(("exif", "eXIf"), 0)
            seen[("exif", "eXIf")] = occurrence + 1
            sources.append({"source_type": "exif", "source_origin": "embedded",
                            "locator": "eXIf", "occurrence": occurrence,
                            "raw": payload, "text": payload,
                            "parse_status": "ok"})
        elif ctype == b"iCCP":
            occurrence = seen.get(("icc", "iCCP"), 0)
            seen[("icc", "iCCP")] = occurrence + 1
            sources.append({"source_type": "icc", "source_origin": "embedded",
                            "locator": "iCCP", "occurrence": occurrence,
                            "raw": payload, "text": payload,
                            "parse_status": "ok"})
        if ctype == b"IEND":
            break
        pos += 12 + length
    # XMP lives in iTXt with a reserved keyword; _png_text_payload already
    # decoded it, remap its locator/source_type now.
    for src in sources:
        if src["locator"] == f"iTXt:{_XMP_KEYWORD}" or \
           src["locator"] == f"tEXt:{_XMP_KEYWORD}":
            src["source_type"] = "xmp"
    return sources


def parse_jpeg(data: bytes) -> list[dict]:
    sources: list[dict] = []
    seen: dict[tuple[str, str], int] = {}
    pos = 2
    end = len(data)
    while pos + 1 < end:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker == 0xFF or marker == 0x00:
            pos += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD9:
            pos += 2
            continue
        if marker == 0xDA:  # start of scan: payload follows, stop walking
            break
        if pos + 4 > end:
            break
        (length,) = struct.unpack(">H", data[pos + 2:pos + 4])
        payload = data[pos + 4:pos + 2 + length]
        if marker == 0xE1:
            if payload.startswith(b"Exif\0\0"):
                raw = payload[6:]
                occurrence = seen.get(("exif", "APP1:Exif"), 0)
                seen[("exif", "APP1:Exif")] = occurrence + 1
                sources.append({"source_type": "exif", "source_origin": "embedded",
                                "locator": "APP1:Exif", "occurrence": occurrence,
                                "raw": raw, "text": raw, "parse_status": "ok"})
            elif payload.startswith(b"http://ns.adobe.com/xap/1.0/\0"):
                raw = payload[len(b"http://ns.adobe.com/xap/1.0/\0"):]
                occurrence = seen.get(("xmp", "APP1:XMP"), 0)
                seen[("xmp", "APP1:XMP")] = occurrence + 1
                sources.append({"source_type": "xmp", "source_origin": "embedded",
                                "locator": "APP1:XMP", "occurrence": occurrence,
                                "raw": raw, "text": raw, "parse_status": "ok"})
        elif marker == 0xED:
            if payload.startswith(b"Photoshop 3.0\0"):
                occurrence = seen.get(("jpeg_app", "APP13"), 0)
                seen[("jpeg_app", "APP13")] = occurrence + 1
                sources.append({"source_type": "jpeg_app", "source_origin": "embedded",
                                "locator": "APP13", "occurrence": occurrence,
                                "raw": payload, "text": payload,
                                "parse_status": "ok"})
        pos += 2 + length
    return sources


def parse_webp(data: bytes) -> list[dict]:
    sources: list[dict] = []
    seen: dict[tuple[str, str], int] = {}
    pos = 12
    end = len(data)
    while pos + 8 <= end:
        fourcc = data[pos:pos + 4]
        (size,) = struct.unpack("<I", data[pos + 4:pos + 8])
        payload = data[pos + 8:pos + 8 + size]
        if fourcc == b"EXIF":
            raw = payload[6:] if payload.startswith(b"Exif\0\0") else payload
            occurrence = seen.get(("exif", "RIFF:EXIF"), 0)
            seen[("exif", "RIFF:EXIF")] = occurrence + 1
            sources.append({"source_type": "exif", "source_origin": "embedded",
                            "locator": "RIFF:EXIF", "occurrence": occurrence,
                            "raw": raw, "text": raw, "parse_status": "ok"})
        elif fourcc == b"XMP ":
            raw = payload.rstrip(b"\0")
            occurrence = seen.get(("xmp", "RIFF:XMP"), 0)
            seen[("xmp", "RIFF:XMP")] = occurrence + 1
            sources.append({"source_type": "xmp", "source_origin": "embedded",
                            "locator": "RIFF:XMP", "occurrence": occurrence,
                            "raw": raw, "text": raw, "parse_status": "ok"})
        elif fourcc == b"ICCP":
            occurrence = seen.get(("icc", "RIFF:ICCP"), 0)
            seen[("icc", "RIFF:ICCP")] = occurrence + 1
            sources.append({"source_type": "icc", "source_origin": "embedded",
                            "locator": "RIFF:ICCP", "occurrence": occurrence,
                            "raw": payload, "text": payload, "parse_status": "ok"})
        pos += 8 + size + (size & 1)
    return sources


def parse_container(data: bytes) -> tuple[str, list[dict]]:
    kind = detect_container(data)
    if kind == "png":
        return kind, parse_png(data)
    if kind == "jpeg":
        return kind, parse_jpeg(data)
    return kind, parse_webp(data)


# --- EXIF field extraction (shared by normalize/extract) -------------------

_EXIF_DT_ORIGINAL = 36867        # 0x9003 DateTimeOriginal (Exif IFD)
_EXIF_DT_OFFSET_ORIGINAL = 36881  # 0x9011 OffsetTimeOriginal (Exif IFD)
# NOTE: 36868 (0x9004) is DateTimeDigitized, NOT the time offset.
_EXIF_DT = 306                   # 0x0132 DateTime (IFD0): modification-ish,
                                 # deliberately NOT merged into captured_at.
_EXIF_SOFTWARE = 305
_EXIF_ARTIST = 315


def load_exif(raw: bytes):
    """Parse raw EXIF bytes into a Pillow ``Exif`` object; never raises."""
    from PIL import Image as _PILImage
    if raw.startswith(b"Exif\0\0"):
        raw = raw[6:]
    try:
        exif = _PILImage.Exif()
        exif.load(raw)
        return exif
    except Exception:
        return None


def exif_fields(exif) -> dict:
    """Extract the spec-relevant subset; missing tags stay absent.

    ``datetime_original`` comes ONLY from tag 36867; the IFD0 ``DateTime``
    (306) is reported separately as ``datetime`` and is never presented as
    the capture date (owner decision, stage B review item 2).
    """
    out: dict = {}
    if exif is None:
        return out
    try:
        ifd = exif.get_ifd(0x8769)
        dt_o = ifd.get(_EXIF_DT_ORIGINAL)
        if dt_o:
            out["datetime_original"] = str(dt_o)
            offset = ifd.get(_EXIF_DT_OFFSET_ORIGINAL)
            if offset:
                out["datetime_offset"] = str(offset)
        dt = exif.get(_EXIF_DT)
        if dt:
            out["datetime"] = str(dt)
        software = exif.get(_EXIF_SOFTWARE)
        if software:
            out["software"] = str(software)
        artist = exif.get(_EXIF_ARTIST)
        if artist:
            out["artist"] = str(artist)
    except Exception:
        pass
    return out