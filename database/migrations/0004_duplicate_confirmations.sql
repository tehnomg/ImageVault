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
