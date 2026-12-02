# Тестирование ImageVault v0.2.0

## 1. Окружение и автотесты
    py -3.13 -m venv .venv
    .venv\Scripts\activate
    pip install -r requirements.txt
    python tools\check_env.py
    python -m pytest tests -q
Все тесты используют синтетические данные во временных каталогах. Пустая БД создаётся последовательным применением `database/migrations/0001–0003`; каждая миграция транзакционна и фиксирует версию в `PRAGMA user_version`. Тесты отдельно проверяют обновление БД версии 2 и безопасное принятие БД, созданной прежней canonical-schema веткой. `database/schema.sql` оставлен неизменным только как fingerprint-эталон для распознавания этой старой схемы; новые изменения схемы оформляются только новыми миграциями.
Не удаляйте существующую пользовательскую БД для обновления версии: приложение должно выполнить миграцию автоматически. Перед ручными экспериментами используйте копию БД. Не удалять `config.json`, `thumbnails`, `logs` или оригиналы.
Пользовательские архивы не затрагиваются. Миграции не пересоздают каталог и не удаляют данные.

## 2. Ручной сценарий (localhost)
1. `python -m tests.make_test_data demo_data`
2. `python app.py` → http://127.0.0.1:8765
3. Volumes → Register `demo_data` → + root (пусто) → Scan.
4. Jobs: scan completed, 11 thumbnail completed; Gallery: 12 карточек, 1 corrupt.
5. Viewer: оригинал, зум колесом, перетаскивание, стрелки, Esc, EXIF.
6. Повторный Scan: новых thumbnail-задач нет (инкрементальность).
7. Удалить файл из demo_data → Scan → статус missing; оригинал недоступен (404).
8. Volumes: искусственно offline (отключить носитель) → Gallery показывает offline,
   оригинал 409; подключить → Refresh → online, пути восстановлены.
9. Сменный диск: сменить букву в Disk Management → Refresh → том опознан (GUID/маркер).

## 3. LAN-сценарий (отдельно!)
1. `python app.py --host 0.0.0.0` — токен появится в консоли (один раз).
2. Windows Firewall (админ, только частная сеть):
   `netsh advfirewall firewall add rule name="ImageVault LAN" dir=in action=allow protocol=TCP localport=8765 profile=private`
3. Второй компьютер/телефон: `http://<IP сервера>:8765/` → форма входа → токен.
4. Проверить: Gallery, миниатюры, открытие оригинала, Jobs, повторный Scan.
5. Негативные: неверный токен; Logout → данные закрыты; прямой GET /api/images без cookie → 401.
6. В access-логах uvicorn не должно быть токенов/секретов в URL.
7. HTTP допустим только в доверенной LAN; HTTPS — Этап 8.

## 4. OCR API (если установлен Tesseract)
1. `GET /api/ocr/status` — проверить Tesseract и языки `rus+eng`.
2. После сканирования вызвать `POST /api/ocr/images` с одним или несколькими `image_ids`.
3. Проверить завершение job через `GET /api/jobs/{job_id}`.
4. Найти текст через `GET /api/ocr/search?q=...` и экспортировать через `POST /api/ocr/export`.
5. Изменить тестовое изображение и повторить поиск: старый OCR должен стать stale и исчезнуть из результатов.

## 5. EmbeddingGemma API (при запущенном llama.cpp Launcher)
1. Проверить `GET /api/embeddings/status`; должен вернуться `available: true` и размерность 768.
2. Вызвать `POST /api/embeddings/images` с одним `image_id` и дождаться job.
3. Проверить `GET /api/semantic/search?q=...`; исходник должен иметь `source_verified: true`.
4. Изменить тестовое изображение и повторить запрос: прежний вектор должен стать stale.
5. Убедиться, что ImageVault не запускает llama.cpp и не меняет параметры Launcher.

## 6. Критерии приёмки Этапа 1
- pytest зелёный; check_env без FAIL;
- ручной сценарий и LAN-сценарий пройдены;
- смена буквы диска восстановлена на реальном сменном носителе.
Только после этого этап переводится в READY. Этап 2 — после явной приёмки.