import base64
from io import BytesIO
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from config import Config
from core.embeddings import EmbeddingClient, EmbeddingProtocolError


class FakeResponse:
    def __init__(self, vector):
        self.vector = vector

    def raise_for_status(self):
        return None

    def json(self):
        return {"data": [{"embedding": self.vector}]}


def install_fake_client(monkeypatch, captured, response):
    class FakeClient:
        def __init__(self, *, timeout, trust_env):
            captured["timeout"] = timeout
            captured["trust_env"] = trust_env

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, *, json):
            captured["url"] = url
            captured["payload"] = json
            return response

    monkeypatch.setattr("core.embeddings.httpx.Client", FakeClient)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            httpx.ConnectError(
                "[WinError 10061] No connection could be made",
                request=httpx.Request("POST", "http://127.0.0.1:8791/v1/embeddings"),
            ),
            "Локальный сервер эмбеддингов недоступен",
        ),
        (
            httpx.ReadTimeout(
                "raw timeout details",
                request=httpx.Request("POST", "http://127.0.0.1:8791/v1/embeddings"),
            ),
            "не ответил вовремя",
        ),
        (
            httpx.HTTPStatusError(
                "raw server response",
                request=httpx.Request("POST", "http://127.0.0.1:8791/v1/embeddings"),
                response=httpx.Response(
                    503,
                    request=httpx.Request("POST", "http://127.0.0.1:8791/v1/embeddings"),
                ),
            ),
            "произошла внутренняя ошибка",
        ),
    ],
)
def test_embedding_transport_errors_are_user_friendly(
    monkeypatch, tmp_path, error, expected
):
    class FailingClient:
        def __init__(self, *, timeout, trust_env):
            assert trust_env is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, *, json):
            raise error

    monkeypatch.setattr("core.embeddings.httpx.Client", FailingClient)
    client = EmbeddingClient(Config(data_dir=tmp_path / "data"))

    with pytest.raises(EmbeddingProtocolError) as caught:
        client.embed_query("test")

    assert expected in str(caught.value)
    assert "WinError" not in str(caught.value)
    assert "raw timeout details" not in str(caught.value)


def test_text_embedding_uses_search_query_prefix_and_normalizes(monkeypatch, tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    captured = {}
    raw = [3.0, 4.0] + [0.0] * 766
    install_fake_client(monkeypatch, captured, FakeResponse(raw))

    vector = EmbeddingClient(cfg).embed_query("  red car  ")
    assert captured["url"] == "http://127.0.0.1:8791/v1/embeddings"
    assert captured["payload"] == {
        "model": "embeddinggemma-2",
        "input": "task: search result | query: red car",
    }
    assert captured["trust_env"] is False
    assert vector.shape == (768,)
    assert np.isclose(np.linalg.norm(vector), 1.0)
    assert np.isclose(vector[0], 0.6)
    assert np.isclose(vector[1], 0.8)


def test_image_embedding_uses_verified_nested_image_url_payload(monkeypatch, tmp_path):
    source = tmp_path / "oriented.jpg"
    image = Image.new("RGB", (40, 20), "white")
    exif = Image.Exif()
    exif[274] = 6
    image.save(source, exif=exif)

    captured = {}
    install_fake_client(
        monkeypatch, captured, FakeResponse([1.0] + [0.0] * 767)
    )
    vector = EmbeddingClient(Config(data_dir=tmp_path / "data")).embed_image(source)
    content = captured["payload"]["input"][0]["content"][0]
    assert content["type"] == "image_url"
    data_url = content["image_url"]["url"]
    assert data_url.startswith("data:image/png;base64,")
    decoded = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(BytesIO(decoded)) as normalized:
        assert normalized.format == "PNG"
        assert normalized.size == (20, 40)
    assert vector.shape == (768,)


def test_embedding_client_rejects_non_loopback_and_wrong_dimensions(tmp_path, monkeypatch):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.embedding_api_base = "http://example.com:1234"
    with pytest.raises(ValueError, match="local loopback"):
        EmbeddingClient(cfg)

    cfg.embedding_api_base = "http://127.0.0.1:8791"
    captured = {}
    install_fake_client(monkeypatch, captured, FakeResponse([1.0, 2.0]))
    with pytest.raises(EmbeddingProtocolError, match="неподходящего формата или размерности"):
        EmbeddingClient(cfg).embed_query("test")



def test_image_embedding_accepts_bytes_without_temporary_file(monkeypatch, tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (12, 8), "white").save(source)
    raw = source.read_bytes()
    captured = {}
    install_fake_client(
        monkeypatch, captured, FakeResponse([1.0] + [0.0] * 767)
    )

    vector = EmbeddingClient(Config(data_dir=tmp_path / "data")).embed_image_bytes(raw)
    assert vector.shape == (768,)
    assert captured["payload"]["input"][0]["content"][0]["type"] == "image_url"
    assert captured["payload"]["input"][0]["content"][0]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )


def test_image_embedding_bytes_rejects_empty_payload(tmp_path):
    with pytest.raises(ValueError, match="non-empty bytes"):
        EmbeddingClient(Config(data_dir=tmp_path / "data")).embed_image_bytes(b"")


def test_image_embedding_rejects_excessive_dimensions_before_decode(monkeypatch, tmp_path):
    class OversizedImage:
        size = (10_000, 6_000)
        is_animated = False
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    monkeypatch.setattr("core.embeddings.Image.open", lambda source: OversizedImage())
    client = EmbeddingClient(Config(data_dir=tmp_path / "data"))
    with pytest.raises(ValueError, match="pixel safety limit"):
        client.embed_image_bytes(b"fake-image")
