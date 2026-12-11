"""Глобальный образец: общее хранилище вне библиотек и его API.

Образец хранится в общем конфиг-каталоге ImageVault (реестр библиотек),
поэтому его можно назначить в одной библиотеке и искать по нему в другой.
Здесь проверяются: атомарное хранилище (save/load/delete, замена, лимиты),
HTTP-эндпоинты и честные ошибки при отсутствии образца/эмбеддинг-сервера.
"""

import pytest

from core import global_sample
from core.embeddings import EmbeddingClient, EmbeddingProtocolError
from core.errors import ServiceError


@pytest.fixture
def sample_store(tmp_path, monkeypatch):
    """Общий конфиг-каталог вместо %APPDATA%/ImageVault."""
    directory = tmp_path / "shared-registry"
    monkeypatch.setattr(global_sample, "default_registry_dir", lambda: directory)
    return directory


# ----- Unit: хранилище -----

def test_save_load_delete_roundtrip(sample_store):
    assert global_sample.load_meta() is None
    assert global_sample.load_bytes() is None

    meta = global_sample.save_sample(b"\x89PNG fake bytes", "  my sample  ", "Lib A")
    assert meta["name"] == "my sample"
    assert meta["source_library"] == "Lib A"
    assert meta["bytes"] == len(b"\x89PNG fake bytes")

    loaded = global_sample.load_meta()
    assert loaded is not None and loaded["name"] == "my sample"
    assert global_sample.load_bytes() == b"\x89PNG fake bytes"
    assert (sample_store / "global_sample" / "sample.bin").exists()

    # Замена образца перезаписывает предыдущий (атомарно).
    global_sample.save_sample(b"other bytes", "second")
    assert global_sample.load_meta()["name"] == "second"
    assert global_sample.load_bytes() == b"other bytes"
    # Временных файлов не остаётся.
    leftovers = [p for p in (sample_store / "global_sample").iterdir()
                 if p.name.startswith(".")]
    assert leftovers == []

    assert global_sample.delete_sample() is True
    assert global_sample.load_meta() is None
    assert global_sample.load_bytes() is None
    assert global_sample.delete_sample() is False


def test_empty_and_oversize_rejected(sample_store):
    with pytest.raises(ServiceError):
        global_sample.save_sample(b"")
    with pytest.raises(ServiceError):
        global_sample.save_sample(b"x" * (global_sample.MAX_SAMPLE_BYTES + 1))


def test_blank_name_falls_back(sample_store):
    meta = global_sample.save_sample(b"data", "   ")
    assert meta["name"] == "образец"


def test_corrupt_meta_is_ignored(sample_store):
    global_sample.save_sample(b"data", "good")
    (sample_store / "global_sample" / "meta.json").write_text("{broken", encoding="utf-8")
    assert global_sample.load_meta() is None


# ----- API -----

@pytest.fixture
def offline_embeddings(monkeypatch):
    def no_server(self, path):
        raise EmbeddingProtocolError("embedding server intentionally unavailable")

    monkeypatch.setattr(EmbeddingClient, "embed_image", no_server)
    monkeypatch.setattr(EmbeddingClient, "embed_image_bytes", no_server)


def test_sample_api_roundtrip(client, offline_embeddings, sample_store):
    assert client.get("/api/sample").json()["sample"] is None

    r = client.post("/api/sample?name=test.png", content=b"fake-bytes",
                    headers={"Content-Type": "image/png"})
    assert r.status_code == 200, r.text
    meta = r.json()["sample"]
    assert meta["name"] == "test.png"

    got = client.get("/api/sample").json()["sample"]
    assert got["name"] == "test.png"
    assert (sample_store / "global_sample" / "sample.bin").read_bytes() == b"fake-bytes"

    # Поиск по образцу без эмбеддинг-сервера — честная ошибка, не пустота.
    r = client.get("/api/sample/similar")
    assert r.status_code == 503, r.text

    # Удаление и повторная проверка.
    assert client.delete("/api/sample").json()["deleted"] is True
    assert client.get("/api/sample").json()["sample"] is None
    r = client.get("/api/sample/similar")
    assert r.status_code == 409, r.text


def test_sample_api_rejects_empty_upload(client, offline_embeddings):
    r = client.post("/api/sample", content=b"", headers={"Content-Type": "image/png"})
    assert r.status_code == 400, r.text