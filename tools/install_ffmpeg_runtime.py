"""ImageVault — установщик комплекта FFmpeg runtime (этап C, C1 §4, редакция 2.4).

Отдельный CLI-компонент (решение C1-4): не связан со сканером, job_manager
и ``app.py``; работает независимо от UI и от запущенного приложения.
Приложение его не вызывает и ничего не скачивает молча.

Режимы:
  python tools/install_ffmpeg_runtime.py                 # сеть (manifest.source.url)
  python tools/install_ffmpeg_runtime.py --archive P.zip # офлайн/ручная установка

Конвейер (C1 §4.2): блокировка -> recovery -> manifest -> архив (SHA-256 до
распаковки) -> staging (Zip Slip, zip-bomb) -> проверка комплекта (exe+DLL,
SHA-256, запуск) -> проверка занятости -> переключение (8a/8b) -> полная
проверка -> удаление .old только после успеха (иначе rollback).

Журнал ``runtime/ffmpeg.install.json`` пишется атомарно (уникальный временный
файл + ``os.replace``); журнал — подсказка, диск — источник истины: recovery
классифицирует ситуацию по фактическому наличию каталогов (C1 §4.3).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core.ffmpeg_runtime as ffr

JOURNAL_NAME = "ffmpeg.install.json"
LOCK_NAME = "ffmpeg.install.lock"

MAX_ARCHIVE_BYTES = 512 * 1024 * 1024        # страховка от «архива на 40 ГБ»
MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # zip-bomb
MAX_ENTRIES = 5000
DOCUMENT_NAMES = ("manifest.json", "LICENSE-ffmpeg.txt", "NOTICE.txt")

# Допустимые статусы журнала (ревью C2a, раунд 2). Recovery трактует
# незавершённой транзакцией ТОЛЬКО статусы из IN_PROGRESS_STATUSES;
# неизвестный или некорректный статус им не является.
JOURNAL_DONE = "done"
IN_PROGRESS_STATUSES = frozenset({
    "planned", "archive_downloaded", "archive_verified",
    "staging_ready", "renamed_old", "swapped",
})
KNOWN_JOURNAL_STATUSES = IN_PROGRESS_STATUSES | frozenset({
    JOURNAL_DONE, "rolled_back", "recovered_restored_old",
    "failed_first_install",
})


class InstallerError(RuntimeError):
    """Отказ установщика (артефакт, проверка, блокировка)."""


class InstallerBusy(InstallerError):
    """Установка уже выполняется другим процессом."""


# ---------------------------------------------------------------------------
# Блокировка установщика (C1, правка 2.2-3)
# ---------------------------------------------------------------------------

_STILL_ACTIVE = 259                # GetExitCodeProcess: процесс ещё работает
_WIN_ERROR_ACCESS_DENIED = 5       # процесс существует, но прав нет
_WIN_ERROR_INVALID_PARAMETER = 87  # PID не существует


def _last_win32_error() -> int:
    import ctypes
    return ctypes.get_last_error()


def _pid_alive_windows(pid: int, *, kernel32=None, last_error_fn=None) -> bool:
    """Живость PID через Win32 API с различением кодов ошибок.

    Возвращает True, когда блокировку нужно считать занятой:
      - процесс реально работает (STILL_ACTIVE);
      - Access denied — процесс существует, но прав нет (неопределённо);
      - любые прочие неопределённые сбои API.
    False — только подтверждённое отсутствие: PID не существует
    (ERROR_INVALID_PARAMETER) либо процесс завершён (код выхода != 259).
    """
    import ctypes
    from ctypes import wintypes
    if kernel32 is None:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD)]
    last_error_fn = last_error_fn or _last_win32_error
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not handle:
        error = last_error_fn()
        if error == _WIN_ERROR_INVALID_PARAMETER:
            return False  # подтверждённо: PID не существует
        # ERROR_ACCESS_DENIED (5) и прочие ошибки — считаем блокировку занятой.
        return True
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True  # сбой API — неопределённо, блокировку не крадём
        return exit_code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    """Владелец lock-файла жив => блокировка занята (ревью C2a, раунд 2).

    Различает: подтверждённо живой PID, подтверждённо завершённый,
    неопределённые ошибки (занята) — на Windows по кодам Win32 API.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False  # подтверждённо: процесс завершён
    except PermissionError:
        return True   # существует, но прав нет — считаем занятой
    except OSError:
        return True   # неопределённо — считаем занятой, lock не удаляем


def _read_lock_pid(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pid = data.get("pid")
        return int(pid) if isinstance(pid, int) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def acquire_lock(parent: Path):
    """Эксклюзивная блокировка на весь цикл. Возвращает функцию освобождения."""
    path = parent / LOCK_NAME
    for _ in range(2):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pid = _read_lock_pid(path)
            if pid is None:
                # Повреждённый lock без читального pid — владелец неопределён;
                # безопаснее считать блокировку занятой и не удалять её.
                raise InstallerBusy("блокировка: владелец не определён — "
                                    "установка считается занятой")
            if _pid_alive(pid):
                raise InstallerBusy(f"установка уже выполняется (pid {pid})")
            # Устаревшая блокировка мёртвого процесса — краём и повторяем.
            path.unlink(missing_ok=True)
            continue
        else:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "started_at": ffr._now()}, stream)
            return lambda: path.unlink(missing_ok=True)
    raise InstallerBusy("блокировка установщика не может быть получена")


# ---------------------------------------------------------------------------
# Журнал установки (C1 §4.2; атомарная запись, правки 2.2-3)
# ---------------------------------------------------------------------------

class InstallJournal:
    """Журнал — подсказка; диск — источник истины (C1 §4.3, исправление 1)."""

    def __init__(self, path: Path):
        self.path = path
        self.data = {"journal_version": 1, "status": None, "history": []}

    @classmethod
    def load(cls, path: Path) -> "InstallJournal":
        journal = cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("journal_version") == 1:
                journal.data = data
        except (OSError, json.JSONDecodeError):
            pass  # повреждённый/обрезанный журнал = «отсутствует» (C1, тест 30)
        return journal

    def record(self, step: str, **info) -> None:
        self.data["status"] = step
        entry = {"step": step, "at": ffr._now()}
        entry.update(info)
        self.data.setdefault("history", []).append(entry)
        # Атомарная запись: уникальный временный файл + os.replace.
        temporary = self.path.with_name(
            f"{self.path.name}.{os.getpid()}-{time.time_ns()}.tmp")
        temporary.write_text(json.dumps(self.data, ensure_ascii=False, indent=1),
                             encoding="utf-8")
        os.replace(temporary, self.path)


def _read_journal_status(journal_path: Path):
    """Статус журнала для recovery; невалидный JSON = None."""
    try:
        data = json.loads(journal_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data.get("status")
    except (OSError, json.JSONDecodeError):
        pass
    return None


# ---------------------------------------------------------------------------
# Распаковка: Zip Slip и zip-bomb (C1 §4.2 п.5, §6.1–6.2)
# ---------------------------------------------------------------------------

def extract_archive(archive: Path, staging: Path) -> None:
    staging = staging.resolve()
    total = 0
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        if len(members) > MAX_ENTRIES:
            raise InstallerError(f"слишком много записей в архиве: {len(members)} > {MAX_ENTRIES}")
        for member in members:
            total += member.file_size
            if total > MAX_UNCOMPRESSED_BYTES:
                raise InstallerError("суммарный размер распаковки превышает лимит (zip-bomb)")
            target = (staging / member.filename).resolve()
            if not target.is_relative_to(staging) and target != staging:
                raise InstallerError(f"Zip Slip: {member.filename}")
        bundle.extractall(staging)


def find_bin_dir(staging: Path) -> Path:
    """Находит каталог ``bin`` внутри распакованного архива (самый неглубокий,
    содержащий ffmpeg.exe)."""
    candidates = [path for path in staging.rglob("bin") if path.is_dir()]
    if not candidates:
        raise InstallerError("в архиве нет каталога bin")
    candidates.sort(key=lambda path: (len(path.relative_to(staging).parts), str(path)))
    for candidate in candidates:
        if (candidate / "ffmpeg.exe").is_file():
            return candidate
    raise InstallerError("в каталоге bin архива нет ffmpeg.exe")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_archive(archive: Path, manifest: dict) -> None:
    expected = (manifest.get("source") or {}).get("archive_sha256")
    if not expected:
        raise InstallerError("manifest.source.archive_sha256 отсутствует")
    actual = _sha256_file(archive)
    if actual != expected:
        raise InstallerError(f"SHA-256 архива не совпал: ожидался {expected}, найден {actual}")


def validate_staging_paths(staging: Path, manifest: dict) -> None:
    """Symlink/junction escape в staging — до чтения и хеширования
    (ревью C2a, раунд 3, пункт 2). Fail-closed по ffr.resolve_within.

    Zip-распаковка (поддерживаемый способ) создаёт только обычные файлы,
    поэтому проверка закрывает пост-распаковочные подмены и любые другие
    архиваторы/ручные вмешательства; для manifest-путей она выполняется
    сразу после promotion, до verify_kit и check_launch.
    """
    for entry in ffr._required_files(manifest):
        path = staging / entry["path"]
        resolved, link_error = ffr.resolve_within(staging, path)
        if link_error:
            raise InstallerError(f"staging: {entry['path']}: {link_error}")


def verify_kit(staging: Path, manifest: dict) -> None:
    """Наличие всех обязательных файлов (exe и DLL), SHA-256 и размеры.

    Раунд 4: хеширование, проверка существования и размера выполняются
    по разрешённому пути (после resolve_within), не по lexically-
    собранному; fail-closed поведение сохранено.
    """
    for entry in ffr._required_files(manifest):
        path = staging / entry["path"]
        resolved, link_error = ffr.resolve_within(staging, path)
        if link_error:
            raise InstallerError(f"staging: {entry['path']}: {link_error}")
        if not resolved.is_file():
            raise InstallerError(f"в архиве нет обязательного файла {entry['path']}")
        actual = _sha256_file(resolved)
        if actual != entry["sha256"]:
            raise InstallerError(
                f"{entry['path']}: SHA-256 не совпал (ожидался {entry['sha256']}, найден {actual})")
        expected_size = entry.get("size")
        if isinstance(expected_size, int) and expected_size > 0:
            if resolved.stat().st_size != expected_size:
                raise InstallerError(f"{entry['path']}: размер не совпал с manifest")


def check_launch(staging: Path, manifest: dict) -> None:
    """Запуск -version в staging до переключения (C1 §4.2 п.6).

    Раунд 4: containment перепроверяется, в run_tool передаётся
    разрешённый путь.
    """
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        exe = ffr._tool_path(manifest, staging, name)
        if exe is None:
            raise InstallerError(f"в manifest нет {name}")
        resolved, link_error = ffr.resolve_within(staging, exe)
        if link_error:
            raise InstallerError(f"staging: {name}: {link_error}")
        result = ffr.run_tool(resolved, ["-version"], timeout=30.0)
        if result.returncode != 0:
            tail = (result.stderr or "").strip()[-500:]
            raise InstallerError(f"{name}: код возврата {result.returncode}; {tail}")
        if ffr._parse_version(result.stdout) is None:
            raise InstallerError(f"{name}: не удалось разобрать версию из -version")


def dir_busy(target_bin: Path) -> bool:
    """Занятость целевого каталога работающим FFmpeg (C1 §4.2 п.7)."""
    if not target_bin.is_dir():
        return False
    for path in sorted(target_bin.rglob("*")):
        if not path.is_file():
            continue
        try:
            descriptor = os.open(path, os.O_RDWR)
        except OSError:
            return True
        os.close(descriptor)
    return False


# ---------------------------------------------------------------------------
# Recovery по фактическому состоянию каталогов (C1 §4.3; диск — источник истины)
# ---------------------------------------------------------------------------

def recover(runtime_dir: Path, *, status_fn=None) -> list:
    """Восстановление при старте установщика. Возвращает строки отчёта."""
    status_fn = status_fn or ffr.status
    report: list = []
    parent = runtime_dir.parent
    journal = InstallJournal.load(parent / JOURNAL_NAME)
    # Явная проверка допустимых статусов (ревью C2a, раунд 2): неизвестный
    # или некорректный статус — не подтверждение незавершённой транзакции.
    journal_status = journal.data.get("status")
    if journal_status is not None and journal_status not in KNOWN_JOURNAL_STATUSES:
        report.append(f"восстановление: неизвестный статус журнала "
                      f"{journal_status!r} — незавершённой транзакцией не считается")
    olds = sorted(parent.glob("ffmpeg.old-*"))
    stagings = sorted(parent.glob("ffmpeg.staging-*"))
    fails = sorted(parent.glob("ffmpeg.failed-*"))
    has_runtime = runtime_dir.is_dir()

    if has_runtime and olds:
        # C/D: переключение было (8a выполнен).
        status_result = status_fn(full=True, runtime_dir=runtime_dir)
        if status_result.state == ffr.STATE_OK:
            shutil.rmtree(olds[-1])
            if journal_status != JOURNAL_DONE:
                journal.record("done")
            report.append("восстановление: новая установка проверена, .old удалён")
        elif journal_status == JOURNAL_DONE:
            report.append("восстановление: journal=done, полная проверка не пройдена — "
                          ".old сохранён как последняя проверенная копия; "
                          + "; ".join(status_result.details))
        else:
            failed = parent / f"ffmpeg.failed-{time.time_ns()}"
            runtime_dir.rename(failed)
            olds[-1].rename(runtime_dir)
            journal.record("rolled_back")
            report.append("восстановление: rollback — новая установка в .failed, "
                          "старая возвращена в runtime/ffmpeg")
    elif not has_runtime and olds:
        # B: авария после 8a до записи журнала — восстанавливаем старую.
        status_result = status_fn(full=True, runtime_dir=olds[-1])
        if status_result.state == ffr.STATE_OK:
            olds[-1].rename(runtime_dir)
            journal.record("recovered_restored_old")
            report.append("восстановление: старая установка восстановлена из .old")
        else:
            report.append("восстановление: .old повреждён и оставлен как диагностический "
                          "артефакт; рекомендована переустановка; "
                          + "; ".join(status_result.details))
    elif has_runtime and stagings and not olds:
        # A: падение до переключений — целевой каталог цел; staging удалится
        # общим блоком очистки ниже.
        report.append("восстановление: падение до переключений; целевой каталог не тронут")
    elif has_runtime and not olds and not stagings:
        # G/H: первая установка, авария после 8b (или между удалением .old и
        # записью done) — журнальный статус различает лишь нарратив, алгоритм один.
        # Уточнение реализации: комплект на диске может штатно не совпадать с
        # manifest (старый kit + новый manifest перед переустановкой). Поэтому
        # treatment «.failed + absent» применяется, только если журнал в
        # процессе установки; иначе каталог остаётся на месте — последующая
        # установка всё равно его заменит.
        in_progress = journal_status in IN_PROGRESS_STATUSES
        status_result = status_fn(full=True, runtime_dir=runtime_dir)
        if status_result.state == ffr.STATE_OK:
            if journal_status != JOURNAL_DONE:
                journal.record("done")
            report.append("восстановление: установка проверена, журнал done")
        elif in_progress:
            failed = parent / f"ffmpeg.failed-{time.time_ns()}"
            runtime_dir.rename(failed)
            journal.record("failed_first_install")
            report.append("восстановление: первая установка не пройдена — комплект в "
                          ".failed, runtime absent; рекомендована переустановка; "
                          + "; ".join(status_result.details))
        else:
            report.append("восстановление: полная проверка не пройдена, но журнал не в "
                          "процессе (штатное состояние перед переустановкой либо "
                          "повреждённая старая установка); каталог оставлен; "
                          + "; ".join(status_result.details))
    elif not has_runtime and not olds and stagings:
        report.append("восстановление: остаточный staging будет удалён")
    else:
        report.append("восстановление: нечего восстанавливать")

    # staging — всегда переходный артефакт: удаляется в любом сценарии.
    if stagings:
        for staging in stagings:
            shutil.rmtree(staging)
        report.append("восстановление: staging удалён")

    # ffmpeg.failed-* — диагностические каталоги (ревью C2a, раунд 2).
    # Политика хранения: recovery НЕ удаляет их автоматически — они нужны
    # для диагностики проваленных установок. Оператор или отдельная ручная
    # очистка удаляет их явно; следующий запуск установщика их сохраняет.
    for failed in fails:
        report.append(f"восстановление: {failed.name} сохранён как "
                      "диагностический артефакт (автоочистка не выполняется)")
    return report


# ---------------------------------------------------------------------------
# Установка (C1 §4.2)
# ---------------------------------------------------------------------------

def _download(url: str, destination: Path) -> None:
    with urllib.request.urlopen(url) as response:  # noqa: S310 (фиксированный URL из manifest)
        received = 0
        with destination.open("wb") as stream:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                received += len(chunk)
                if received > MAX_ARCHIVE_BYTES:
                    raise InstallerError("архив превышает лимит размера")
                stream.write(chunk)


def install(runtime_dir: Path, *, archive: Path | None = None,
            status_fn=None) -> list:
    """Полный цикл установки. Возвращает строки отчёта (recovery + установка)."""
    status_fn = status_fn or ffr.status
    runtime_dir = Path(runtime_dir)
    parent = runtime_dir.parent
    parent.mkdir(parents=True, exist_ok=True)

    release = acquire_lock(parent)
    try:
        report = recover(runtime_dir, status_fn=status_fn)

        # 1. Проверка прав на запись.
        probe = parent / f".write-probe-{os.getpid()}"
        probe.touch()
        probe.unlink()

        # 2. Manifest (коммитится в Git; существует до установки).
        manifest, error, details = ffr._load_manifest(runtime_dir)
        if error:
            raise InstallerError(f"manifest: {error}: {'; '.join(details)}")
        journal = InstallJournal.load(parent / JOURNAL_NAME)
        journal.record("planned", manifest_version=manifest.get("manifest_version"))

        # 3. Архив: --archive либо сеть.
        temporary_dir = Path(tempfile.mkdtemp(prefix="iv-ffmpeg-"))
        try:
            if archive is not None:
                archive_file = Path(archive)
                if not archive_file.is_file():
                    raise InstallerError(f"архив не найден: {archive_file}")
            else:
                url = (manifest.get("source") or {}).get("url")
                if not url:
                    raise InstallerError("manifest.source.url отсутствует; "
                                         "используйте --archive (офлайн-режим)")
                archive_file = temporary_dir / "ffmpeg-archive.zip"
                _download(url, archive_file)
            journal.record("archive_downloaded", path=str(archive_file))

            # 4. SHA-256 архива до распаковки.
            verify_archive(archive_file, manifest)
            journal.record("archive_verified")

            # 5. Распаковка в staging + promotion bin + документы.
            staging = parent / f"ffmpeg.staging-{os.getpid()}-{time.time_ns()}"
            staging.mkdir(parents=True)
            try:
                extract_archive(archive_file, staging)
                source_bin = find_bin_dir(staging)
                target_bin = staging / "bin"
                if source_bin != target_bin:
                    target_bin.mkdir(parents=True, exist_ok=True)
                    for item in source_bin.iterdir():
                        shutil.move(str(item), str(target_bin / item.name))
                for name in DOCUMENT_NAMES:
                    source_document = runtime_dir / name
                    if source_document.is_file():
                        shutil.copy2(source_document, staging / name)

                # 6. Проверка комплекта и запуск в staging: сначала
                # symlink/junction escape (до чтения и хеширования),
                # затем состав, SHA-256 и запуск.
                validate_staging_paths(staging, manifest)
                verify_kit(staging, manifest)
                check_launch(staging, manifest)

                # 7. Проверка занятости целевого каталога (до переключения;
                # при отказе staging удаляется общим обработчиком ниже).
                if dir_busy(ffr.bin_dir(runtime_dir)):
                    raise InstallerError("runtime занят: завершите процессы "
                                         "ffmpeg/ffprobe и повторите установку")
                journal.record("staging_ready")
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise

            # 8. Переключение (8a/8b — как целое не атомарны).
            stamp = time.time_ns()
            old_dir = None
            if ffr.bin_dir(runtime_dir).is_dir():
                # Прежняя полная установка — резервная копия каталогом.
                old_dir = parent / f"ffmpeg.old-{stamp}"
                runtime_dir.rename(old_dir)
                journal.record("renamed_old")
            elif runtime_dir.is_dir():
                # Только manifest (первая установка): документация уже скопирована
                # в staging; каталог удаляется, чтобы при неудаче runtime остался
                # отсутствующим (C1 §4.2 шаг 9, правка 2.4).
                shutil.rmtree(runtime_dir)
            staging.rename(runtime_dir)
            journal.record("swapped")

            # 9. Полная проверка новой установки — до любого удаления .old.
            status_result = status_fn(full=True, runtime_dir=runtime_dir)
            if status_result.state != ffr.STATE_OK:
                failed = parent / f"ffmpeg.failed-{time.time_ns()}"
                runtime_dir.rename(failed)
                if old_dir is not None and old_dir.is_dir():
                    old_dir.rename(runtime_dir)
                    journal.record("rolled_back")
                    report.append("установка: полная проверка не пройдена — "
                                  "rollback, старая установка восстановлена; "
                                  + "; ".join(status_result.details))
                else:
                    journal.record("failed_first_install")
                    report.append("установка: полная проверка не пройдена (первая "
                                  "установка) — комплект в .failed, runtime absent; "
                                  "рекомендована переустановка; "
                                  + "; ".join(status_result.details))
                raise InstallerError("полная проверка новой установки не пройдена")

            # 10. Успех: только теперь удаляем .old.
            if old_dir is not None and old_dir.is_dir():
                shutil.rmtree(old_dir)
            journal.record("done")
            report.append("установка завершена: полная проверка пройдена")
            return report
        finally:
            shutil.rmtree(temporary_dir, ignore_errors=True)
    finally:
        release()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Установка комплекта FFmpeg runtime в runtime/ffmpeg/")
    parser.add_argument("--archive", type=Path, default=None,
                        help="локальный архив (офлайн-установка вместо сети)")
    parser.add_argument("--runtime-dir", type=Path, default=None,
                        help="каталог рантайма (по умолчанию runtime/ffmpeg)")
    args = parser.parse_args(argv)
    runtime_dir = args.runtime_dir or ffr.RUNTIME_DIR
    try:
        for line in install(runtime_dir, archive=args.archive):
            print(line)
        return 0
    except InstallerBusy as exc:
        print(f"[занято] {exc}")
        return 2
    except InstallerError as exc:
        print(f"[ошибка] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))