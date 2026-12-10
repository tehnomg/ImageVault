# ImageVault

Локальный каталогизатор изображений (Windows 10/11, Python). Текущий поддерживаемый тип — изображения; видео вне текущего scope. Оригиналы никогда не изменяются.
Статус: **базовая версия v0.2.0 находится в main; CI на текущем main проходит на Ubuntu и Windows. Пользователь подтвердил локальный smoke-test /IV-pilot/ref1 (просмотр, zoom, Jobs) 08.12.2026; точный commit тестового дерева не зафиксирован. Изменения в открытых feature-PR не считать частью main.**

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
    python app.py --data-dir "D:\\ImageVault\\data-work" --port 8766  # отдельный экземпляр и БД

Параметр --data-dir задаёт отдельный каталог данных (БД, миниатюры, логи и config.json); без него используется data/ рядом с приложением. Пример двух экземпляров: [запуск нескольких экземпляров](docs/INSTANCE_DEPLOYMENT.md).

В LAN-режиме откройте адрес в браузере и введите токен в форму входа.
Токен **не передаётся через URL**. Браузер работает через HttpOnly-cookie сессию,
API-клиенты — через `Authorization: Bearer <token>`.

## Использование

Volumes → Register (путь к диску/каталогу) → + root → Scan → Gallery → Jobs.
Маркер `.imagevault_volume.json` пишется в корень носителя только по галочке
(на системный диск — лишь с явным `allow_system_marker`). Маркер нужен для устойчивой
идентификации сменных дисков после смены буквы/форматирования/другого ПК.

## База данных

SQLite (WAL). Пустая БД создаётся последовательным применением SQL-миграций из `database/migrations/`; версия хранится в `PRAGMA user_version`. Существующие БД версии 2 обновляются вперёд без пересоздания каталога. БД, созданные прежней canonical-schema веткой, распознаются по сохранённому fingerprint и принимаются без перезаписи данных. Не удаляйте `imagevault.db` или sidecar-файлы ради обновления приложения. Перед экспериментами с миграциями используйте резервную копию.
`database/schema.sql` оставлен неизменным только как fingerprint-эталон для распознавания старых БД; все дальнейшие изменения схемы оформляются новыми миграциями.
Онлайн-бэкап:

    python tools\backup_db.py

OCR — отдельная фоновая операция; для неё требуется отдельно установленный Tesseract OCR с языковыми пакетами (по умолчанию `rus+eng`). ImageVault не устанавливает и не запускает OCR-движок автоматически. См. `docs/OCR.md`.

Семантический поиск использует EmbeddingGemma-2 через локальный llama.cpp server. ImageVault не запускает сервер и не меняет параметры Launcher; настройка адреса и API описана в `docs/SEMANTIC_SEARCH.md`.

## Данные

`data/imagevault.db`, `data/thumbnails/`, `data/logs/`, `data/config.json`
(содержит токен — не публиковать; каталог `data/` в .gitignore).

## Документация

- **[PROJECT_MASTER.md](docs/PROJECT_MASTER.md) — единый паспорт проекта, актуальная концепция, реализованные подсистемы, PR/ветки и правила для AI-помощников**
- docs/ARCHITECTURE.md — архитектура и принятые решения
- docs/TESTING.md — тестовый план, ручной и LAN-чек-листы
- docs/OCR.md — настройка Tesseract и OCR-сценарии
- docs/SEMANTIC_SEARCH.md — EmbeddingGemma, OCR, классификация и свежесть производных данных
- docs/reports/ — отчёты по этапам
- CHANGELOG.md — история изменений
