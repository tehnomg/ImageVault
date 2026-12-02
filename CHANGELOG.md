# Changelog

## [Unreleased]
### Added
- Migration 0003: storage foundation for image embeddings, multi-label classifications,
  OCR results and OCR FTS5 search.
- Derived AI/import analysis, OCR and embeddings are marked stale when source image changes;
  user-authored classifications are retained.
- docs/SEMANTIC_SEARCH.md describes provenance, invalidation and external embedding-server boundary.

- Added SHA-256, orientation-normalized pixel hash, pHash and dHash extraction with source-change verification.\n- Added cancellable root-level fingerprint jobs and duplicate candidate API; candidate pairs are freshness-checked before being returned.\n- Visual candidates are pairwise and explicitly unconfirmed; no automatic deletion or transitive grouping.\n\n## [0.2.0] - 2026-11-11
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
- database/schema.sql заменён migrations/0001_initial.sql (без дублирования схемы).

## [0.1.0] - 2026-11-11
- Прототип Этапов 0–1 (только в чате, в репозиторий не публиковался).