from __future__ import annotations

import base64
import io
import ipaddress
import math
import logging
from pathlib import Path
from urllib.parse import urlparse

import httpx
import numpy as np
from PIL import Image, ImageOps


IMAGE_PREPROCESS_VERSION = "rgb-exif-png-max2048-v1"
MAX_IMAGE_PIXELS = 50_000_000
IMAGE_PROMPT_VERSION = "image-input-v1"
QUERY_PROMPT_VERSION = "search-result-query-v1"

log = logging.getLogger("imagevault.embeddings")


class EmbeddingProtocolError(RuntimeError):
    pass


def _validate_local_base_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("embedding_api_base must be an HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("embedding_api_base must not contain credentials, query or fragment")
    host = parsed.hostname.lower()
    is_loopback = host == "localhost"
    try:
        is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if not is_loopback:
        raise ValueError("ImageVault only connects to a local loopback embedding server")
    if parsed.path not in {"", "/"}:
        raise ValueError("embedding_api_base must be the server origin without /v1")
    return value.rstrip("/")


def _normalize_vector(values, dimension: int) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    if vector.ndim != 1 or vector.size != dimension:
        raise EmbeddingProtocolError(
            f"embedding dimension mismatch: expected {dimension}, got {vector.size}"
        )
    if not np.isfinite(vector).all():
        raise EmbeddingProtocolError("embedding contains non-finite values")
    norm = float(np.linalg.norm(vector))
    if not math.isfinite(norm) or norm <= 1e-12:
        raise EmbeddingProtocolError("embedding vector has zero/invalid norm")
    return np.asarray(vector / norm, dtype="<f4")


class EmbeddingClient:
    """OpenAI-compatible llama.cpp client for EmbeddingGemma-2 text and image vectors."""

    def __init__(self, cfg):
        self.base_url = _validate_local_base_url(cfg.embedding_api_base)
        self.model = str(cfg.embedding_model_id).strip()
        self.dimension = int(cfg.embedding_dimension)
        self.timeout = float(cfg.embedding_timeout_seconds)
        if not self.model or self.dimension < 1 or self.timeout <= 0:
            raise ValueError("embedding model, dimension and positive timeout are required")

    def _post(self, payload: dict) -> np.ndarray:
        try:
            with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                response = client.post(
                    self.base_url + "/v1/embeddings",
                    json=payload,
                )
                response.raise_for_status()
        except httpx.ConnectError as exc:
            log.warning("Embedding server connection failed", exc_info=True)
            raise EmbeddingProtocolError(
                "Локальный сервер эмбеддингов недоступен. Запустите его и проверьте адрес подключения."
            ) from exc
        except httpx.TimeoutException as exc:
            log.warning("Embedding server request timed out", exc_info=True)
            raise EmbeddingProtocolError(
                "Локальный сервер эмбеддингов не ответил вовремя. Проверьте его нагрузку и настройку таймаута."
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            log.warning("Embedding server returned HTTP %s", status, exc_info=True)
            if status in (401, 403):
                message = (
                    "Сервер эмбеддингов отклонил запрос. Проверьте настройки доступа и выбранную модель."
                )
            elif status == 404:
                message = (
                    "Сервер эмбеддингов не нашёл endpoint /v1/embeddings. Проверьте адрес и совместимость API."
                )
            elif status == 429:
                message = (
                    "Сервер эмбеддингов перегружен и отклонил запрос. Повторите попытку позже."
                )
            elif status >= 500:
                message = (
                    "На локальном сервере эмбеддингов произошла внутренняя ошибка. Проверьте его журнал."
                )
            else:
                message = f"Сервер эмбеддингов вернул HTTP {status}. Проверьте настройки сервера."
            raise EmbeddingProtocolError(message) from exc
        except httpx.HTTPError as exc:
            log.warning("Embedding server communication failed", exc_info=True)
            raise EmbeddingProtocolError(
                "Не удалось обменяться данными с локальным сервером эмбеддингов. Проверьте его состояние."
            ) from exc
        try:
            body = response.json()
            values = body["data"][0]["embedding"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            log.warning("Embedding server returned an invalid response", exc_info=True)
            raise EmbeddingProtocolError(
                "Сервер эмбеддингов вернул ответ в неподдерживаемом формате. Проверьте совместимость API."
            ) from exc
        try:
            return _normalize_vector(values, self.dimension)
        except (EmbeddingProtocolError, TypeError, ValueError) as exc:
            log.warning("Embedding server returned an invalid vector", exc_info=True)
            raise EmbeddingProtocolError(
                "Сервер эмбеддингов вернул вектор неподходящего формата или размерности. Проверьте модель и настройки API."
            ) from exc

    def embed_query(self, query: str) -> np.ndarray:
        query = (query or "").strip()
        if not query:
            raise ValueError("semantic search query must not be empty")
        text = "task: search result | query: " + query
        return self._post({"model": self.model, "input": text})

    def _embed_image_source(self, source) -> np.ndarray:
        """Encode an EXIF-corrected PNG data URL in the verified input[].content[] shape."""
        buffer = io.BytesIO()
        with Image.open(source) as image:
            if getattr(image, "is_animated", False):
                image.seek(0)
            width, height = image.size
            if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                raise ValueError(
                    f"image dimensions exceed the {MAX_IMAGE_PIXELS:,}-pixel safety limit"
                )
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            image.save(buffer, format="PNG")
        data_url = "data:image/png;base64," + base64.b64encode(
            buffer.getvalue()
        ).decode("ascii")
        payload = {
            "model": self.model,
            "input": [{
                "content": [{
                    "type": "image_url",
                    "image_url": {"url": data_url},
                }]
            }],
        }
        return self._post(payload)

    def embed_image(self, path: Path) -> np.ndarray:
        return self._embed_image_source(path)

    def embed_image_bytes(self, data: bytes) -> np.ndarray:
        if not isinstance(data, bytes) or not data:
            raise ValueError("image data must be non-empty bytes")
        return self._embed_image_source(io.BytesIO(data))
