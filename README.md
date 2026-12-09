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

В LAN-режиме откройте адрес в браузере и введите токен в форму входа.
Токен **не передаётся через URL**. Браузер работает через HttpOnly-cookie сессию,
API-клиенты — через `Authorization: Bearer <token>`.

## Использование

Volumes → Register (путь к диску/каталогу) → + root → Scan → Gallery → Jobs.
Маркер `.imagevault_volume.json` пишется в корень носителя только по галочке
(на системный диск — лишь с явным `allow_system_marker`). Маркер нужен для устойчивой
идентификации сменных дисков после смены буквы/форматирования/другого ПК.

## База данных

SQLite (WAL). Миграции применяются автоматически при старте (`database/migrations/`,
версия в `PRAGMA user_version`). Онлайн-бэкап:

    python tools\backup_db.py

## Данные

`data/imagevault.db`, `data/thumbnails/`, `data/logs/`, `data/config.json`
(содержит токен — не публиковать; каталог `data/` в .gitignore).

## Документация

- **[PROJECT_MASTER.md](docs/PROJECT_MASTER.md) — единый паспорт проекта, актуальная концепция, реализованные подсистемы, PR/ветки и правила для AI-помощников**
- docs/ARCHITECTURE.md — архитектура и принятые решения
- docs/TESTING.md — тестовый план, ручной и LAN-чек-листы
- docs/reports/ — отчёты по этапам
- CHANGELOG.md — история изменений
