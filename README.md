# ImageVault

Локальный каталогизатор изображений (Windows 10/11, Python). Текущий поддерживаемый тип — изображения; видео вне текущего scope. Оригиналы никогда не изменяются.
Кодовый baseline: **f6846bd (10.12.2026, merge PR #39)**. Документация дополнительно сверена с исходным HEAD `81eca619`. В кодовом baseline интегрированы семантический поиск, OCR, image-to-image, fingerprints/duplicate candidates и менеджер нескольких библиотек. PR #38/#39 прошли CI на Ubuntu и Windows; ручная Windows-приёмка multi-library workflow ещё требуется.

## Установка (отдельное окружение; WanGP/Strata/LM Studio не затрагиваются)

    py -3.13 -m venv .venv
    .venv\Scripts\activate
    pip install -r requirements.txt
    python tools\check_env.py

## Тесты (только синтетические данные)

    python -m pytest tests -q

## Запуск

**Рекомендуемый режим с менеджером библиотек** (из корня репозитория, в активированном venv):

    python -m launcher.manager

Откройте http://127.0.0.1:8764/. Менеджер восстанавливает последнюю библиотеку; если worker не запущен, откроется страница восстановления, где можно выбрать зарегистрированную библиотеку или создать новую.

**Простой однобиблиотечный режим / LAN:**

    python app.py                    # http://127.0.0.1:8765
    python app.py --host 0.0.0.0     # LAN: токен печатается в консоль один раз
    python app.py --show-token       # показать токен повторно (только консоль)
    python app.py --host 127.0.0.1 --port 8766 --data-dir "D:\ImageVault\library-archive"  # отдельная библиотека без менеджера

По умолчанию `--host` равен `127.0.0.1` (только localhost); для LAN явно используйте `--host 0.0.0.0`.

Не запускайте manager и отдельный `python app.py` с одним и тем же каталогом данных одновременно. Подробности: [docs/INSTANCE_DEPLOYMENT.md](docs/INSTANCE_DEPLOYMENT.md).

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

В однобиблиотечном режиме по умолчанию: `data/imagevault.db`, `data/thumbnails/`, `data/logs/`, `data/config.json` (содержит токен — не публиковать; каталог `data/` в .gitignore).

В режиме менеджера каждая библиотека имеет собственный `data_dir`; реестр библиотек хранится отдельно в `%APPDATA%\ImageVault\registry.json` на Windows либо в XDG config directory на Linux/macOS. Не редактируйте реестр вручную при работающем менеджере.

## Документация

- **[PROJECT_MASTER.md](docs/PROJECT_MASTER.md) — единый паспорт проекта, актуальная концепция, реализованные подсистемы, PR/ветки и правила для AI-помощников**
- docs/ARCHITECTURE.md — архитектура и принятые решения
- docs/TESTING.md — тестовый план, ручной и LAN-чек-листы
- docs/OCR.md — настройка Tesseract и OCR-сценарии
- docs/SEMANTIC_SEARCH.md — EmbeddingGemma, OCR, классификация и свежесть производных данных
- docs/reports/ — отчёты по этапам
- CHANGELOG.md — история изменений
