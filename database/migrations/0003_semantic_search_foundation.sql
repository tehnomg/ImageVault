-- Semantic-search data foundation.
-- Existing catalog rows and source files are not modified by this migration.

CREATE TABLE IF NOT EXISTS image_classifications (
  id             TEXT PRIMARY KEY,
  image_id       TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  taxonomy       TEXT NOT NULL,
  label          TEXT NOT NULL,
  source         TEXT NOT NULL CHECK(source IN ('user','rule','ai','import')),
  confidence     REAL CHECK(confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
  model_id       TEXT,
  model_revision TEXT,
  source_sha256  TEXT,
  stale          INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)),
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  CHECK((source = 'ai' AND model_id IS NOT NULL) OR
        (source != 'ai' AND model_id IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ic_identity
  ON image_classifications(
    image_id, taxonomy, label, source,
    COALESCE(model_id, ''), COALESCE(model_revision, '')
  );
CREATE INDEX IF NOT EXISTS ix_ic_image ON image_classifications(image_id, stale);
CREATE INDEX IF NOT EXISTS ix_ic_lookup ON image_classifications(taxonomy, label, stale);

CREATE TABLE IF NOT EXISTS image_ocr (
  id             TEXT PRIMARY KEY,
  image_id       TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  engine         TEXT NOT NULL,
  engine_version TEXT,
  language       TEXT,
  text_content   TEXT NOT NULL DEFAULT '',
  confidence     REAL CHECK(confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
  source_sha256  TEXT,
  status         TEXT NOT NULL DEFAULT 'completed'
                 CHECK(status IN ('completed','failed','uncertain')),
  error          TEXT,
  stale          INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)),
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_ocr_image ON image_ocr(image_id, stale, created_at);
CREATE INDEX IF NOT EXISTS ix_ocr_engine ON image_ocr(engine, engine_version);

CREATE VIRTUAL TABLE IF NOT EXISTS image_ocr_fts USING fts5(
  ocr_id UNINDEXED,
  image_id UNINDEXED,
  text_content,
  tokenize = "unicode61 remove_diacritics 2"
);
CREATE TRIGGER IF NOT EXISTS trg_ocr_fts_insert AFTER INSERT ON image_ocr
WHEN NEW.status = 'completed' AND NEW.stale = 0
BEGIN
  INSERT INTO image_ocr_fts(ocr_id, image_id, text_content)
  VALUES (NEW.id, NEW.image_id, NEW.text_content);
END;
CREATE TRIGGER IF NOT EXISTS trg_ocr_fts_delete AFTER DELETE ON image_ocr
BEGIN
  DELETE FROM image_ocr_fts WHERE ocr_id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_ocr_fts_update AFTER UPDATE ON image_ocr
BEGIN
  DELETE FROM image_ocr_fts WHERE ocr_id = OLD.id;
  INSERT INTO image_ocr_fts(ocr_id, image_id, text_content)
  SELECT NEW.id, NEW.image_id, NEW.text_content
  WHERE NEW.status = 'completed' AND NEW.stale = 0;
END;

CREATE TABLE IF NOT EXISTS image_embeddings (
  id                 TEXT PRIMARY KEY,
  image_id           TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  model_id            TEXT NOT NULL,
  model_revision      TEXT NOT NULL DEFAULT '',
  backend             TEXT,
  vector_dim          INTEGER NOT NULL CHECK(vector_dim > 0),
  vector_dtype        TEXT NOT NULL DEFAULT 'float32'
                      CHECK(vector_dtype IN ('float32','float16')),
  vector_data         BLOB NOT NULL,
  normalized          INTEGER NOT NULL DEFAULT 1 CHECK(normalized IN (0,1)),
  preprocess_version  TEXT NOT NULL,
  prompt_version      TEXT NOT NULL DEFAULT '',
  source_sha256       TEXT NOT NULL CHECK(length(source_sha256) = 64),
  stale               INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)),
  created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  CHECK(
    (vector_dtype = 'float32' AND length(vector_data) = vector_dim * 4) OR
    (vector_dtype = 'float16' AND length(vector_data) = vector_dim * 2)
  ),
  UNIQUE(image_id, model_id, model_revision, preprocess_version, prompt_version)
);
CREATE INDEX IF NOT EXISTS ix_embeddings_model
  ON image_embeddings(model_id, model_revision, vector_dim, preprocess_version, prompt_version);
CREATE INDEX IF NOT EXISTS ix_embeddings_image
  ON image_embeddings(image_id);
CREATE INDEX IF NOT EXISTS ix_embeddings_current
  ON image_embeddings(model_id, model_revision, stale, vector_dim);
