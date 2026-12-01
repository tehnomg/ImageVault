# Semantic search data foundation

This document describes the additive schema introduced by migration 0003.
It does not enable AI processing during scanning and does not change source files.

## Existing structures reused

- `images`: canonical file and technical metadata.
- `fingerprints` / `duplicate_groups` / `duplicate_members`: exact and visual duplicate work.
- `analyses`: provenance-bearing general analysis records.
- `tags` / `tag_synonyms` / `image_tags`: controlled and user-facing tags.
- `images_fts`: existing full-text index for descriptions and related metadata.

These structures remain intact. Migration 0003 adds dedicated storage where the existing schema has no suitable typed representation.

## New tables

### `image_embeddings`

One cached image vector per image, model identity/revision, and preprocessing version.
The vector is stored as a BLOB with an explicit dtype and dimension. Float32 vectors
use contiguous little-endian IEEE-754 values; float16 and int8 are also represented
explicitly. The byte-length constraint prevents malformed vectors from entering the DB.

The source SHA-256 binds the vector to the exact source file content. A changed image
marks the cached vector stale; stale vectors must never participate in search. A fresh
run for the same model/preprocessing profile replaces the stale result. Model/revision,
preprocessing version, prompt version, dimension, and normalization state are recorded
so incompatible vector spaces are never compared accidentally.

Text query vectors are transient and are not stored as image embeddings. The embedding
server remains an external service configured by the user through
`LlamaServerLauncher_win_x64-1.0.exe`; ImageVault will consume its API and will not
start or configure llama.cpp itself.

The existing verified integration contract is llama.cpp's OpenAI-compatible
`POST /v1/embeddings` endpoint. Image input must be nested inside
`input[].content[]` as an `image_url` part whose URL is a data URL. The previously
tested text-query prefix is `task: search result | query: ...`; image inputs are sent
without that text prefix. The tested full output is 768 dimensions. Keep all 768
dimensions as the initial stored/search representation; optional truncation to 256 or
128 with L2 renormalization is a later measured optimization, not a schema assumption.

Do not substitute llama.cpp's `/embedding` endpoint with an `image_data` field:
prior tests showed that this path could silently produce text-only embeddings, making
different images return identical vectors.

### `image_classifications`

Multi-label classifications, separated by taxonomy. For example, `image_type/screenshot`
and `content_type/document` can coexist. Each result records its source, confidence,
model provenance when AI-generated, source-file hash, and stale state. User labels are
not overwritten by model output.

### `image_ocr` and `image_ocr_fts`

OCR runs are retained with engine/version, language, confidence, source hash, status,
and stale state. The FTS5 index is maintained by SQLite triggers and indexes only
completed, non-stale OCR text. Multiple OCR engines or versions can coexist.

## Processing policy

- Initial catalog scan remains lightweight: no embedding, classification, or OCR work.
- Analysis is performed by explicit, cancellable background jobs.
- Reprocessing with a new model/version creates a distinct result rather than silently
  mixing vector spaces or overwriting provenance.
- Changed source files invalidate derived results by hash/stale state.
- Deletion of catalog rows cascades to derived records; original files are untouched.

## Not included in this migration

- No vector ANN index (HNSW/IVF). First validate exact cosine search and measured scale.
- No llama.cpp process management or launcher configuration.
- No embedding/OCR/classification job handlers or API endpoints yet.
- No UI changes yet.
