"""ImageVault — генерация видеопостеров (этап C3c).

Постеры создаются управляемым FFmpeg Runtime (``core.ffmpeg_runtime``;
PATH не используется) и хранятся в служебном каталоге экземпляра:
``data_dir/posters/<vid[:2]>/<vid>.webp`` — оригиналы не изменяются,
папка пользователя не затрагивается (модель превью изображений).

Порядок публикации (защита старого постера и устаревшего результата):
  1. генерация во ВРЕМЕННЫЙ уникальный файл в том же каталоге
     (явный формат ``-f webp``: расширение временного файла не является
     контрактом формата);
  2. проверка исходного видео (размер/mtime против снимка строки);
  3–5. в одной короткой транзакции (BEGIN IMMEDIATE): повторная проверка
       строки каталога, условный статус ``ready`` + строка ``video_frames``
       и только ПОСЛЕ этого публикация атомарным ``os.replace``.
       BEGIN IMMEDIATE исключает изменение строки параллельным сканером
       между проверкой и записью; FFmpeg выполняется вне транзакции.
       Порядок «БД → файл» защищает старый постер: любая ошибка до
       ``os.replace`` откатывает транзакцию, после — операций БД уже нет.
  6. защита границы COMMIT: перед ``os.replace`` старый постер копируется
     во временную резервную копию. Успешный COMMIT — копия удаляется.
     Ошибка COMMIT (транзакция откатилась, файл уже заменён) — старый
     постер восстанавливается из копии; если старого не было, опубликованный
     файл удаляется. Если восстановление не удалось, копия СОХРАНЯЕТСЯ
     (не удаляется обычной очисткой) и фиксируется критическая диагностика.
При отклонении на любом шаге временный файл удаляется, конечный постер
не трогается. Статус ``ready`` выставляется только после публикации
файла, поэтому ``ready`` всегда означает «файл существует».

Отмена задачи не переводит необработанные записи в ``failed``; ошибка
одного файла не останавливает пакет.
"""
from __future__ import annotations
import logging, os, shutil, uuid
from pathlib import Path

import core.ffmpeg_runtime as ffmpeg_runtime
from core.ffmpeg_runtime import FFmpegRuntimeError
from core.paths import safe_join, path_key
from database import repository as repo

log = logging.getLogger("imagevault.video_poster")

POSTER_MAX_WIDTH = 640          # решение D: константа модуля, не конфиг
POSTER_TIMEOUT_SECONDS = 60.0   # явный таймаут на один файл
MAX_DIAGNOSTIC_MESSAGES = 50
MAX_DIAGNOSTIC_LENGTH = 300

# Статусы автоматического отбора; 'failed' — только ручной повтор (решение C).
AUTO_STATUSES = ("pending", "stale", "unavailable")
MANUAL_STATUSES = ("pending", "stale", "unavailable", "failed")


def posters_dir(cfg) -> Path:
    return Path(cfg.data_dir) / "posters"


def poster_path(cfg, video_id: str) -> Path:
    """Конечный путь постера: data_dir/posters/<vid[:2]>/<vid>.webp."""
    return posters_dir(cfg) / video_id[:2] / f"{video_id}.webp"


def _frame_relative_path(video_id: str) -> str:
    """video_frames.relative_path — относительно каталога данных экземпляра."""
    return f"posters/{video_id[:2]}/{video_id}.webp"


def _record_error(stats: dict, filename: str, exc: Exception) -> None:
    if len(stats["errors"]) < MAX_DIAGNOSTIC_MESSAGES:
        stats["errors"].append({
            "filename": filename,
            "error": f"{type(exc).__name__}: {exc}"[:MAX_DIAGNOSTIC_LENGTH],
        })


def _source_matches(source: Path, row) -> bool:
    """Файл на диске соответствует снимку строки каталога."""
    try:
        st = source.stat()
    except OSError:
        return False
    return st.st_size == row["file_size"] and st.st_mtime_ns == row["mtime_ns"]


def _generate_poster(ffmpeg_exe: Path, source: Path, tmp: Path) -> None:
    """Один кадр (первый, ts=0) в WebP с ограничением ширины.

    Бросает LaunchError при ненулевом коде возврата, таймауте или
    отсутствующем/пустом временном файле. Конечный постер не создаётся.
    """
    args = [
        "-hide_banner", "-loglevel", "error",
        "-ss", "0", "-i", str(source),
        "-frames:v", "1",
        "-vf", f"scale='min({POSTER_MAX_WIDTH},iw)':-2",
        # Явный формат выходного файла: имя временного файла (.tmp) не
        # содержит контрактного расширения, полагаться на распознавание
        # формата по расширению нельзя.
        "-f", "webp",
        "-y", str(tmp),
    ]
    result = ffmpeg_runtime.run_tool(ffmpeg_exe, args,
                                     timeout=POSTER_TIMEOUT_SECONDS)
    if result.returncode != 0:
        tail = (getattr(result, "stderr", "") or "").strip()[-2000:]
        raise ffmpeg_runtime.LaunchError(
            f"ffmpeg poster: код возврата {result.returncode}; {tail}")
    try:
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise ffmpeg_runtime.LaunchError(
                "ffmpeg poster: временный файл не создан или пуст")
    except OSError as exc:
        raise ffmpeg_runtime.LaunchError(
            f"ffmpeg poster: не удалось проверить временный файл: {exc}") from exc


def poster_root(db, cfg, volume: dict, root: dict, ctx, *,
                retry_failed: bool = False, runtime_dir=None) -> dict:
    """Generate posters for every video of the root that needs one.

    Автоматический путь берёт ``pending``/``stale``/``unavailable``;
    ``failed`` входит в выборку только при ``retry_failed=True``
    (ручной эндпоинт). Записи ``missing`` исключены в SQL.
    """
    conn = db.conn()
    statuses = MANUAL_STATUSES if retry_failed else AUTO_STATUSES
    rows = repo.videos_needing_poster(conn, volume["id"], statuses)
    prefix = path_key((root["relative_path"] or "").strip("/"))
    targets = [r for r in rows
               if not prefix or path_key(r["relative_path"]) == prefix
               or path_key(r["relative_path"]).startswith(prefix + "/")]
    stats = {"total": len(targets), "ready": 0, "failed": 0, "unavailable": 0,
             "skipped_stale": 0, "errors": []}
    if not targets:
        return stats

    try:
        tools = ffmpeg_runtime.require_ok(runtime_dir=runtime_dir)
    except FFmpegRuntimeError as exc:
        # Runtime недоступен: целевые записи помечаются poster 'unavailable'
        # (повторяются следующим сканом или ручным эндпоинтом), задача
        # завершается штатно с диагностикой. Конечные постеры не тронуты.
        with db.tx():
            stats["unavailable"] = repo.mark_videos_poster_unavailable(
                conn, [r["id"] for r in targets])
        stats["runtime_error"] = f"{type(exc).__name__}: {exc}"[:MAX_DIAGNOSTIC_LENGTH]
        log.warning("video poster: runtime unavailable: %s", stats["runtime_error"])
        return stats

    anchor = Path(volume["anchor"])
    total = len(targets)
    for index, row in enumerate(targets, 1):
        ctx.checkpoint()  # отмена: необработанные записи остаются в очереди
        source = safe_join(anchor, row["relative_path"])
        final = poster_path(cfg, row["id"])
        # Уникальный временный файл в том же каталоге: атомарный replace
        # и безопасная очистка при любом исходе.
        tmp = final.with_name(f"{row['id']}.{uuid.uuid4().hex}.tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        try:
            _generate_poster(tools.ffmpeg, source, tmp)
        except FFmpegRuntimeError as exc:
            # Ошибка генерации: временный файл удаляется, конечный постер
            # НЕ трогается (старый рабочий постер сохраняется).
            _remove_quietly(tmp)
            # Урок C3b: файл мог исчезнуть/измениться во время генерации —
            # failed ставим только если файл совпадает со снимком.
            if not _source_matches(source, row):
                stats["skipped_stale"] += 1
                log.info("video poster: %s changed/vanished during generation; "
                         "failure not recorded", row["relative_path"])
            else:
                with db.tx():
                    marked = repo.update_video_poster_status_if_unchanged(
                        conn, row["id"], row["file_size"], row["mtime_ns"],
                        "failed")
                if marked:
                    stats["failed"] += 1
                    _record_error(stats, row["filename"], exc)
                    log.warning("video poster failed for %s: %s",
                                row["relative_path"], exc)
                else:
                    stats["skipped_stale"] += 1
            ctx.progress(index / total,
                         f"Постеры: {index}/{total}; готово {stats['ready']}; "
                         f"ошибок {stats['failed']}")
            continue

        # Проверка 1: исходное видео не изменилось/не исчезло во время
        # генерации. Иначе результат отбрасывается, постер не публикуется.
        if not _source_matches(source, row):
            _remove_quietly(tmp)
            stats["skipped_stale"] += 1
            log.info("video poster: %s changed/vanished during generation; "
                     "result discarded", row["relative_path"])
            ctx.progress(index / total,
                         f"Постеры: {index}/{total}; готово {stats['ready']}")
            continue

        # Критическая секция в ОДНОЙ короткой транзакции: повторная проверка
        # строки каталога, запись статуса и публикации frames — и только
        # ПОСЛЕ этого атомарный os.replace. BEGIN IMMEDIATE исключает
        # изменение строки параллельным сканером между проверкой и записью;
        # FFmpeg выполняется вне транзакции (выше).
        #
        # Граница COMMIT защищена резервной копией: COMMIT выполняется при
        # выходе из `with`, то есть ПОСЛЕ os.replace. Если COMMIT завершится
        # ошибкой, транзакция откатится, но файл уже будет заменён — старый
        # постер восстанавливается из резервной копии (или удаляется новый
        # файл, если старого не было). Ошибка одного файла не прерывает
        # пакет.
        publish_error: Exception | None = None
        row_stale = False
        updated = False
        published = False
        backup: Path | None = None
        try:
            with db.tx():
                current = conn.execute(
                    "SELECT file_size, mtime_ns, index_status FROM videos "
                    "WHERE id=?", (row["id"],)).fetchone()
                # Строка устарела, если изменились байты ИЛИ сканер уже
                # пометил запись отсутствующей (missing ставится без смены
                # size/mtime) — публиковать постер в обоих случаях нельзя.
                if (current is None or current["index_status"] == "missing"
                        or current["file_size"] != row["file_size"]
                        or current["mtime_ns"] != row["mtime_ns"]):
                    row_stale = True
                else:
                    updated = repo.update_video_poster_status_if_unchanged(
                        conn, row["id"], row["file_size"], row["mtime_ns"],
                        "ready")
                    if updated:
                        repo.upsert_video_poster_frame(
                            conn, row["id"], _frame_relative_path(row["id"]))
                        # Защита границы COMMIT: до замены резервируем старый
                        # постер, чтобы при сбое COMMIT восстановить
                        # состояние, согласованное с откатом транзакции.
                        if final.exists():
                            backup = final.with_name(
                                f"{row['id']}.{uuid.uuid4().hex}.bak")
                            shutil.copy2(final, backup)
                        # Публикация — последняя БД-смежная операция
                        # транзакции; COMMIT случится на выходе из `with`.
                        os.replace(tmp, final)
                        published = True
        except Exception as exc:
            # Ошибка до или во время публикации/COMMIT; транзакция откатилась.
            # Если файл уже был заменён, восстанавливаем состояние диска,
            # согласованное с откатом транзакции.
            publish_error = exc
            if published:
                if backup is not None:
                    try:
                        os.replace(backup, final)  # восстановили старый постер
                    except OSError as restore_exc:
                        # Восстановление не удалось: копию СОХРАНЯЕМ (не
                        # удаляем обычной очисткой) и фиксируем критическую
                        # диагностику.
                        log.critical(
                            "video poster: COMMIT failed and rollback restore "
                            "also failed for %s; backup kept: %s (%s)",
                            final, backup, restore_exc)
                        backup = None
                elif final.exists():
                    # Старого постера не было: удаляем только что
                    # опубликованный файл — БД его не фиксирует.
                    _remove_quietly(final)
            elif backup is not None:
                # Публикация не случилась: резервная копия не нужна.
                _remove_quietly(backup)
        else:
            # Исключений нет: COMMIT успешен — резервная копия не нужна.
            if backup is not None:
                _remove_quietly(backup)

        if row_stale:
            _remove_quietly(tmp)
            stats["skipped_stale"] += 1
            log.info("video poster: catalog row for %s changed during "
                     "generation; result discarded", row["relative_path"])
        elif publish_error is not None:
            # Ошибка публикации: 'failed' выставляем только если файл на
            # диске совпадает со снимком (урок C3b); иначе skipped_stale —
            # запись остаётся в очереди на повторную обработку.
            _remove_quietly(tmp)
            if _source_matches(source, row):
                with db.tx():
                    marked = repo.update_video_poster_status_if_unchanged(
                        conn, row["id"], row["file_size"], row["mtime_ns"],
                        "failed")
                if marked:
                    stats["failed"] += 1
                    _record_error(stats, row["filename"], publish_error)
                    log.exception("video poster: cannot publish %s: %s",
                                  final, publish_error)
                else:
                    stats["skipped_stale"] += 1
            else:
                stats["skipped_stale"] += 1
        elif updated:
            stats["ready"] += 1
        else:
            # Внутри BEGIN IMMEDIATE проверка строки и условный UPDATE
            # атомарны, так что этот путь недостижим при текущей модели
            # блокировки; на случай её изменения — консервативно считаем
            # результат устаревшим и удаляем временный файл.
            _remove_quietly(tmp)
            stats["skipped_stale"] += 1
        ctx.progress(index / total,
                     f"Постеры: {index}/{total}; готово {stats['ready']}")
    return stats


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove temporary poster file %s", path)