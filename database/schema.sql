-- ImageVault canonical development schema.
-- Fresh database bootstrap only. This file is the single source of truth.
-- During development, change this schema directly and recreate disposable test databases.

-- Core catalog, file metadata, jobs and duplicate candidate tables
CREATE TABLE IF NOT EXISTS volumes (
  id            TEXT PRIMARY KEY,
  marker_uuid   TEXT,
  volume_guid   TEXT,
  fs_serial     TEXT,
  label         TEXT,
  fs_type       TEXT,
  media_type    TEXT,
  anchor        TEXT,
  status        TEXT NOT NULL DEFAULT 'offline' CHECK(status IN ('online','offline')),
  first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  last_seen_at  TEXT,
  last_scan_at  TEXT,
  identity_warning TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_volumes_marker ON volumes(marker_uuid) WHERE marker_uuid IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_volumes_guid   ON volumes(volume_guid);
CREATE INDEX IF NOT EXISTS ix_volumes_serial ON volumes(fs_serial);

CREATE TABLE IF NOT EXISTS roots (
  id              TEXT PRIMARY KEY,
  volume_id       TEXT NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
  relative_path   TEXT NOT NULL,
  exclusions_json TEXT NOT NULL DEFAULT '[]',
  enabled         INTEGER NOT NULL DEFAULT 1,
  last_scan_at    TEXT,
  UNIQUE(volume_id, relative_path)
);

CREATE TABLE IF NOT EXISTS images (
  id            TEXT PRIMARY KEY,
  volume_id     TEXT NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
  relative_path TEXT NOT NULL,
  filename      TEXT NOT NULL,
  extension     TEXT NOT NULL,
  file_size     INTEGER,
  mtime_ns      INTEGER,
  width         INTEGER,
  height        INTEGER,
  format        TEXT,
  mode          TEXT,
  exif_json     TEXT,
  orientation   INTEGER DEFAULT 1,
  created_at_fs TEXT,
  scanned_at    TEXT,
  scan_status   TEXT NOT NULL DEFAULT 'ok' CHECK(scan_status IN ('ok','corrupt','missing')),
  UNIQUE(volume_id, relative_path)
);
CREATE INDEX IF NOT EXISTS ix_images_filename ON images(filename);
CREATE INDEX IF NOT EXISTS ix_images_size     ON images(file_size);
CREATE INDEX IF NOT EXISTS ix_images_status   ON images(volume_id, scan_status);

CREATE TABLE IF NOT EXISTS fingerprints (
  image_id     TEXT PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
  sha256       TEXT,
  pixel_hash   TEXT,
  pixel_width  INTEGER,
  pixel_height INTEGER,
  pixel_mode   TEXT,
  phash        INTEGER,
  dhash        INTEGER,
  algo_version INTEGER NOT NULL DEFAULT 1,
  computed_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_fp_sha   ON fingerprints(sha256);
CREATE INDEX IF NOT EXISTS ix_fp_pixel ON fingerprints(pixel_hash);
CREATE INDEX IF NOT EXISTS ix_fp_phash ON fingerprints(phash);
CREATE INDEX IF NOT EXISTS ix_fp_dhash ON fingerprints(dhash);

CREATE TABLE IF NOT EXISTS duplicate_groups (
  id                 TEXT PRIMARY KEY,
  kind               TEXT NOT NULL CHECK(kind IN ('byte','pixel','visual')),
  params_json        TEXT,
  status             TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved','ignored')),
  preferred_image_id TEXT REFERENCES images(id) ON DELETE SET NULL,
  created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at         TEXT
);
CREATE TABLE IF NOT EXISTS duplicate_members (
  group_id    TEXT NOT NULL REFERENCES duplicate_groups(id) ON DELETE CASCADE,
  image_id    TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  similarity  REAL,
  metrics_json TEXT,
  PRIMARY KEY(group_id, image_id)
);
CREATE INDEX IF NOT EXISTS ix_dm_image ON duplicate_members(image_id);

CREATE TABLE IF NOT EXISTS analyses (
  id             TEXT PRIMARY KEY,
  image_id       TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  profile        TEXT NOT NULL,
  schema_version INTEGER NOT NULL DEFAULT 1,
  model          TEXT,
  backend        TEXT,
  prompt_version TEXT,
  source_sha256  TEXT,
  status         TEXT NOT NULL CHECK(status IN ('completed','failed','uncertain')),
  result_json    TEXT,
  error          TEXT,
  stale          INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_analyses_image ON analyses(image_id, profile, created_at);

CREATE TABLE IF NOT EXISTS tags (
  id        INTEGER PRIMARY KEY,
  canonical TEXT NOT NULL UNIQUE,
  category  TEXT
);
CREATE TABLE IF NOT EXISTS tag_synonyms (
  id      INTEGER PRIMARY KEY,
  tag_id  INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  synonym TEXT NOT NULL,
  lang    TEXT NOT NULL DEFAULT 'ru',
  UNIQUE(tag_id, synonym, lang)
);
CREATE INDEX IF NOT EXISTS ix_syn ON tag_synonyms(synonym);
CREATE TABLE IF NOT EXISTS image_tags (
  image_id   TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  tag_id     INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  source     TEXT NOT NULL DEFAULT 'ai' CHECK(source IN ('ai','user','import')),
  confidence REAL,
  PRIMARY KEY(image_id, tag_id)
);

CREATE TABLE IF NOT EXISTS videos (
  id                    TEXT PRIMARY KEY,
  volume_id             TEXT NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
  relative_path         TEXT NOT NULL,
  filename              TEXT NOT NULL,
  extension             TEXT NOT NULL,
  file_size             INTEGER,
  mtime_ns              INTEGER,
  duration_s            REAL,
  width                 INTEGER,
  height                INTEGER,
  fps                   REAL,
  video_codec           TEXT,
  audio_codec           TEXT,
  bitrate               INTEGER,
  audio_streams_json    TEXT,
  created_at_fs         TEXT,
  sha256                TEXT,
  sidecar_relative_path TEXT,
  index_status          TEXT NOT NULL DEFAULT 'pending'
                        CHECK(index_status IN ('pending','indexed','failed','missing','stale')),
  ffprobe_status        TEXT NOT NULL DEFAULT 'pending'
                        CHECK(ffprobe_status IN ('pending','ok','unavailable','failed')),
  poster_status         TEXT NOT NULL DEFAULT 'pending'
                        CHECK(poster_status IN ('pending','ready','unavailable','failed','stale')),
  scanned_at            TEXT,
  UNIQUE(volume_id, relative_path)
);
CREATE TABLE IF NOT EXISTS video_frames (
  id            TEXT PRIMARY KEY,
  video_id      TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  ts_ms         INTEGER NOT NULL,
  relative_path TEXT NOT NULL,
  width         INTEGER,
  height        INTEGER,
  kind          TEXT NOT NULL DEFAULT 'interval'
                CHECK(kind IN ('first','interval','scene','manual','poster')),
  description   TEXT,
  UNIQUE(video_id, ts_ms)
);
CREATE INDEX IF NOT EXISTS ix_vf_video ON video_frames(video_id, ts_ms);
CREATE UNIQUE INDEX IF NOT EXISTS ux_vf_poster ON video_frames(video_id) WHERE kind = 'poster';
CREATE TABLE IF NOT EXISTS video_analyses (
  id             TEXT PRIMARY KEY,
  video_id       TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  frame_id       TEXT REFERENCES video_frames(id) ON DELETE CASCADE,
  profile        TEXT NOT NULL,
  model          TEXT,
  backend        TEXT,
  prompt_version TEXT,
  status         TEXT NOT NULL,
  result_json    TEXT,
  error          TEXT,
  stale          INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS jobs (
  id               TEXT PRIMARY KEY,
  kind             TEXT NOT NULL,
  payload_json     TEXT NOT NULL DEFAULT '{}',
  status           TEXT NOT NULL DEFAULT 'pending'
                   CHECK(status IN ('pending','running','completed','failed','cancelled')),
  priority         INTEGER NOT NULL DEFAULT 0,
  progress         REAL,
  progress_msg     TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  pause_requested  INTEGER NOT NULL DEFAULT 0,
  claimed_by       TEXT,
  error            TEXT,
  result_json      TEXT,
  created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  started_at       TEXT,
  heartbeat_at     TEXT,
  finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_jobs_claim ON jobs(status, priority DESC, created_at);

CREATE TABLE IF NOT EXISTS file_actions (
  id                TEXT PRIMARY KEY,
  image_id          TEXT REFERENCES images(id) ON DELETE SET NULL,
  video_id          TEXT REFERENCES videos(id) ON DELETE SET NULL,
  volume_id         TEXT REFERENCES volumes(id) ON DELETE SET NULL,
  action            TEXT NOT NULL CHECK(action IN
                    ('mark_delete','unmark_delete','quarantine','restore','final_delete')),
  src_relative_path TEXT NOT NULL,
  dst_relative_path TEXT,
  sha256            TEXT,
  status            TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','done','failed','cancelled')),
  actor             TEXT NOT NULL DEFAULT 'user' CHECK(actor IN ('user','api','mcp')),
  details_json      TEXT,
  created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  executed_at       TEXT
);
CREATE INDEX IF NOT EXISTS ix_fa_image ON file_actions(image_id, created_at);

CREATE TABLE IF NOT EXISTS settings (
  key        TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- images_fts (legacy, never populated) is replaced by metadata_fts below:
-- prompt search over normalized fields for both media types, kept in sync
-- by triggers on the metadata projections (audit v2 D8).

-- Authentication sessions
CREATE TABLE IF NOT EXISTS auth_sessions (
  id           TEXT PRIMARY KEY,
  created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  expires_at   TEXT NOT NULL,
  last_seen_at TEXT,
  user_agent   TEXT
);
CREATE INDEX IF NOT EXISTS ix_sessions_expires ON auth_sessions(expires_at);


-- OCR, semantic embeddings and multi-label classifications
-- Semantic-search data foundation.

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
  source_sha256  TEXT NOT NULL CHECK(length(source_sha256) = 64),
  status         TEXT NOT NULL DEFAULT 'completed'
                 CHECK(status IN ('completed','failed','uncertain')),
  error          TEXT,
  stale          INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)),
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_ocr_image ON image_ocr(image_id, stale, created_at);
CREATE INDEX IF NOT EXISTS ix_ocr_engine ON image_ocr(engine, engine_version);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ocr_profile
  ON image_ocr(image_id, engine, COALESCE(engine_version, ''), COALESCE(language, ''));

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

-- Pairwise full-resolution duplicate confirmation results
-- Pairwise full-resolution duplicate confirmation results.
-- A pair is never inferred transitively; each ordered pair carries its own evidence.

CREATE TABLE IF NOT EXISTS duplicate_confirmations (
  id                 TEXT PRIMARY KEY,
  left_image_id      TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  right_image_id     TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  left_sha256        TEXT NOT NULL CHECK(length(left_sha256) = 64),
  right_sha256       TEXT NOT NULL CHECK(length(right_sha256) = 64),
  outcome            TEXT NOT NULL CHECK(outcome IN ('confirmed','rejected','uncertain')),
  method             TEXT NOT NULL,
  confidence         REAL NOT NULL CHECK(confidence >= 0.0 AND confidence <= 1.0),
  overlap_fraction   REAL CHECK(overlap_fraction IS NULL OR
                                (overlap_fraction >= 0.0 AND overlap_fraction <= 1.0)),
  inliers            INTEGER NOT NULL DEFAULT 0 CHECK(inliers >= 0),
  good_matches       INTEGER NOT NULL DEFAULT 0 CHECK(good_matches >= 0),
  reason             TEXT NOT NULL DEFAULT '',
  algorithm_version  INTEGER NOT NULL,
  stale              INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)),
  checked_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  CHECK(left_image_id < right_image_id),
  UNIQUE(left_image_id, right_image_id)
);
CREATE INDEX IF NOT EXISTS ix_duplicate_confirmations_current
  ON duplicate_confirmations(stale, outcome, algorithm_version);
CREATE INDEX IF NOT EXISTS ix_duplicate_confirmations_right
  ON duplicate_confirmations(right_image_id, stale);


-- Hash of the exact canonical schema used to create this disposable database.
CREATE TABLE IF NOT EXISTS schema_state (
  singleton    INTEGER PRIMARY KEY CHECK(singleton = 1),
  schema_sha256 TEXT NOT NULL CHECK(length(schema_sha256) = 64),
  created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- ============================================================================
-- Metadata infrastructure (Architecture Specification v1.0 §3, audit v2 D4-D8).
-- No migrations: this section is part of the canonical schema from day one.
-- ============================================================================

-- Content-addressed raw storage for metadata sources larger than the inline
-- threshold (256 KiB, see core/metadata/limits.py). No ref_count: garbage
-- collection checks real references from the metadata sources tables.
CREATE TABLE IF NOT EXISTS metadata_blobs (
  sha256      TEXT PRIMARY KEY CHECK(length(sha256) = 64),
  size        INTEGER NOT NULL CHECK(size > 262144),
  status      TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','deleting')),
  created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS image_metadata_sources (
  id             TEXT PRIMARY KEY,
  image_id       TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  source_type    TEXT NOT NULL
                 CHECK(source_type IN ('exif','xmp','png_text','jpeg_app','webp_meta',
                                       'icc','a1111','comfyui_prompt','comfyui_workflow',
                                       'sidecar_wangp','other')),
  source_origin  TEXT NOT NULL CHECK(source_origin IN ('embedded','sidecar')),
  locator        TEXT NOT NULL,
  occurrence     INTEGER NOT NULL DEFAULT 0 CHECK(occurrence >= 0),
  raw_size       INTEGER NOT NULL CHECK(raw_size >= 0),
  raw_sha256     TEXT NOT NULL CHECK(length(raw_sha256) = 64),
  raw_inline     BLOB,
  blob_sha256    TEXT REFERENCES metadata_blobs(sha256) ON DELETE RESTRICT,
  parser_name    TEXT,
  parser_version TEXT,
  parse_status   TEXT NOT NULL DEFAULT 'pending'
                 CHECK(parse_status IN ('pending','ok','partial','failed',
                                        'unsupported_format','limit_exceeded')),
  source_status  TEXT NOT NULL DEFAULT 'ok'
                 CHECK(source_status IN ('ok','missing','stale','failed')),
  checked_at     TEXT,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(image_id, source_type, locator, occurrence),
  CHECK((raw_inline IS NULL) <> (blob_sha256 IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_ims_image ON image_metadata_sources(image_id, source_status);
CREATE INDEX IF NOT EXISTS ix_ims_blob  ON image_metadata_sources(blob_sha256);

CREATE TABLE IF NOT EXISTS video_metadata_sources (
  id             TEXT PRIMARY KEY,
  video_id       TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  source_type    TEXT NOT NULL
                 CHECK(source_type IN ('mp4_tag','webm_tag','sidecar_wangp',
                                       'comfyui_prompt','comfyui_workflow','civitai',
                                       'comment','other')),
  source_origin  TEXT NOT NULL CHECK(source_origin IN ('embedded','sidecar')),
  locator        TEXT NOT NULL,
  occurrence     INTEGER NOT NULL DEFAULT 0 CHECK(occurrence >= 0),
  raw_size       INTEGER NOT NULL CHECK(raw_size >= 0),
  raw_sha256     TEXT NOT NULL CHECK(length(raw_sha256) = 64),
  raw_inline     BLOB,
  blob_sha256    TEXT REFERENCES metadata_blobs(sha256) ON DELETE RESTRICT,
  parser_name    TEXT,
  parser_version TEXT,
  parse_status   TEXT NOT NULL DEFAULT 'pending'
                 CHECK(parse_status IN ('pending','ok','partial','failed',
                                        'unsupported_format','limit_exceeded')),
  source_status  TEXT NOT NULL DEFAULT 'ok'
                 CHECK(source_status IN ('ok','missing','stale','failed')),
  checked_at     TEXT,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(video_id, source_type, locator, occurrence),
  CHECK((raw_inline IS NULL) <> (blob_sha256 IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_vms_video ON video_metadata_sources(video_id, source_status);
CREATE INDEX IF NOT EXISTS ix_vms_blob  ON video_metadata_sources(blob_sha256);

-- Normalized projections: one row per media item. Technical video fields
-- stay in `videos`; projections hold generated metadata only.
CREATE TABLE IF NOT EXISTS image_metadata (
  image_id              TEXT PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
  prompt                TEXT,
  negative_prompt       TEXT,
  seed_text             TEXT,
  seed_int              INTEGER,
  steps                 INTEGER,
  cfg_scale             REAL,
  resolution_width      INTEGER,
  resolution_height     INTEGER,
  model                 TEXT,
  model_provider        TEXT,
  generator_application TEXT,
  exif_software         TEXT,
  origin_marker         TEXT,
  settings_version      TEXT,
  generated_at          TEXT,
  captured_at           TEXT,
  modified_at           TEXT,
  container_created_at  TEXT,
  filesystem_created_at TEXT,
  filesystem_time_kind  TEXT CHECK(filesystem_time_kind IN ('creation','modification','unknown')),
  sort_date             TEXT,
  sort_date_source      TEXT,
  batch_size            INTEGER,
  loras_json            TEXT,
  extra_json            TEXT,
  field_sources_json    TEXT,
  parser_name           TEXT,
  parser_version        TEXT,
  updated_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS video_metadata (
  video_id              TEXT PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
  prompt                TEXT,
  negative_prompt       TEXT,
  seed_text             TEXT,
  seed_int              INTEGER,
  steps                 INTEGER,
  cfg_scale             REAL,
  resolution_width      INTEGER,
  resolution_height     INTEGER,
  model                 TEXT,
  model_provider        TEXT,
  generator_application TEXT,
  exif_software         TEXT,
  origin_marker         TEXT,
  settings_version      TEXT,
  generated_at          TEXT,
  captured_at           TEXT,
  modified_at           TEXT,
  container_created_at  TEXT,
  filesystem_created_at TEXT,
  filesystem_time_kind  TEXT CHECK(filesystem_time_kind IN ('creation','modification','unknown')),
  sort_date             TEXT,
  sort_date_source      TEXT,
  batch_size            INTEGER,
  loras_json            TEXT,
  extra_json            TEXT,
  field_sources_json    TEXT,
  parser_name           TEXT,
  parser_version        TEXT,
  updated_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Conflicts as relations between two sources for one field; raw values are
-- never overwritten, conflicts are detected and recorded per field.
CREATE TABLE IF NOT EXISTS image_metadata_conflicts (
  id          TEXT PRIMARY KEY,
  image_id    TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
  field_name  TEXT NOT NULL,
  source_a_id TEXT NOT NULL REFERENCES image_metadata_sources(id) ON DELETE CASCADE,
  source_b_id TEXT NOT NULL REFERENCES image_metadata_sources(id) ON DELETE CASCADE,
  values_json TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved','ignored')),
  detected_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(image_id, field_name, source_a_id, source_b_id),
  CHECK(source_a_id < source_b_id)
);
CREATE INDEX IF NOT EXISTS ix_imc_image ON image_metadata_conflicts(image_id, status);

CREATE TABLE IF NOT EXISTS video_metadata_conflicts (
  id          TEXT PRIMARY KEY,
  video_id    TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  field_name  TEXT NOT NULL,
  source_a_id TEXT NOT NULL REFERENCES video_metadata_sources(id) ON DELETE CASCADE,
  source_b_id TEXT NOT NULL REFERENCES video_metadata_sources(id) ON DELETE CASCADE,
  values_json TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved','ignored')),
  detected_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(video_id, field_name, source_a_id, source_b_id),
  CHECK(source_a_id < source_b_id)
);
CREATE INDEX IF NOT EXISTS ix_vmc_video ON video_metadata_conflicts(video_id, status);

-- Prompt search over normalized fields only (audit v2 D8); raw workflow
-- JSON is never indexed. Replaces the empty legacy images_fts.
CREATE VIRTUAL TABLE IF NOT EXISTS metadata_fts USING fts5(
  media_type      UNINDEXED,
  media_id        UNINDEXED,
  prompt,
  negative_prompt,
  model,
  tokenize = "unicode61 remove_diacritics 2"
);

CREATE TRIGGER IF NOT EXISTS trg_im_fts_ai AFTER INSERT ON image_metadata BEGIN
  DELETE FROM metadata_fts WHERE media_type='image' AND media_id=NEW.image_id;
  INSERT INTO metadata_fts(media_type, media_id, prompt, negative_prompt, model)
    VALUES('image', NEW.image_id, NEW.prompt, NEW.negative_prompt, NEW.model);
END;
CREATE TRIGGER IF NOT EXISTS trg_im_fts_au AFTER UPDATE ON image_metadata BEGIN
  DELETE FROM metadata_fts WHERE media_type='image' AND media_id=OLD.image_id;
  INSERT INTO metadata_fts(media_type, media_id, prompt, negative_prompt, model)
    VALUES('image', NEW.image_id, NEW.prompt, NEW.negative_prompt, NEW.model);
END;
CREATE TRIGGER IF NOT EXISTS trg_im_fts_ad AFTER DELETE ON image_metadata BEGIN
  DELETE FROM metadata_fts WHERE media_type='image' AND media_id=OLD.image_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_vm_fts_ai AFTER INSERT ON video_metadata BEGIN
  DELETE FROM metadata_fts WHERE media_type='video' AND media_id=NEW.video_id;
  INSERT INTO metadata_fts(media_type, media_id, prompt, negative_prompt, model)
    VALUES('video', NEW.video_id, NEW.prompt, NEW.negative_prompt, NEW.model);
END;
CREATE TRIGGER IF NOT EXISTS trg_vm_fts_au AFTER UPDATE ON video_metadata BEGIN
  DELETE FROM metadata_fts WHERE media_type='video' AND media_id=OLD.video_id;
  INSERT INTO metadata_fts(media_type, media_id, prompt, negative_prompt, model)
    VALUES('video', NEW.video_id, NEW.prompt, NEW.negative_prompt, NEW.model);
END;
CREATE TRIGGER IF NOT EXISTS trg_vm_fts_ad AFTER DELETE ON video_metadata BEGIN
  DELETE FROM metadata_fts WHERE media_type='video' AND media_id=OLD.video_id;
END;
