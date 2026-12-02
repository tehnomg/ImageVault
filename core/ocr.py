from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps


class OCRUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True)
class OCRResult:
    text: str
    confidence: float | None
    words: int


def resolve_tesseract(command: str | None = None) -> str:
    candidate = command or "tesseract"
    path = Path(candidate)
    if path.is_file():
        return str(path.resolve())
    resolved = shutil.which(candidate)
    if resolved:
        return resolved
    raise OCRUnavailableError(
        "Tesseract OCR was not found. Install Tesseract or set tesseract_cmd in config.json."
    )


def tesseract_info(command: str | None = None, languages: str = "rus+eng") -> dict:
    executable = resolve_tesseract(command)
    try:
        version = subprocess.run(
            [executable, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.splitlines()[0].strip()
        listed = subprocess.run(
            [executable, "--list-langs"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        raise OCRUnavailableError(f"Cannot query Tesseract: {exc}") from exc

    available = {line.strip() for line in listed if line.strip() and
                 not line.lower().startswith("list of")}
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", languages):
        raise ValueError("OCR languages must be language codes joined with '+', e.g. rus+eng")
    requested = languages.split("+")
    missing = sorted(set(requested) - available)
    if missing:
        raise OCRUnavailableError(
            "Tesseract language data missing: " + ", ".join(missing)
        )
    return {"executable": executable, "version": version, "languages": requested,
            "available_languages": sorted(available)}


def parse_tsv(text: str) -> OCRResult:
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    lines: dict[tuple[str, str, str, str, str], list[str]] = {}
    confidences: list[float] = []
    word_count = 0
    for row in reader:
        word = (row.get("text") or "").strip()
        if not word:
            continue
        try:
            confidence = float(row.get("conf", "-1"))
        except (TypeError, ValueError):
            confidence = -1
        if confidence < 0:
            continue
        key = tuple(row.get(name, "") or "" for name in
                    ("page_num", "block_num", "par_num", "line_num", "word_num"))
        # Word number is deliberately excluded from the line grouping.
        line_key = key[:4]
        lines.setdefault(line_key, []).append(word)
        confidences.append(confidence)
        word_count += 1
    output = "\n".join(" ".join(words) for words in lines.values()).strip()
    confidence = (sum(confidences) / len(confidences) / 100.0
                  if confidences else None)
    return OCRResult(output, confidence, word_count)


def recognize_image(
    path: Path,
    *,
    executable: str,
    languages: str = "rus+eng",
    timeout_seconds: int = 180,
) -> OCRResult:
    """OCR a normalized first frame without modifying the source image."""
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be positive")
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", languages):
        raise ValueError("invalid OCR language expression")

    temp_path: Path | None = None
    try:
        with Image.open(path) as image:
            if getattr(image, "is_animated", False):
                image.seek(0)
            normalized = ImageOps.exif_transpose(image).convert("RGB")
            with tempfile.NamedTemporaryFile(
                prefix="imagevault-ocr-", suffix=".png", delete=False
            ) as temp:
                temp_path = Path(temp.name)
            normalized.save(temp_path, format="PNG")

        try:
            completed = subprocess.run(
                [executable, str(temp_path), "stdout", "-l", languages,
                 "--psm", "3", "tsv"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout_seconds, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"Tesseract exceeded the {timeout_seconds}s timeout"
            ) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or "").strip()[-2000:]
            raise RuntimeError(
                f"Tesseract exited with code {completed.returncode}: {detail}"
            )
        return parse_tsv(completed.stdout)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
