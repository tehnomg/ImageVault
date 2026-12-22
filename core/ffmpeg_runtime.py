"""ImageVault — FFmpeg runtime (этап C, спецификация C1 редакция 2.4).

Единственный потребитель пути ``runtime/ffmpeg/``. FFmpeg никогда не
ищется через PATH (решение C1-2): бинарники берутся только из фиксированного
комплекта ``runtime/ffmpeg/bin/`` относительно корня репозитория.

Модель проверок (C1 §3.2, §3.5):
  - лёгкая (status(full=False)): manifest читается и валиден, обязательные
    файлы присутствуют, размеры совпадают с manifest (эвристика, не доказательство);
  - полная (status(full=True)): полный SHA-256 каждого обязательного файла
    (включая DLL), запуск ffmpeg/ffprobe с ``-version``, сверка версий;
  - кэш только внутри процесса; полная проверка выполняется после установки
    и гарантированно перед первой видеооперацией (``require_ok()``).

Модуль использует только stdlib и не скачивает ничего сам.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = PROJECT_ROOT / "runtime" / "ffmpeg"
BIN_DIR_NAME = "bin"
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1

# Состояния (C1 §3.2).
STATE_ABSENT = "absent"
STATE_MANIFEST_ERROR = "manifest_error"
STATE_INCOMPLETE = "incomplete"
STATE_HASH_MISMATCH = "hash_mismatch"
STATE_LAUNCH_FAILED = "launch_failed"
STATE_VERSION_MISMATCH = "version_mismatch"
STATE_LINK_ESCAPE = "link_escape"
STATE_OK = "ok"

CHECK_LIGHT = "light"
CHECK_FULL = "full"

# C2c.1: захватываем ВЕСЬ токен версии (до пробела) и отдельно валидируем его
# грамматикой _VERSION_TOKEN_RE. Это нужно для сборок BtbN, где токен имеет
# вид "n9.1-55-g7b14643730-20261222" (префикс 'n' и суффиксы сборки), а также
# для master-сборок вида "N-130566-g43ba638651". Полный токен сохраняется для
# точной сверки с manifest.version (pin конкретной сборки).
_VERSION_RE = re.compile(r"(?:ffmpeg|ffprobe|ffplay)\s+version\s+(\S+)")
# Грамматика допустимого токена версии (strict, не permissive). Ровно два
# подтверждённых формата; всё остальное отклоняется:
#   1) "[nN]?<число>.<число>[(.|-|+)<буквы-цифры>]*" — цифровая версия с
#      необязательным префиксом n/N и суффиксами сборки: 8.1, 7.1.1,
#      9.1.100-abc, BtbN n9.1-55-g7b14643730-20261222;
#   2) "[nN]-<число>-g<hex>[-<8 цифр>]?" — формат master (git describe) с
#      точными ограничениями: hash — только шестнадцатеричные символы, дата
#      необязательна и при наличии состоит ровно из 8 цифр, любые дополнительные
#      суффиксы запрещены: N-130566-g43ba638651, N-130566-g43ba638651-20261222.
# Отклоняются в т.ч. одиночное число ("2"), "n9", "n9-55", "N+130566",
# "N.130566", "12abc", "N-130566-g43ba638651-extra",
# "N-130566-g43ba638651-20261222-extra", "N-130566-gNOTHEX", произвольный
# текст ("blah") и строки без версии.
_VERSION_TOKEN_RE = re.compile(
    r"[nN]?\d+(?:\.\d+)+(?:[.+-][0-9A-Za-z]+)*"
    r"|[nN]-\d+-g[0-9A-Fa-f]+(?:-\d{8})?")

_LAUNCH_TIMEOUT_SECONDS = 30.0
_FFPROBE_TIMEOUT_SECONDS = 60.0


class FFmpegRuntimeError(RuntimeError):
    """Базовая ошибка runtime FFmpeg."""


class RuntimeAbsentError(FFmpegRuntimeError):
    """Комплект runtime/ffmpeg не установлен."""


class ManifestError(FFmpegRuntimeError):
    """manifest.json отсутствует, не читается или неизвестен."""


class IncompleteKitError(FFmpegRuntimeError):
    """Обязательный файл (exe или DLL) отсутствует."""


class HashMismatchError(FFmpegRuntimeError):
    """SHA-256 файла не совпал с manifest."""


class LaunchError(FFmpegRuntimeError):
    """Бинарник не запускается, превышен таймаут или вывод не разобрать."""


class VersionMismatchError(FFmpegRuntimeError):
    """Версии ffmpeg/ffprobe/manifest не согласованы."""


class LinkEscapeError(FFmpegRuntimeError):
    """Фактический путь файла (symlink/junction) выходит за runtime-каталог."""


@dataclass(frozen=True)
class FFmpegStatus:
    """Результат проверки. Поля — только сериализуемые типы (C1 §3.3)."""

    state: str
    runtime_dir: Path | None
    manifest: dict | None
    ffmpeg_version: str | None
    ffprobe_version: str | None
    details: list
    checked_at: str | None
    check_level: str


@dataclass(frozen=True)
class ToolPaths:
    ffmpeg: Path
    ffprobe: Path
    ffplay: Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_path(runtime_dir: Path) -> Path:
    return runtime_dir / MANIFEST_NAME


def bin_dir(runtime_dir: Path) -> Path:
    return runtime_dir / BIN_DIR_NAME


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# Ревью C2a, раунд 3, пункт 1: все три бинарника обязательны.
_REQUIRED_EXES = ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe")


def validate_manifest_paths(manifest: dict) -> list:
    """Строгая валидация путей manifest.files[] (ревью C2a, раунд 2).

    Возвращает список ошибок (пустой = валиден). Правила:
      - только относительные пути внутри runtime-каталога (без дисков,
        UNC и ведущего ``/``);
      - без компонента ``..`` (защита от traversal за пределы каталога);
      - разделители нормализуются ``\\`` -> ``/``;
      - без дублирующихся путей (после нормализации, регистронезависимо);
      - sha256 — ровно 64 строчных шестнадцатеричных символа;
      - обязательные ``bin/ffmpeg.exe``, ``bin/ffprobe.exe`` и
        ``bin/ffplay.exe`` присутствуют как required-записи
        (required=true) и лежат непосредственно в ``bin/`` (раунд 3).
    """
    errors: list = []
    seen: set = set()
    # Имя -> "required" | "optional" | "structure" (первое вхождение).
    exes: dict = {}
    for index, entry in enumerate(manifest.get("files") or []):
        raw = entry.get("path")
        if not isinstance(raw, str) or not raw:
            errors.append(f"files[{index}]: path отсутствует или не строка")
            continue
        normalized = raw.replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            errors.append(f"files[{index}]: абсолютный путь {raw!r}")
            continue
        parts = normalized.split("/")
        if any(part in ("", ".", "..") for part in parts):
            errors.append(f"files[{index}]: путь содержит ``..``/``.``/пустой "
                          f"компонент или выходит за runtime-каталог: {raw!r}")
            continue
        if normalized.lower() in seen:
            errors.append(f"files[{index}]: дублирующийся путь {raw!r}")
            continue
        seen.add(normalized.lower())
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            errors.append(f"files[{index}]: некорректный sha256 для {raw!r}")
        base = parts[-1]
        if base in _REQUIRED_EXES:
            if len(parts) >= 2 and parts[-2] == BIN_DIR_NAME:
                exes.setdefault(base, "required" if entry.get("required", True)
                                else "optional")
            else:
                exes.setdefault(base, "structure")
                errors.append(
                    f"files[{index}]: структура пути — {base} должен "
                    f"лежать непосредственно в {BIN_DIR_NAME}/: {raw!r}")
    for name in _REQUIRED_EXES:
        status_ = exes.get(name)
        if status_ is None:
            errors.append(
                f"в manifest нет обязательного файла {BIN_DIR_NAME}/{name}")
        elif status_ == "optional":
            errors.append(
                f"{BIN_DIR_NAME}/{name}: запись присутствует, но "
                "required=false — обязательный бинарник должен быть "
                "required=true")
    return errors


def _load_manifest(runtime_dir: Path):
    """Возвращает (manifest, error_state, details)."""
    path = manifest_path(runtime_dir)
    # Ревью C2a, раунд 5: containment manifest.json проверяется ДО
    # is_file()/read_text(). Fail-closed: ошибка resolve трактуется как
    # escape, а не как «путь безопасен»; чтение — только по resolved-пути.
    resolved_manifest, link_error = resolve_within(runtime_dir, path)
    if link_error:
        return None, STATE_LINK_ESCAPE, [f"manifest.json: {link_error}"]
    if not resolved_manifest.is_file():
        return None, STATE_ABSENT, ["manifest.json отсутствует"]
    try:
        manifest = json.loads(resolved_manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, STATE_MANIFEST_ERROR, [f"manifest не читается: {exc}"]
    if not isinstance(manifest, dict):
        return None, STATE_MANIFEST_ERROR, ["manifest не является JSON-объектом"]
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        return (None, STATE_MANIFEST_ERROR,
                [f"неизвестный manifest_version: {manifest.get('manifest_version')!r}"])
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        return None, STATE_MANIFEST_ERROR, ["manifest.files отсутствует или пуст"]
    for entry in files:
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("path"), str)
                or not isinstance(entry.get("sha256"), str)):
            return (None, STATE_MANIFEST_ERROR,
                    ["manifest.files[]: запись без поля path или sha256"])
    path_errors = validate_manifest_paths(manifest)
    if path_errors:
        return None, STATE_MANIFEST_ERROR, path_errors
    return manifest, None, []


def resolve_within(base: Path, candidate: Path):
    """Фактический путь candidate относительно base (ревью C2a, раунд 3).

    Возвращает ``(resolved_path, error)``. Lexical-проверка manifest уже
    выполнена; здесь сравнивается РЕАЛЬНЫЙ путь (после раскрытия symlink
    и Windows junction/reparse point) с корнем: разрешённый путь обязан
    оставаться внутри ``base``.

    Fail-closed: любая ошибка ``resolve()`` (недоступная или циклическая
    ссылка, реparse-точка без прав) — ошибка, а не доверие пути.
    """
    try:
        resolved_root = Path(base).resolve()
        resolved = Path(candidate).resolve()
    except OSError as exc:
        return None, f"не удалось разрешить фактический путь {candidate}: {exc}"
    if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
        return None, (f"фактический путь вне {base}: "
                      f"{candidate} -> {resolved}")
    return resolved, None


def _required_files(manifest: dict) -> list:
    return [entry for entry in manifest["files"] if entry.get("required", True)]


def _light_check(runtime_dir: Path):
    """Возвращает (state, details, manifest). Размеры — эвристика (C1 §3.5.1)."""
    manifest, error, details = _load_manifest(runtime_dir)
    if error:
        return error, details, manifest
    missing = []
    size_bad = []
    escapes = []
    for entry in _required_files(manifest):
        path = runtime_dir / entry["path"]
        # Symlink/junction escape — до чтения, хеширования и запуска.
        resolved, link_error = resolve_within(runtime_dir, path)
        if link_error:
            escapes.append(f"{entry['path']}: {link_error}")
            continue
        if not resolved.is_file():
            missing.append(entry["path"])
            continue
        expected_size = entry.get("size")
        if isinstance(expected_size, int) and expected_size > 0:
            # Раунд 4: статистика — по разрешённому пути, не по lexically-
            # собранному ``path``.
            actual_size = resolved.stat().st_size
            if actual_size != expected_size:
                size_bad.append(f"{entry['path']}: manifest {expected_size}, найдено {actual_size}")
    if escapes:
        return (STATE_LINK_ESCAPE,
                details + escapes,
                manifest)
    if missing:
        return (STATE_INCOMPLETE,
                details + ["нет обязательных файлов: " + ", ".join(missing)],
                manifest)
    if size_bad:
        return (STATE_HASH_MISMATCH,
                details + ["размер не совпадает с manifest (подтвердите полной проверкой): "
                           + "; ".join(size_bad)],
                manifest)
    return STATE_OK, [], manifest


def _parse_version(stdout: str) -> str | None:
    """Версия из вывода ``ffmpeg/ffprobe/ffplay -version`` либо None.

    C2c.1: возвращает полный токен версии (например,
    ``n9.1-55-g7b14643730-20261222``), если он соответствует грамматике
    _VERSION_TOKEN_RE; иначе None. Контракт (str | None) не изменён.
    """
    match = _VERSION_RE.search(stdout or "")
    if match is None:
        return None
    token = match.group(1)
    if _VERSION_TOKEN_RE.fullmatch(token) is None:
        return None
    return token


def _tool_path(manifest: dict, runtime_dir: Path, name: str) -> Path | None:
    for entry in manifest["files"]:
        if entry["path"].replace("\\", "/").endswith("/" + name) or entry["path"] == name:
            return runtime_dir / entry["path"]
    return None


def _full_check(runtime_dir: Path, manifest: dict):
    """Возвращает (state, details, ffmpeg_version, ffprobe_version)."""
    details: list = []
    # 1. Полный SHA-256 каждого обязательного файла (включая DLL).
    #    Symlink/junction escape проверяется до чтения и хеширования.
    for entry in _required_files(manifest):
        path = runtime_dir / entry["path"]
        resolved, link_error = resolve_within(runtime_dir, path)
        if link_error:
            return (STATE_LINK_ESCAPE,
                    details + [f"{entry['path']}: {link_error}"], None, None)
        if not resolved.is_file():
            return STATE_INCOMPLETE, details + [f"нет файла {entry['path']}"], None, None
        # Раунд 4: хеширование — по разрешённому пути.
        actual = _sha256(resolved)
        if actual != entry["sha256"]:
            return (STATE_HASH_MISMATCH,
                    details + [f"{entry['path']}: ожидался {entry['sha256']}, найден {actual}"],
                    None, None)
    # 2. Запуск обоих бинарников.
    ffmpeg_exe = _tool_path(manifest, runtime_dir, "ffmpeg.exe")
    ffprobe_exe = _tool_path(manifest, runtime_dir, "ffprobe.exe")
    if ffmpeg_exe is None or ffprobe_exe is None:
        return STATE_INCOMPLETE, details + ["в manifest нет ffmpeg.exe или ffprobe.exe"], None, None
    # Раунд 4: непосредственно перед запуском — повторная проверка
    # containment; в run_tool передаётся разрешённый путь.
    launch: dict = {}
    for name, exe in (("ffmpeg", ffmpeg_exe), ("ffprobe", ffprobe_exe)):
        resolved_exe, link_error = resolve_within(runtime_dir, exe)
        if link_error:
            return (STATE_LINK_ESCAPE,
                    details + [f"{name}: {link_error}"], None, None)
        launch[name] = resolved_exe
    try:
        ffmpeg_result = run_tool(launch["ffmpeg"], ["-version"],
                                 timeout=_LAUNCH_TIMEOUT_SECONDS)
        ffprobe_result = run_tool(launch["ffprobe"], ["-version"],
                                  timeout=_LAUNCH_TIMEOUT_SECONDS)
    except FFmpegRuntimeError as exc:
        return STATE_LAUNCH_FAILED, details + [str(exc)], None, None
    for name, result in (("ffmpeg", ffmpeg_result), ("ffprobe", ffprobe_result)):
        if result.returncode != 0:
            tail = (result.stderr or "").strip()[-500:]
            return (STATE_LAUNCH_FAILED,
                    details + [f"{name}: код возврата {result.returncode}; {tail}"],
                    None, None)
    ffmpeg_version = _parse_version(ffmpeg_result.stdout)
    ffprobe_version = _parse_version(ffprobe_result.stdout)
    if ffmpeg_version is None or ffprobe_version is None:
        return (STATE_LAUNCH_FAILED,
                details + ["не удалось разобрать версию из вывода -version"],
                None, None)
    # 3. Согласованность версий.
    if ffmpeg_version != ffprobe_version:
        return (STATE_VERSION_MISMATCH,
                details + [f"ffmpeg {ffmpeg_version} != ffprobe {ffprobe_version}"],
                ffmpeg_version, ffprobe_version)
    manifest_version = manifest.get("version")
    if isinstance(manifest_version, str) and manifest_version and ffmpeg_version != manifest_version:
        return (STATE_VERSION_MISMATCH,
                details + [f"фактическая версия {ffmpeg_version} != manifest.version {manifest_version}"],
                ffmpeg_version, ffprobe_version)
    return STATE_OK, details, ffmpeg_version, ffprobe_version


# Кэш только внутри процесса (решение C1-3): ключ — эвристика
# (идентичность manifest + size/mtime_ns каждого обязательного файла).
_CACHE: dict = {}


def _cache_key(runtime_dir: Path, manifest: dict):
    """Ключ кэша: size/mtime_ns И идентичность фактического пути (resolved).

    Раунд 4: подмена junction/symlink инвалидирует кэш, даже если внешний
    файл сохранил те же размер и mtime_ns.

    Раунд 5: ``stat()`` по manifest выполняется НЕ раньше проверки
    containment — ``resolve_within()`` вызывается непосредственно перед
    ``stat()``; при escape функция возвращает ``None`` и вызывающий не
    обращается к кэшу и не кэширует результат (fail-closed).
    """
    parts = []
    resolved_manifest, link_error = resolve_within(
        runtime_dir, manifest_path(runtime_dir))
    if link_error:
        return None
    try:
        stat = resolved_manifest.stat()
        parts.append(("manifest", stat.st_mtime_ns, stat.st_size,
                      str(resolved_manifest)))
    except OSError:
        parts.append(("manifest", None, None, None))
    for entry in _required_files(manifest):
        path = runtime_dir / entry["path"]
        resolved, link_error = resolve_within(runtime_dir, path)
        if link_error:
            return None
        try:
            stat = resolved.stat()
            parts.append((entry["path"], stat.st_size, stat.st_mtime_ns,
                          str(resolved)))
        except OSError:
            parts.append((entry["path"], None, None, None))
    return tuple(parts)


def status(*, full: bool = False, runtime_dir: Path | None = None) -> FFmpegStatus:
    """Лёгкая (``full=False``) или полная (``full=True``) проверка.

    ``runtime_dir`` — параметр для тестов; по умолчанию ``RUNTIME_DIR``.
    """
    directory = Path(runtime_dir) if runtime_dir else RUNTIME_DIR
    manifest, error, details = _load_manifest(directory)
    if error:
        # В состоянии absent каталог отсутствует — сообщаем null (C1 §3.3:
        # runtime_dir сериализуется в строку или null).
        reported_dir = None if error == STATE_ABSENT else directory
        return FFmpegStatus(error, reported_dir, manifest, None, None,
                            details, _now(), CHECK_LIGHT)
    # Раунд 4 (A): containment всех обязательных путей проверяется ДО
    # вычисления cache key и ДО обращения к кэшу — подмена junction/
    # symlink замечается, даже если внешний файл сохранил размер и mtime
    # и кэшированный результат мог бы пройти по ключу. Escape не
    # кэшируется: каждая проверка resolving заново (дешевле, чем ошибка).
    escaped: list = []
    for entry in _required_files(manifest):
        path = directory / entry["path"]
        resolved, link_error = resolve_within(directory, path)
        if link_error:
            escaped.append(f"{entry['path']}: {link_error}")
    if escaped:
        return FFmpegStatus(STATE_LINK_ESCAPE, directory, manifest, None, None,
                            escaped, _now(), CHECK_FULL if full else CHECK_LIGHT)
    key = _cache_key(directory, manifest)
    # Раунд 5: key=None — повторная проверка containment не пройдена
    # (manifest или обязательный файл разрешаются вне runtime). Кэш не
    # читается и не пишется; результат вычисляется заново и не кэшируется
    # (fail-closed). На практике до сюда escape не доходит: и _load_manifest,
    # и pre-check выше уже отказали бы, но защита не должна зависеть от
    # порядка вызовов.
    cacheable = key is not None
    cache_slot = _CACHE.get(str(directory)) if cacheable else None
    if cache_slot is not None and cache_slot["key"] == key:
        cached = cache_slot["status"]
        if not full or cached.check_level == CHECK_FULL:
            return cached
    if full:
        state, full_details, ffmpeg_version, ffprobe_version = _full_check(directory, manifest)
        result = FFmpegStatus(state, directory, manifest, ffmpeg_version, ffprobe_version,
                              full_details, _now(), CHECK_FULL)
        if cacheable:
            _CACHE[str(directory)] = {"key": key, "status": result}
        return result
    state, light_details, manifest = _light_check(directory)
    result = FFmpegStatus(state, directory, manifest, None, None,
                          light_details, _now(), CHECK_LIGHT)
    # Лёгкий результат не затирает кэшированную полную проверку того же ключа.
    if cacheable and not (cache_slot is not None and cache_slot["key"] == key
                          and cache_slot["status"].check_level == CHECK_FULL):
        _CACHE[str(directory)] = {"key": key, "status": result}
    return result


def clear_cache() -> None:
    """Сбрасывает внутрипроцессный кэш (новый «процесс» в тестах)."""
    _CACHE.clear()


def _error_for(state: str, details: list) -> FFmpegRuntimeError:
    text = "; ".join(details) if details else state
    if state == STATE_ABSENT:
        return RuntimeAbsentError(text)
    if state == STATE_MANIFEST_ERROR:
        return ManifestError(text)
    if state == STATE_INCOMPLETE:
        return IncompleteKitError(text)
    if state == STATE_HASH_MISMATCH:
        return HashMismatchError(text)
    if state == STATE_LAUNCH_FAILED:
        return LaunchError(text)
    if state == STATE_VERSION_MISMATCH:
        return VersionMismatchError(text)
    if state == STATE_LINK_ESCAPE:
        return LinkEscapeError(text)
    return FFmpegRuntimeError(text)


def require_ok(*, runtime_dir: Path | None = None) -> ToolPaths:
    """Пути комплекта; бросает типизированную ошибку, если состояние не ``ok``.

    Точка входа всех видео-операций этапа D. Гарантирует, что перед возвратом
    выполнена полная SHA-256-проверка (кэш допустим, если он полный и свежий).
    """
    directory = Path(runtime_dir) if runtime_dir else RUNTIME_DIR
    result = status(full=True, runtime_dir=directory)
    if result.state != STATE_OK:
        raise _error_for(result.state, result.details)
    manifest = result.manifest or {}

    def resolved_tool(name: str) -> Path:
        # Раунд 4: потребители получают разрешённые пути; containment
        # перепроверяется (после STATUS_OK так и должно быть, но fail-closed).
        exe = _tool_path(manifest, directory, name) or bin_dir(directory) / name
        resolved, link_error = resolve_within(directory, exe)
        if link_error:
            raise _error_for(STATE_LINK_ESCAPE, [f"{name}: {link_error}"])
        return resolved

    return ToolPaths(ffmpeg=resolved_tool("ffmpeg.exe"),
                     ffprobe=resolved_tool("ffprobe.exe"),
                     ffplay=resolved_tool("ffplay.exe"))


def run_tool(exe: Path, args: list, *, timeout: float = _LAUNCH_TIMEOUT_SECONDS):
    """Безопасный запуск: список аргументов (без shell), capture, timeout,
    ``CREATE_NO_WINDOW`` на Windows (паттерн ``core/ocr.py``)."""
    try:
        return subprocess.run(
            [str(exe), *[str(item) for item in args]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise LaunchError(
            f"{exe}: превышен таймаут {timeout}s (процесс остановлен)"
        ) from exc


def ffprobe_json(media_path: Path, *, timeout: float = _FFPROBE_TIMEOUT_SECONDS,
                 runtime_dir: Path | None = None) -> dict:
    """Контракт этапа D: ``ffprobe -of json`` по файлу (C1 §3.3)."""
    paths = require_ok(runtime_dir=runtime_dir)
    result = run_tool(
        paths.ffprobe,
        ["-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(media_path)],
        timeout=timeout,
    )
    if result.returncode != 0:
        tail = (result.stderr or "").strip()[-2000:]
        raise LaunchError(f"ffprobe: код возврата {result.returncode}; {tail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise LaunchError(f"ffprobe: вывод не является JSON: {exc}") from exc


def status_to_json(result: FFmpegStatus) -> dict:
    """JSON-безопасный mapper (C1 §3.3, исправление 3): ``runtime_dir`` —
    строка или ``null``; ни одного несериализуемого объекта Python."""
    return {
        "state": result.state,
        "runtime_dir": str(result.runtime_dir) if result.runtime_dir is not None else None,
        "manifest": result.manifest,
        "ffmpeg_version": result.ffmpeg_version,
        "ffprobe_version": result.ffprobe_version,
        "details": list(result.details),
        "checked_at": result.checked_at,
        "check_level": result.check_level,
    }