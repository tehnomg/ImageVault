# Semantic search and analysis data foundation

The versioned SQLite migration chain (`database/migrations/0001–0003`) defines typed storage for derived image data. `database/schema.sql` is retained unchanged only to recognize databases created by the former canonical-schema development build; do not edit it or use it for new schema changes. Migrations do not run AI/OCR during initial scanning and do not modify source files.

## Existing structures

- `images`: canonical file and technical metadata.
- `fingerprints`, `duplicate_groups`, `duplicate_members`: duplicate-detection storage.
- `analyses`: provenance-bearing general analysis records.
- `tags`, `tag_synonyms`, `image_tags`: user-facing and machine-generated tags.
- `images_fts`: existing full-text index for descriptions and metadata.

## Embeddings

An embedding is identified by image, model ID/revision, preprocessing version, and
prompt version. Prompt version is part of the uniqueness key: changing the text
instruction must not silently overwrite an embedding created under another prompt.

Only float32 and float16 are accepted initially. int8 is deliberately deferred until
the schema also stores and validates quantization scale/zero-point metadata. Vectors
are little-endian contiguous IEEE-754 values and their BLOB length is constrained by
dimension and dtype. The EmbeddingGemma-2 client uses 768 dimensions and stores normalized little-endian float32 vectors.

Every vector stores the SHA-256 of the exact source file. A derived result is usable
only when it is not stale AND its source hash matches the current file hash. File
size/mtime are scan hints, not proof of content identity. The processing service must
hash the source before deriving data and verify it again before committing results;
search must exclude stale results and verify source freshness before returning a hit.
This avoids trusting a stale cache after same-size/same-timestamp file replacement.

The embedding server is external and configured by the user with
`LlamaServerLauncher_win_x64-1.0.exe`. ImageVault must not start, configure, or
rewrite its launch settings. The verified integration contract is
`POST /v1/embeddings`; image data is nested in `input[].content[]` as an
`image_url` data URL. Text queries use the prefix
`task: search result | query: ...`. Do not use the `/embedding` endpoint or
`image_data`: previous tests showed that path could silently return text-only vectors.

## EmbeddingGemma-2 client

The client talks only to a user-started local llama.cpp server. It never launches the
server or edits Launcher settings. The known working setup is llama.cpp build `b12864`
with `mmproj-embeddinggemma-2-BF16.gguf`, started by
`LlamaServerLauncher_win_x64-1.0.exe`.

Configuration in `data/config.json`:
- `embedding_api_base`: server origin without `/v1`; default
  `http://127.0.0.1:8791`. Set it to the actual host/port configured in Launcher.
- `embedding_model_id`: defaults to `embeddinggemma-2`.
- `embedding_model_revision`: change this when the model weights/quantization change;
  different revisions are never mixed in one search.
- `embedding_dimension`: 768; `embedding_timeout_seconds`: 120.
- `embedding_backend`: provenance label, defaults to `llama.cpp-b12864`.

The endpoint is `POST /v1/embeddings`. Text queries are sent as the string
`task: search result | query: ...`. Image requests use the verified nested form:
`input[0].content[0].type = image_url` and
`input[0].content[0].image_url.url = data:image/png;base64,...`.
The response vector is read from `data[0].embedding`. The client checks dimension and
finite values, then L2-normalizes the vector. The old `/embedding` + `image_data`
form is intentionally not used because it previously returned text-only vectors.

Images are EXIF-corrected, converted to RGB PNG and capped at 2048 px on the longest
side before encoding. The source file itself is never changed. Only loopback HTTP(S)
addresses are accepted; no remote embedding service is contacted.

API:
- `GET /api/embeddings/status` sends a small query to verify the configured server.
- `POST /api/embeddings/images` with `{"image_ids":["..."]}` queues selected images
  (up to 500).
- `POST /api/roots/{root_id}/embeddings` queues one registered root.
- `GET /api/semantic/search?q=...` embeds the text query and performs exact cosine
  search over vectors for the configured model/revision. No ANN index is used yet.

Image embeddings are background jobs. Each vector stores the source SHA-256; the file
is hashed before and after embedding. Search verifies online source files again and
marks stale vectors unusable. Offline-volume results can be returned as unverified
cached hits. The server must be running before embedding jobs or semantic searches.

## Image-to-image search

Two paths share the same exact-cosine ranking and the configured embedding profile:

- `GET /api/images/{image_id}/similar?limit=24` reuses the current stored vector for a catalog image. It excludes the query image itself, verifies the source SHA-256, and makes no embedding-server request. If the vector is missing or stale, the API returns a conflict and asks the caller to run the image embedding job first.
- `POST /api/semantic/by-image?limit=24` accepts one raw image in the request body with an `image/*` content type. The upload is capped at 20 MiB, normalized through the same EXIF/RGB/PNG/max-2048 pipeline, and embedded once. The endpoint does not persist the uploaded file or its vector.

Both endpoints search only vectors matching the active model/revision/dimension/preprocessing/prompt profile. Online candidates are source-hash verified; offline-volume hits are marked unverified. Results use the same `score` and `source_verified` fields as text semantic search.

## Classifications

Classifications are multi-label and scoped by taxonomy. An image may simultaneously
be a screenshot, contain a document, and depict a car. Each row records provenance,
confidence, model revision, source hash, and stale state. User-authored labels survive
source changes; derived labels become stale.

## OCR

OCR runs retain engine/version, language, confidence, source hash, status and stale
state. FTS5 indexes only completed, non-stale OCR text. Multiple OCR engines/versions
can coexist. The first adapter is optional local Tesseract; see `docs/OCR.md`.

## Processing policy

- Initial catalog scan stays lightweight.
- The first OCR adapter is optional local Tesseract; it is not installed or launched automatically by ImageVault.
- OCR, classification, fingerprints and embeddings run as cancellable background jobs.
- Model/preprocessing/prompt profiles remain distinct.
- Large crops are rejected as new images; small edge trims are provisionally tolerated up to the configured overlap threshold.
- No automatic deletion or modification of originals.
- No ANN index until exact search is benchmarked at realistic catalog sizes.

### Image search resource safeguards

Image uploads are capped at 20 MiB and decoded images are capped at 50 million pixels before EXIF transpose or RGB conversion. The async upload route streams the request body and sends embedding/decode/ranking work to FastAPI's thread pool.

Vector ranking reads stored vectors from SQLite in bounded batches and performs batched NumPy cosine scoring. Equal scores are ordered deterministically by image ID. It does not open or hash every original image. Source SHA-256 is checked only for a bounded candidate window (up to four times the requested page, capped at 800); the API reports both the candidate-window capacity and the number of online source files actually checked. If a temporary source-volume loss marks an embedding stale, a later fingerprint job can restore it without re-embedding only when the current source hash, stored embedding source hash, and active embedding profile all match.
