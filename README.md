# ImageVault

Локальный каталогизатор изображений (Windows 10/11, Python). Оригиналы никогда не изменяются.
Статус: **backend foundation в Draft PR #5; GitHub CI проверяет Ubuntu/Windows. Не готово к merge или локальной приёмке, пока текущий CI не станет зелёным.**

## Установка (отдельное окружение; WanGP/Strata/LM Studio не затрагиваются)

    py -3.13 -m venv .venv
    .venv\Scripts\activate
    pip install -r requirements.txt
    python tools\check_env.py

## Тесты (только синтетические данные)

    python -m pytest tests -q

## Запуск

    python app.py                    # http://127.0.0.1:8765
    python app.py --host 0.0.0.0     # LAN: токен печатается в консоль один раз
    python app.py --show-token       # показать токен повторно (только консоль)

В LAN-режиме откройте адрес в браузере и введите токен в форму входа.
Токен **не передаётся через URL**. Браузер работает через HttpOnly-cookie сессию,
API-клиенты — через `Authorization: Bearer <token>`.

## Использование

Volumes → Register (путь к диску/каталогу) → + root → Scan → Gallery → Jobs.
Маркер `.imagevault_volume.json` пишется в корень носителя только по галочке
(на системный диск — лишь с явным `allow_system_marker`). Маркер нужен для устойчивой
идентификации сменных дисков после смены буквы/форматирования/другого ПК.

## База данных

SQLite (WAL). При первом запуске пустая БД создаётся из единой схемы `database/schema.sql`.
В текущем этапе разработки существующая старая/неполная БД автоматически не перестраивается:
для чистого старта остановите ImageVault и удалите только `imagevault.db` и его sidecar-файлы
`imagevault.db-wal` / `imagevault.db-shm`. `config.json`, миниатюры, логи и оригиналы не трогайте.
Сложные миграции отложены до появления каталогов с данными, которые нужно сохранять.
Онлайн-бэкап:

    python tools\backup_db.py

OCR — отдельная фоновая операция; для неё требуется отдельно установленный Tesseract OCR с языковыми пакетами (по умолчанию `rus+eng`). ImageVault не устанавливает и не запускает OCR-движок автоматически. См. `docs/OCR.md`.

Семантический поиск использует EmbeddingGemma-2 через локальный llama.cpp server. ImageVault не запускает сервер и не меняет параметры Launcher; настройка адреса и API описана в `docs/SEMANTIC_SEARCH.md`.

## Данные

`data/imagevault.db`, `data/thumbnails/`, `data/logs/`, `data/config.json`
(содержит токен — не публиковать; каталог `data/` в .gitignore).

## Документация

- docs/ARCHITECTURE.md — архитектура и принятые решения
- docs/TESTING.md — тестовый план, ручной и LAN-чек-листы
- docs/OCR.md — настройка Tesseract и OCR-сценарии
- docs/SEMANTIC_SEARCH.md — EmbeddingGemma, OCR, классификация и свежесть производных данных
- docs/reports/ — отчёты по этапам
- CHANGELOG.md — история изменений