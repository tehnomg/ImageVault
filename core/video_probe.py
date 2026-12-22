"""ImageVault — FFprobe video indexing (этап C3b).

Технические метаданные видео получают только через управляемый runtime
(``core.ffmpeg_runtime``; PATH не используется). Задача пишет исключительно
FFprobe-поля таблицы ``videos``: ``index_status`` и ``poster_status``
принадлежат поздним стадиям (C3c) и здесь не изменяются.

Защита от устаревшего результата (гонка с параллельным сканированием):
снимок ``(file_size, mtime_ns)`` берётся до запуска FFprobe; результат
записывается только если файл на диске и его строка каталога не изменились.
Иначе результат отбрасывается, а файл остаётся в очереди на повторную
обработку. Отмена задачи не переводит необработанные записи в ``failed``.
"""
from __future__ import annotations
import json, logging
from pathlib import Path

import core.ffmpeg_runtime as ffmpeg_runtime
from core.ffmpeg_runtime import FFmpegRuntimeError
from core.paths import safe_join, path_key
from database import repository as repo

log = logging.getLogger("imagevault.video_probe")

MAX_DIAGNOSTIC_MESSAGES = 50
MAX_DIAGNOSTIC_LENGTH = 300


def _parse_rate(value):
    """'30000/1001' -> 29.97...; нулевые/некорректные/'N/A' -> None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in ("0/0", "N/A"):
        return None
    try:
        num, sep, den = text.partition("/")
        n = float(num)
        d = float(den) if sep else 1.0
    except (TypeError, ValueError):
        return None
    if d == 0 or n <= 0:
        return None
    return n / d


def _to_float(value):
    try:
        if value is None or str(value) in ("", "N/A"):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value):
    try:
        if value is None or str(value) in ("", "N/A"):
            return None
        return int(float(value))
    except (TypeError, ValueError):
        return None


def parse_probe_result(data: dict) -> dict:
    """Map ``ffprobe -show_format -show_streams`` JSON onto `videos` columns.

    Отсутствующие необязательные поля не являются ошибкой: они остаются NULL.
    Видео без аудио получает audio_codec=NULL и audio_streams_json='[]'.
    """
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None) or {}
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    audio_streams = []
    for s in audio:
        tags = s.get("tags") if isinstance(s.get("tags"), dict) else {}
        audio_streams.append({
            "index": s.get("index"),
            "codec": s.get("codec_name"),
            "language": tags.get("language"),
            "channels": s.get("channels"),
            "sample_rate": s.get("sample_rate"),
            "bit_rate": s.get("bit_rate"),
        })
    fps = _parse_rate(video.get("avg_frame_rate"))
    if fps is None:
        fps = _parse_rate(video.get("r_frame_rate"))
    bitrate = _to_int(fmt.get("bit_rate"))
    if bitrate is None:
        bitrate = _to_int(video.get("bit_rate"))
    return {
        "duration_s": _to_float(fmt.get("duration")),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": fps,
        "video_codec": video.get("codec_name"),
        "audio_codec": audio[0].get("codec_name") if audio else None,
        "bitrate": bitrate,
        "audio_streams_json": json.dumps(audio_streams, ensure_ascii=False),
    }


def _record_error(stats: dict, filename: str, exc: Exception) -> None:
    if len(stats["errors"]) < MAX_DIAGNOSTIC_MESSAGES:
        stats["errors"].append({
            "filename": filename,
            "error": f"{type(exc).__name__}: {exc}"[:MAX_DIAGNOSTIC_LENGTH],
        })


def probe_root(db, cfg, volume: dict, root: dict, ctx, *,
               retry_failed: bool = False, runtime_dir=None) -> dict:
    """Probe every video of the root that still needs ffprobe data.

    Автоматический путь берёт ``pending`` и ``unavailable``; ``failed``
    входит в выборку только при ``retry_failed=True`` (ручной эндпоинт).
    Ошибка одного файла не останавливает пакет; отмена (JobCancelled)
    оставляет необработанные записи в очереди.
    """
    conn = db.conn()
    statuses = ("pending", "unavailable", "failed") if retry_failed \
        else ("pending", "unavailable")
    rows = repo.videos_needing_probe(conn, volume["id"], statuses)
    prefix = path_key((root["relative_path"] or "").strip("/"))
    targets = [r for r in rows
               if not prefix or path_key(r["relative_path"]) == prefix
               or path_key(r["relative_path"]).startswith(prefix + "/")]
    stats = {"total": len(targets), "probed": 0, "failed": 0, "unavailable": 0,
             "skipped_stale": 0, "errors": []}
    if not targets:
        return stats

    try:
        ffmpeg_runtime.require_ok(runtime_dir=runtime_dir)
    except FFmpegRuntimeError as exc:
        # Runtime недоступен: целевые записи помечаются 'unavailable'
        # (повторяются следующим сканом или ручным эндпоинтом), задача
        # завершается штатно с диагностикой.
        with db.tx():
            stats["unavailable"] = repo.mark_videos_unavailable(
                conn, [r["id"] for r in targets])
        stats["runtime_error"] = f"{type(exc).__name__}: {exc}"[:MAX_DIAGNOSTIC_LENGTH]
        log.warning("video probe: runtime unavailable: %s", stats["runtime_error"])
        return stats

    anchor = Path(volume["anchor"])
    total = len(targets)
    for index, row in enumerate(targets, 1):
        ctx.checkpoint()  # отмена: необработанные записи остаются в очереди
        source = safe_join(anchor, row["relative_path"])
        try:
            data = ffmpeg_runtime.ffprobe_json(source, runtime_dir=runtime_dir)
        except FFmpegRuntimeError as exc:
            # Защита от устаревания и здесь: файл мог измениться или исчезнуть
            # во время работы FFprobe. Если файл на диске не совпадает со
            # снимком, failed не ставим — запись остаётся в очереди на
            # повторную обработку. Условный UPDATE по (file_size, mtime_ns)
            # — вторая, независимая защита от гонки со сканером: строка могла
            # уже быть обновлена параллельным сканом.
            try:
                st = source.stat()
            except OSError:
                st = None
            if (st is None or st.st_size != row["file_size"]
                    or st.st_mtime_ns != row["mtime_ns"]):
                stats["skipped_stale"] += 1
                log.info("video probe: %s changed/vanished during probe; "
                         "failure not recorded", row["relative_path"])
            else:
                with db.tx():
                    marked = repo.update_video_probe_if_unchanged(
                        conn, row["id"], row["file_size"], row["mtime_ns"],
                        ffprobe_status="failed")
                if marked:
                    stats["failed"] += 1
                    _record_error(stats, row["filename"], exc)
                    log.warning("video probe failed for %s: %s",
                                row["relative_path"], exc)
                else:
                    stats["skipped_stale"] += 1
            ctx.progress(index / total,
                         f"FFprobe: {index}/{total}; готово {stats['probed']}; "
                         f"ошибок {stats['failed']}")
            continue

        # Защита от устаревшего результата: файл мог измениться во время
        # работы FFprobe (другой worker/сканер). Никогда не записываем
        # метаданные, не описывающие текущий файл.
        try:
            st = source.stat()
        except OSError:
            st = None
        if (st is None or st.st_size != row["file_size"]
                or st.st_mtime_ns != row["mtime_ns"]):
            stats["skipped_stale"] += 1
            log.info("video probe: %s changed during probe; result discarded",
                     row["relative_path"])
            ctx.progress(index / total,
                         f"FFprobe: {index}/{total}; готово {stats['probed']}")
            continue
        fields = parse_probe_result(data)
        with db.tx():
            updated = repo.update_video_probe_if_unchanged(
                conn, row["id"], row["file_size"], row["mtime_ns"],
                ffprobe_status="ok", **fields)
        if updated:
            stats["probed"] += 1
        else:
            # Строка каталога изменилась, пока шёл FFprobe: результат
            # отброшен, запись остаётся ожидающей повторной обработки.
            stats["skipped_stale"] += 1
            log.info("video probe: catalog row for %s changed during probe; "
                     "result discarded", row["relative_path"])
        ctx.progress(index / total,
                     f"FFprobe: {index}/{total}; готово {stats['probed']}")
    return stats