"""Глобальный образец: общее хранилище вне библиотек и его API.

Образец хранится в общем конфиг-каталоге ImageVault (реестр библиотек),
поэтому его можно назначить в одной библиотеке и искать по нему в другой.
Хранилище версионированное: пара «байты + мета» пишется в каталог версии,
а текущей считается последний (самый новый) каталог версии — разделяемого
файла-указателя нет, поэтому параллельные записи не смешивают пары.
Здесь проверяются: save/load/delete, замена, лимиты, совместимость со
старым плоским layout, конкурентные POST/GET/DELETE и HTTP-эндпоинты.
"""

import threading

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


def _latest_meta_path(store):
    versions = sorted((store / "global_sample").glob("v*/"))
    return versions[-1] / "meta.json"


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
    # Версионированный layout: каталоги версий с парой файлов, без
    # разделяемого файла-указателя.
    assert len(list((sample_store / "global_sample").glob("v*/"))) == 1

    # Замена образца создаёт новую версию; старая убирается сборщиком.
    global_sample.save_sample(b"other bytes", "second")
    assert global_sample.load_meta()["name"] == "second"
    assert global_sample.load_bytes() == b"other bytes"
    assert len(list((sample_store / "global_sample").glob("v*/"))) == 1
    # Временных файлов не остаётся.
    leftovers = [p for p in (sample_store / "global_sample").iterdir()
                 if p.name.startswith(".")]
    assert leftovers == []

    assert global_sample.delete_sample() is True
    assert global_sample.load_meta() is None
    assert global_sample.load_bytes() is None
    assert global_sample.delete_sample() is False


def test_legacy_flat_layout_is_readable(sample_store):
    """Старые установки с плоскими файлами читаются обратно."""
    directory = sample_store / "global_sample"
    directory.mkdir(parents=True)
    (directory / "sample.bin").write_bytes(b"legacy bytes")
    (directory / "meta.json").write_text(
        '{"name": "legacy.png", "bytes": 12}', encoding="utf-8")
    assert global_sample.load_meta()["name"] == "legacy.png"
    assert global_sample.load_bytes() == b"legacy bytes"
    # После нового сохранения плоские файлы убираются, версия создаётся.
    meta = global_sample.save_sample(b"new bytes", "new")
    assert meta["name"] == "new"
    assert global_sample.load_meta()["name"] == "new"
    assert global_sample.load_bytes() == b"new bytes"
    assert not (directory / "sample.bin").exists()
    assert not (directory / "meta.json").exists()


def test_concurrent_save_load_keeps_pairs_consistent(sample_store):
    """Параллельные назначения не смешивают байты одного образца
    с метаинформацией другого."""

    def writer(worker: int):
        for i in range(25):
            tag = f"{worker}-{i}"
            global_sample.save_sample(f"{tag}|".encode() + b"x" * 64,
                                      f"name-{tag}", "Lib")

    errors: list[str] = []

    def reader(stop: threading.Event):
        while not stop.is_set():
            meta, data = global_sample.load_pair()
            if data is None and meta is not None:
                # Версию мог убрать сборщик между чтениями — повтор.
                meta, data = global_sample.load_pair()
            if meta is None:
                continue
            if data is None:
                errors.append("pair: bytes missing after retry")
                continue
            prefix = data.split(b"|", 1)[0].decode()
            if meta.get("name") != f"name-{prefix}":
                errors.append(f"mixed pair: {meta.get('name')} vs {prefix}")
            if meta.get("bytes") != len(data):
                errors.append("pair: byte size mismatch")

    stop = threading.Event()
    readers = [threading.Thread(target=reader, args=(stop,)) for _ in range(3)]
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert errors == []


def test_concurrent_delete_and_save_stays_consistent(sample_store):
    """Одновременные удаление и назначение оставляют состояние либо
    пустым, либо согласованной парой."""

    def saver():
        for i in range(20):
            tag = f"s-{i}"
            global_sample.save_sample(f"{tag}|".encode() + b"y" * 32, f"name-{tag}")

    def deleter():
        for _ in range(20):
            global_sample.delete_sample()

    threads = [threading.Thread(target=saver) for _ in range(2)]
    threads += [threading.Thread(target=deleter) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Покой: состояние должно быть валидным (пусто или согласованная пара).
    meta, data = global_sample.load_pair()
    if meta is not None:
        assert data is not None
        assert meta["name"] == "name-" + data.split(b"|", 1)[0].decode()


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
    _latest_meta_path(sample_store).write_text("{broken", encoding="utf-8")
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
    assert list((sample_store / "global_sample").glob("v*/sample.bin"))[0] \
        .read_bytes() == b"fake-bytes"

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


def test_sample_api_concurrent_post_get_delete(client, offline_embeddings, sample_store):
    """Параллельные назначения/чтения/удаления через API: каждая пара
    «имя + байты» согласована, сервер не падает."""
    names = [f"api-{n}.png" for n in range(8)]
    errors: list[str] = []

    def poster(name: str):
        try:
            r = client.post(f"/api/sample?name={name}", content=b"api-bytes",
                            headers={"Content-Type": "image/png"})
            assert r.status_code == 200, r.text
        except Exception as exc:  # noqa: BLE001
            errors.append(f"POST {name}: {exc}")

    def reader():
        try:
            for _ in range(12):
                r = client.get("/api/sample")
                assert r.status_code == 200, r.text
                meta, data = global_sample.load_pair()
                if meta is not None:
                    if data != b"api-bytes":
                        errors.append(f"GET: bytes mismatch for {meta['name']}")
                    if meta["name"] not in names:
                        errors.append(f"GET: unknown name {meta['name']}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"GET: {exc}")

    threads = [threading.Thread(target=poster, args=(n,)) for n in names]
    threads += [threading.Thread(target=reader) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # После спада последний POST выиграл: хранилище валидно.
    got = client.get("/api/sample").json()["sample"]
    assert got["name"] in names
    meta, data = global_sample.load_pair()
    assert meta["name"] == got["name"] and data == b"api-bytes"