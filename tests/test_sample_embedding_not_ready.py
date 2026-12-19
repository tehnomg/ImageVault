"""Поиск во время индексирования: состояние «у образца нет embedding».

Проверяют контракт приоритета 1:
- поиск по образцу без вектора отдаёт 409 с кодом embedding_not_ready
  (а не generic-conflict);
- поиск по частично проиндексированной библиотеке работает по готовым
  векторам и не включает необработанные изображения;
- одиночная повторная постановка изображения в очередь не создаёт дублей
  заданий, а пакетный запрос всегда даёт одно задание со всем списком;
- недоступный embedding-сервер отдаёт 503 с кодом unavailable.
"""
import json
import uuid
from unittest.mock import patch

import numpy as np

from core import embeddings, fingerprints
from core.embeddings import EmbeddingClient, EmbeddingProtocolError
from database import repository as repo
from tests.util import find_image, register_and_scan


def _add_current_embedding(client, image_id: str) -> None:
    """Вставить актуальный (не stale) вектор для изображения с реальным sha256."""
    catalog = client.app.state.catalog
    cfg = catalog.cfg
    conn = client.app.state.db.conn()
    source_sha = fingerprints.sha256_file(catalog.image_file(image_id))
    vector = np.zeros(int(cfg.embedding_dimension), dtype=np.float32)
    vector[0] = 1.0
    conn.execute(
        "INSERT INTO image_embeddings "
        "(id,image_id,model_id,model_revision,backend,vector_dim,vector_dtype,"
        "vector_data,normalized,preprocess_version,prompt_version,source_sha256,stale) "
        "VALUES (?,?,?,?,?,?,?,?,1,?,?,?,0)",
        (
            uuid.uuid4().hex, image_id, cfg.embedding_model_id,
            cfg.embedding_model_revision, cfg.embedding_backend,
            int(cfg.embedding_dimension), "float32",
            vector.astype("<f4").tobytes(),
            embeddings.IMAGE_PREPROCESS_VERSION, embeddings.IMAGE_PROMPT_VERSION,
            source_sha,
        ),
    )


def test_similar_without_embedding_returns_not_ready_code(client, sample):
    register_and_scan(client, sample)
    image = find_image(client, "solid.png")

    response = client.get(f"/api/images/{image['id']}/similar")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "embedding_not_ready"
    assert body["message"]


def test_partial_index_similar_search_uses_ready_vectors_only(client, sample):
    register_and_scan(client, sample)
    sample_image = find_image(client, "solid.png")
    ready_image = find_image(client, "gradient.png")
    unindexed_image = find_image(client, "noise.png")
    _add_current_embedding(client, sample_image["id"])
    _add_current_embedding(client, ready_image["id"])

    response = client.get(f"/api/images/{sample_image['id']}/similar")

    assert response.status_code == 200
    items = response.json()["items"]
    ids = [item["image_id"] for item in items]
    assert ready_image["id"] in ids
    assert unindexed_image["id"] not in ids
    assert sample_image["id"] not in ids  # образец исключён из собственной выдачи


def test_partial_index_semantic_search_uses_ready_vectors_only(client, sample):
    register_and_scan(client, sample)
    indexed_image = find_image(client, "solid.png")
    unindexed_image = find_image(client, "noise.png")
    _add_current_embedding(client, indexed_image["id"])

    def fake_query(self, query):
        vector = np.zeros(int(self.dimension), dtype=np.float32)
        vector[0] = 1.0
        return vector

    # embed_query вызывается на новом клиенте на каждый запрос, поэтому
    # подмена метода класса действует; embed_image остаётся заглушённым fixtures.
    with patch.object(EmbeddingClient, "embed_query", fake_query):
        response = client.get("/api/semantic/search", params={"q": "what is this"})

    assert response.status_code == 200
    ids = [item["image_id"] for item in response.json()["items"]]
    assert indexed_image["id"] in ids
    assert unindexed_image["id"] not in ids


def test_repeated_enqueue_does_not_duplicate_job(client, sample):
    register_and_scan(client, sample)
    conn = client.app.state.db.conn()
    repo.set_setting(conn, "queue_paused", True)
    catalog = client.app.state.catalog
    image = find_image(client, "solid.png")
    other = find_image(client, "gradient.png")
    extra = find_image(client, "noise.png")

    def active_count():
        return conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE kind='embedding_images' "
            "AND status IN ('pending','running')"
        ).fetchone()["n"]

    def payload_ids(job_id):
        row = conn.execute(
            "SELECT payload_json FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        return json.loads(row["payload_json"])["image_ids"]

    # Одиночный запрос идемпотентен: повторная постановка того же изображения
    # возвращает id уже активного задания, дубль не создаётся.
    first = catalog.request_embedding_images([image["id"]])
    second = catalog.request_embedding_images([image["id"]])
    assert first == second
    # Активных заданий ровно одно (завершённые автоматические задания скана
    # дедупликацию не интересует).
    assert active_count() == 1

    # Пакет, где изображения находятся в РАЗНЫХ активных заданиях, создаёт
    # одно новое задание со всем переданным списком (один запрос — одно
    # задание, покрывающее все изображения).
    other_job = catalog.request_embedding_images([other["id"]])
    assert other_job != first
    batch = catalog.request_embedding_images([image["id"], other["id"]])
    assert batch != first
    assert batch != other_job
    assert payload_ids(batch) == [image["id"], other["id"]]

    # Пакет «уже queued + новое изображение» тоже создаёт одно задание со
    # всем списком — частичного отсеивания внутри пакета больше нет.
    mixed = catalog.request_embedding_images([image["id"], extra["id"]])
    assert mixed != first
    assert mixed != other_job
    assert mixed != batch
    assert payload_ids(mixed) == [image["id"], extra["id"]]
    assert active_count() == 4

    # После завершения заданий изображение снова может быть поставлено
    # в очередь — создаётся новое задание.
    conn.execute(
        "UPDATE jobs SET status='completed' WHERE kind='embedding_images'")
    fourth = catalog.request_embedding_images([image["id"]])
    assert fourth != first
    assert fourth != other_job
    assert fourth != batch
    assert fourth != mixed
    assert payload_ids(fourth) == [image["id"]]


def test_semantic_search_server_down_returns_unavailable_code(client):
    def server_down(self, query):
        raise EmbeddingProtocolError("embedding server is down")

    with patch.object(EmbeddingClient, "embed_query", server_down):
        response = client.get("/api/semantic/search", params={"q": "test"})

    assert response.status_code == 503
    assert response.json()["error"] == "unavailable"