# Changelog

## [Unreleased]
### Added
- Standard library home directory (PR #59): `%USERPROFILE%\ImageVault.lib` on Windows and
  `~/.imagevault-lib` on POSIX (override: `IMAGEVAULT_LIBRARY_HOME`). New libraries are
  pre-filled inside the home container by the manager UI; the container itself is not a
  library, nesting inside it is exactly one level, and any valid location outside the
  container is allowed. Location rules are validated server-side on create and import.
- Library unregister and user-performed physical deletion (PR #60): «Убрать из реестра»
  removes only the registry entry (files stay on disk; the library can be re-imported);
  «Удалить с диска» validates (exact-name confirmation, trusted registry path, safety
  checks), stops the owned worker, performs a fail-closed DB lock check and opens the
  folder in Windows Explorer. The user deletes the folder through the Recycle Bin and
  unregisters the entry separately. Windows only; POSIX returns a clear error.
- Fast library database size metric (size metrics, stage 1): synchronous stat of
  `imagevault.db`/`-wal`/`-shm` at the library root (exact name match, `lstat`
  without following symlinks/reparse points; a symlinked or junctioned library
  root is refused before descending; missing sidecars count as zero; a
  missing main database is a clear diagnostic, never a zero size) with an
  in-memory cache, per-library request generations, stale-preserving failure
  semantics, and a unified size contract (`GET /libraries/size`,
  `POST /libraries/size/db`) that later stages extend with thumbnails and
  full-size background metrics. The manager never opens the database; the
  registry is unchanged.
- Loopback-only library process manager with persistent library registry, last-used library restoration, worker start/stop/switch lifecycle, and a recovery page when no worker is active.
- Browser library selector and new-library workflow; each library has an independent data directory and SQLite database. The existing worker-owned `DatabaseProcessLock` remains the sole database ownership lock.
- Restored transactional SQLite migrations and added migration 0003 for OCR, semantic embeddings, classifications and duplicate confirmations. Existing version-2 databases upgrade forward; verified databases from the former canonical-schema build are adopted without rewriting catalog data. `database/schema.sql` remains frozen as a legacy fingerprint reference.
- Storage for image embeddings, multi-label classifications, OCR results, OCR FTS5 search
  and pairwise duplicate confirmations.
- Local EmbeddingGemma-2 client for llama.cpp, cancellable image-embedding jobs, normalized
  768D float32 storage, source-verified exact cosine search and a connection-status endpoint.
- Optional Tesseract OCR adapter with background jobs for selected images or a registered
  root, source-hash validation, FTS5 search and UTF-8 text export.
- SHA-256, orientation-normalized pixel hash, pHash and dHash extraction with source-change
  verification; cancellable root-level fingerprint jobs.
- Pairwise visual duplicate confirmation using SSIM and ORB/RANSAC. Large crops are rejected;
  small edge trims are provisionally tolerated. No automatic deletion or transitive grouping.
- Simple online SQLite backup retained via `tools/backup_db.py`.

### Changed
- Documentation now describes the manager-first multi-library workflow, its single-worker-per-database safety contract, fallback single-library launch, and the remaining Windows acceptance checks.
- Duplicate confirmation reads original files for candidate pairs, validates source hashes
  before and after comparison, and bounds the comparison raster to 2400 px on its longest side.
- OCR and duplicate-derived results are invalidated when the source image changes;
  user-authored classifications are retained.
- Documentation updated for forward database migrations, OCR setup and duplicate review.

## [0.2.0] - 2026-11-11
### Added
- Cookie-сессии для браузера: /api/auth/login|logout|status, таблица auth_sessions (миграция 0002).
- Механизм миграций SQLite по PRAGMA user_version (database/migrations/, транзакционно, с откатом).
- volumes.identity_warning + детекция клона диска (один маркер на двух маунтах).
- Тесты на все исправления ревью; docs/ARCHITECTURE.md, docs/TESTING.md, отчёт этапа.
### Fixed
- LAN: миниатюры и оригиналы загружаются в <img> без Authorization (cookie-сессия).
- Scanner: missing не проставляется при неполном обходе/ошибках доступа; файлы под исключёнными каталогами не помечаются missing.
- Неоднозначный marker UUID больше не привязывается к первой записи (только ручной rebind).
- Токен входа убран из URL (форма входа + консольный вывод).
- follow_symlinks: корректный обход symlink/junction-каталогов с цикл-гардом; наружу тома — skip.
- Регистронезависимые сравнения путей на Windows (path_key + COLLATE NOCASE).
### Changed
- В версии 0.2.0 схема хранилась в database/migrations/; в текущей ветке разработки единый источник — database/schema.sql.

## [0.1.0] - 2026-11-11
- Прототип Этапов 0–1 (только в чате, в репозиторий не публиковался).