"""Тесты этапа C: tools/install_ffmpeg_runtime.py (матрица C1 §9, строки
13–15, 19–22, 26, 28–36).

Установщик гоняется на фейковых комплектах в ``tmp_path``; subprocess
эмулируется monkeypatch (паттерн tests/test_ocr.py); системный FFmpeg
не требуется. Сценарии аварий имитируются состояниями каталогов и журнала.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import core.ffmpeg_runtime as ffr
import install_ffmpeg_runtime as inst
from tests.test_ffmpeg_runtime import (
    _make_junction, _remove_junction, default_files, fake_run_tool,
    sha256_bytes, write_kit,
)

OLD_FILES = default_files()
NEW_FILES = dict(OLD_FILES)
NEW_FILES["bin/ffmpeg.exe"] = b"MZ-NEW-ffmpeg" + bytes(range(120))


def make_archive(root, files=None, *, top: str = "ffmpeg-test") -> Path:
    """Zip-архив со структурой ``<top>/bin/...``; путь к архиву."""
    files = OLD_FILES if files is None else files
    archive = Path(root) / f"archive-{sha256_bytes(b''.join(sorted(files.values()))[:64])}.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for rel, content in files.items():
            bundle.writestr(f"{top}/{rel}", content)
    return archive


def read_journal(runtime_dir: Path):
    path = runtime_dir.parent / inst.JOURNAL_NAME
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_journal(runtime_dir: Path, status: str) -> None:
    path = runtime_dir.parent / inst.JOURNAL_NAME
    path.write_text(json.dumps(
        {"journal_version": 1, "status": status, "history": []}),
        encoding="utf-8")


def olds(parent: Path) -> list:
    return sorted(parent.glob("ffmpeg.old-*"))


def set_archive_sha(runtime_dir: Path, archive: Path) -> None:
    """Синхронизирует manifest.source.archive_sha256 с фактическим архивом."""
    manifest_path = runtime_dir / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["source"]["archive_sha256"] = sha256_bytes(archive.read_bytes())
    manifest_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def stagings(parent: Path) -> list:
    return sorted(parent.glob("ffmpeg.staging-*"))


def fails(parent: Path) -> list:
    return sorted(parent.glob("ffmpeg.failed-*"))


@pytest.fixture(autouse=True)
def _clean_cache():
    ffr.clear_cache()
    yield
    ffr.clear_cache()


def _failing_status(*, full=False, runtime_dir=None):
    return ffr.FFmpegStatus(ffr.STATE_HASH_MISMATCH, runtime_dir, None,
                            None, None, ["тестовый провал"], None,
                            ffr.CHECK_FULL)


# ---------------------------------------------------------------------------
# Строки 13–15 — базовый конвейер
# ---------------------------------------------------------------------------

def test_13_zip_slip(tmp_path, monkeypatch):
    runtime_dir = make_archive_kit(tmp_path)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = tmp_path / "slip.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../../evil.exe", b"evil")
        bundle.writestr("ffmpeg-test/bin/ffmpeg.exe", OLD_FILES["bin/ffmpeg.exe"])
    set_archive_sha(runtime_dir, archive)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    assert not (tmp_path / "evil.exe").exists()
    assert not (runtime_dir.parent / "evil.exe").exists()
    assert stagings(runtime_dir.parent) == []


def make_archive_kit(tmp_path) -> Path:
    """Runtime-каталог с manifest (архив будет подменён на zip-slip)."""
    return write_kit(tmp_path / "runtime" / "ffmpeg")


def test_14_interrupted_extraction(tmp_path, monkeypatch):
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path)
    set_archive_sha(runtime_dir, archive)

    def no_bin(staging):
        raise inst.InstallerError("в архиве нет каталога bin")

    monkeypatch.setattr(inst, "find_bin_dir", no_bin)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    # Прежняя установка цела, staging удалён, .old не создан.
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == OLD_FILES["bin/ffmpeg.exe"]
    assert stagings(runtime_dir.parent) == []
    assert olds(runtime_dir.parent) == []


def test_15_offline_install(tmp_path, monkeypatch):
    """--archive: полная офлайн-установка нового комплекта."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, bin_files=OLD_FILES)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    report = inst.install(runtime_dir, archive=archive)
    assert any("завершена" in line for line in report)
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == NEW_FILES["bin/ffmpeg.exe"]
    assert olds(runtime_dir.parent) == []
    assert stagings(runtime_dir.parent) == []
    journal = read_journal(runtime_dir)
    assert journal is not None and journal["status"] == "done"
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK


def test_archive_sha_mismatch(tmp_path, monkeypatch):
    """SHA-256 архива сверяется до распаковки."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path)  # manifest ждёт sha256(b"archive")
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    assert stagings(runtime_dir.parent) == []


# ---------------------------------------------------------------------------
# Строки 19–22 — аварийные сценарии переключения
# ---------------------------------------------------------------------------

def test_19_crash_after_8a_before_journal(tmp_path, monkeypatch):
    """Авария после 8a до записи журнала: .old восстанавливается в runtime."""
    parent = tmp_path / "runtime"
    old_dir = write_kit(parent / "ffmpeg.old-111")
    staging = parent / "ffmpeg.staging-222"
    staging.mkdir(parents=True)
    (staging / "marker").write_text("x", encoding="utf-8")
    write_journal(parent / "ffmpeg", "staging_ready")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])

    report = inst.recover(parent / "ffmpeg")
    runtime_dir = parent / "ffmpeg"
    assert runtime_dir.is_dir()
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == OLD_FILES["bin/ffmpeg.exe"]
    assert olds(parent) == []
    assert stagings(parent) == []
    assert read_journal(runtime_dir)["status"] == "recovered_restored_old"
    assert any("восстановлена" in line for line in report)


def test_20_crash_after_8b_before_journal(tmp_path, monkeypatch):
    """Авария после 8b до записи журнала: успех — .old удалён; провал — rollback."""
    parent = tmp_path / "runtime"
    # Успех: новая установка цела, .old — прежняя.
    new_dir = write_kit(parent / "ffmpeg", manifest_files=NEW_FILES,
                        bin_files=NEW_FILES)
    old_dir = write_kit(parent / "ffmpeg.old-333")
    write_journal(new_dir, "renamed_old")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    inst.recover(new_dir)
    assert olds(parent) == []
    assert read_journal(new_dir)["status"] == "done"
    assert (new_dir / "bin" / "ffmpeg.exe").read_bytes() == NEW_FILES["bin/ffmpeg.exe"]

    # Провал: новая установка повреждена (байт изменён) — rollback к старой.
    ffr.clear_cache()
    broken = write_kit(tmp_path / "b" / "runtime" / "ffmpeg")
    target = broken / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0xFF]) + target.read_bytes()[1:])
    old_b = write_kit(tmp_path / "b" / "runtime" / "ffmpeg.old-444")
    write_journal(broken, "renamed_old")
    inst.recover(broken)
    assert (broken / "bin" / "ffmpeg.exe").read_bytes() == OLD_FILES["bin/ffmpeg.exe"]
    assert len(fails(tmp_path / "b" / "runtime")) == 1
    assert read_journal(broken)["status"] == "rolled_back"


def test_21_crash_on_cleanup(tmp_path, monkeypatch):
    """Журнал done + остатки: успех — остатки удалены; провал — .old сохранён."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    leftover_old = write_kit(parent / "ffmpeg.old-555")
    leftover_staging = parent / "ffmpeg.staging-666"
    leftover_staging.mkdir(parents=True)
    write_journal(runtime_dir, "done")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    inst.recover(runtime_dir)
    assert olds(parent) == []
    assert stagings(parent) == []
    assert read_journal(runtime_dir)["status"] == "done"

    # Провал полной проверки: .old сохранён как последняя проверенная копия.
    ffr.clear_cache()
    parent2 = tmp_path / "p2" / "runtime"
    runtime2 = write_kit(parent2 / "ffmpeg")
    target = runtime2 / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0x5A]) + target.read_bytes()[1:])
    old2 = write_kit(parent2 / "ffmpeg.old-777")
    write_journal(runtime2, "done")
    inst.recover(runtime2)
    assert olds(parent2) == [old2]  # .old не удалён
    assert read_journal(runtime2)["status"] == "done"


def test_22_busy_runtime(tmp_path, monkeypatch):
    """Занятый runtime: отказ без изменений на диске."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, bin_files=OLD_FILES)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    monkeypatch.setattr(inst, "dir_busy", lambda target_bin: True)
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == OLD_FILES["bin/ffmpeg.exe"]
    assert olds(runtime_dir.parent) == []
    assert stagings(runtime_dir.parent) == []


# ---------------------------------------------------------------------------
# Строки 26, 28–29 — полная проверка и порядок удаления .old
# ---------------------------------------------------------------------------

def test_26_idempotent_reinstall(tmp_path, monkeypatch):
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, bin_files=OLD_FILES)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    inst.install(runtime_dir, archive=archive)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    # Повторная установка того же архива идемпотентна.
    ffr.clear_cache()
    inst.install(runtime_dir, archive=archive)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert olds(runtime_dir.parent) == []
    assert stagings(runtime_dir.parent) == []
    assert read_journal(runtime_dir)["status"] == "done"


def test_28_full_check_failure_keeps_old(tmp_path, monkeypatch):
    """Неудачная полная проверка при обновлении: rollback, .old не удалён."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, bin_files=OLD_FILES)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    monkeypatch.setattr(ffr, "status", _failing_status)
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    # Старая установка восстановлена, неудачный комплект в .failed.
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == OLD_FILES["bin/ffmpeg.exe"]
    assert len(fails(runtime_dir.parent)) == 1
    assert olds(runtime_dir.parent) == []
    assert read_journal(runtime_dir)["status"] == "rolled_back"


def test_29_old_removed_only_after_full_check(tmp_path, monkeypatch):
    """Порядок: на момент полной проверки .old ещё существует; после успеха — нет."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, bin_files=OLD_FILES)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    observations: list = []
    real_status = ffr.status

    def recording_status(*, full=False, runtime_dir=None):
        result = real_status(full=full, runtime_dir=runtime_dir)
        if full and runtime_dir is not None:
            old_exists = bool(list(runtime_dir.parent.glob("ffmpeg.old-*")))
            observations.append(old_exists)
        return result

    monkeypatch.setattr(ffr, "status", recording_status)
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    inst.install(runtime_dir, archive=archive)
    # Первый вызов — предремон recovery (старый kit не совпадает с новым
    # manifest — штатное состояние перед переустановкой, .old ещё нет).
    # Второй — шаг 9: полная проверка при существующем .old.
    assert observations == [False, True]
    assert olds(runtime_dir.parent) == []  # после успеха .old удалён


# ---------------------------------------------------------------------------
# Строки 30, 32–33, 35–36 — журнал и первая установка
# ---------------------------------------------------------------------------

def test_30_corrupted_journal_recovery(tmp_path, monkeypatch):
    """Обрезанный журнал = «отсутствует»; recovery по состоянию каталогов."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    write_kit(parent / "ffmpeg.old-888")
    (parent / inst.JOURNAL_NAME).write_text('{ "journal_version": 1, "sta',
                                            encoding="utf-8")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    inst.recover(runtime_dir)
    assert olds(parent) == []
    journal = read_journal(runtime_dir)
    assert journal is not None and journal["status"] == "done"


def test_32_first_install_recovery_without_old(tmp_path, monkeypatch):
    """Первая установка без .old: успех — done; провал — .failed + absent."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    write_journal(runtime_dir, "staging_ready")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    inst.recover(runtime_dir)
    assert read_journal(runtime_dir)["status"] == "done"
    assert runtime_dir.is_dir()

    # Провал: комплект повреждён.
    ffr.clear_cache()
    broken = write_kit(tmp_path / "b" / "runtime" / "ffmpeg")
    target = broken / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0xA5]) + target.read_bytes()[1:])
    write_journal(broken, "staging_ready")
    inst.recover(broken)
    assert not broken.exists()
    assert len(fails(tmp_path / "b" / "runtime")) == 1
    assert read_journal(broken)["status"] == "failed_first_install"


def test_35_crash_between_old_removal_and_journal_done(tmp_path, monkeypatch):
    """Журнал swapped, .old нет: успех — done; провал — .failed + absent."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    write_journal(runtime_dir, "swapped")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    inst.recover(runtime_dir)
    assert read_journal(runtime_dir)["status"] == "done"

    ffr.clear_cache()
    broken = write_kit(tmp_path / "b" / "runtime" / "ffmpeg")
    target = broken / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0x3C]) + target.read_bytes()[1:])
    write_journal(broken, "swapped")
    inst.recover(broken)
    assert not broken.exists()
    assert read_journal(broken)["status"] == "failed_first_install"


def test_36_first_install_full_check_failure(tmp_path, monkeypatch):
    """Первая установка (только manifest): неудача полной проверки —
    комплект в .failed, runtime absent; попытка восстановления .old
    не предпринимается."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, include_bin=False)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    monkeypatch.setattr(ffr, "status", _failing_status)
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    assert not runtime_dir.exists()
    assert len(fails(runtime_dir.parent)) == 1
    assert olds(runtime_dir.parent) == []
    assert read_journal(runtime_dir)["status"] == "failed_first_install"


def test_first_install_success_manifest_only(tmp_path, monkeypatch):
    """Первая установка из manifest-only каталога завершается успехом."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, include_bin=False)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    inst.install(runtime_dir, archive=archive)
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == NEW_FILES["bin/ffmpeg.exe"]
    assert (runtime_dir / "manifest.json").is_file()
    assert olds(runtime_dir.parent) == []
    assert read_journal(runtime_dir)["status"] == "done"


# ---------------------------------------------------------------------------
# Строка 34 — блокировка и параллельные запуски
# ---------------------------------------------------------------------------

def test_recovery_boundary_no_journal_corrupted_kit(tmp_path, monkeypatch):
    """Граница recovery: журнал отсутствует + комплект повреждён — каталог
    остаётся на месте (не .failed); последующая установка его заменяет.
    Журнал завершённой/чужой операции (done, recovered_*) ведёт себя так же:
    он не в процессе установки, поэтому .failed не применяется."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg", manifest_files=NEW_FILES,
                            bin_files=NEW_FILES)
    target = runtime_dir / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0xFF]) + target.read_bytes()[1:])
    # Журнала нет вовсе.
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    report = inst.recover(runtime_dir)
    assert runtime_dir.is_dir()
    assert fails(parent) == []
    assert any("оставлен" in line for line in report)

    # Последующая установка заменяет повреждённый комплект.
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    inst.install(runtime_dir, archive=archive)
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == NEW_FILES["bin/ffmpeg.exe"]
    assert read_journal(runtime_dir)["status"] == "done"


def test_recovery_boundary_foreign_done_journal(tmp_path, monkeypatch):
    """Граница: журнал относится к завершённой операции (done), комплект
    повреждён — каталог остаётся на месте, .failed не создаётся."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    target = runtime_dir / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0x7E]) + target.read_bytes()[1:])
    write_journal(runtime_dir, "done")  # завершённая операция
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    report = inst.recover(runtime_dir)
    assert runtime_dir.is_dir()
    assert fails(parent) == []
    assert any("оставлен" in line for line in report)


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 2, пункт 1 — явная проверка статусов журнала
# ---------------------------------------------------------------------------

def test_journal_unknown_status_not_in_progress(tmp_path, monkeypatch):
    """Неизвестный/некорректный статус журнала — не подтверждение
    незавершённой транзакции: комплект не уводится в .failed."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    target = runtime_dir / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0x11]) + target.read_bytes()[1:])
    write_journal(runtime_dir, "mystery_step_from_another_tool")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    report = inst.recover(runtime_dir)
    assert runtime_dir.is_dir()
    assert fails(parent) == []
    assert any("неизвестный статус" in line for line in report)

    # Нестроковый статус (NaN-подмена: записан int) — так же не in-progress.
    ffr.clear_cache()
    (parent / inst.JOURNAL_NAME).write_text(
        json.dumps({"journal_version": 1, "status": 42, "history": []}),
        encoding="utf-8")
    report = inst.recover(runtime_dir)
    assert runtime_dir.is_dir()
    assert fails(parent) == []


def test_journal_known_in_progress_statuses_fail_to_failed(tmp_path, monkeypatch):
    """Каждый in-progress статус при провале полной проверки уводит
    комплект в .failed (явное покрытие списка IN_PROGRESS_STATUSES)."""
    for step in sorted(inst.IN_PROGRESS_STATUSES):
        ffr.clear_cache()
        root = tmp_path / f"s-{abs(hash(step))}"
        parent = root / "runtime"
        runtime_dir = write_kit(parent / "ffmpeg")
        target = runtime_dir / "bin" / "ffmpeg.exe"
        target.write_bytes(bytes([target.read_bytes()[0] ^ 0x66])
                           + target.read_bytes()[1:])
        write_journal(runtime_dir, step)
        monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
        inst.recover(runtime_dir)
        assert not runtime_dir.exists(), step
        assert len(fails(parent)) == 1, step
        assert read_journal(runtime_dir)["status"] == "failed_first_install", step


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 2, пункт 2 — Windows lock: коды ошибок API
# ---------------------------------------------------------------------------

class _FakeKernel32:
    """Эмуляция kernel32 для _pid_alive_windows (только нужные методы)."""

    def __init__(self, *, open_ok=True, exit_code=None, get_exit_ok=True):
        self.open_ok = open_ok
        self.exit_code = exit_code
        self.get_exit_ok = get_exit_ok
        self.closed: list = []

    def OpenProcess(self, access, inherit, pid):
        return 0x1234 if self.open_ok else 0

    def GetExitCodeProcess(self, handle, out):
        if not self.get_exit_ok:
            return 0
        import ctypes
        from ctypes import wintypes
        cell = ctypes.cast(out, ctypes.POINTER(wintypes.DWORD))
        cell.contents.value = self.exit_code
        return 1

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return 1


def test_pid_alive_live_process():
    """Живой PID (текущий процесс) — блокировка занята."""
    assert inst._pid_alive(os.getpid()) is True


def test_pid_alive_finished_process():
    """Подтверждённо завершённый процесс — блокировку можно красть."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert inst._pid_alive(proc.pid) is False


def test_pid_alive_nonexistent_pid():
    """ERROR_INVALID_PARAMETER — подтверждённо: PID не существует."""
    fake = _FakeKernel32(open_ok=False)
    assert inst._pid_alive_windows(999999, kernel32=fake,
                                   last_error_fn=lambda: 87) is False


def test_pid_alive_access_denied():
    """Access denied — процесс существует, но прав нет: считаем занятой."""
    fake = _FakeKernel32(open_ok=False)
    assert inst._pid_alive_windows(999999, kernel32=fake,
                                   last_error_fn=lambda: 5) is True


def test_pid_alive_undefined_api_error():
    """Прочие неопределённые ошибки Win32 — блокировку не удаляем."""
    fake = _FakeKernel32(open_ok=False)
    assert inst._pid_alive_windows(1, kernel32=fake,
                                   last_error_fn=lambda: 1460) is True


def test_pid_alive_get_exit_code_failure():
    """Сбой GetExitCodeProcess — неопределённо, считаем занятой."""
    fake = _FakeKernel32(open_ok=True, get_exit_ok=False)
    assert inst._pid_alive_windows(1, kernel32=fake) is True
    assert fake.closed == [0x1234]  # хендл закрыт


def test_pid_alive_exit_code_classification():
    """STILL_ACTIVE (259) — жив; любой другой код — завершён."""
    assert inst._pid_alive_windows(1, kernel32=_FakeKernel32(exit_code=259)) is True
    assert inst._pid_alive_windows(1, kernel32=_FakeKernel32(exit_code=0)) is False


def test_lock_unreadable_owner_is_busy(tmp_path):
    """Повреждённый lock без читального pid — владелец неопределён:
    блокировка считается занятой и не удаляется."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    lock_path = runtime_dir.parent / inst.LOCK_NAME
    lock_path.write_text("{corrupted", encoding="utf-8")
    with pytest.raises(inst.InstallerBusy):
        inst.acquire_lock(runtime_dir.parent)
    assert lock_path.is_file()  # lock не украден


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 2, пункт 3 — сохранение диагностических .failed
# ---------------------------------------------------------------------------

def test_failed_dirs_preserved_across_recoveries(tmp_path, monkeypatch):
    """Первая установка не прошла: .failed сохранён; следующий запуск
    recovery его НЕ удаляет (автоочистки нет)."""
    parent = tmp_path / "runtime"
    runtime_dir = write_kit(parent / "ffmpeg")
    target = runtime_dir / "bin" / "ffmpeg.exe"
    target.write_bytes(bytes([target.read_bytes()[0] ^ 0x99]) + target.read_bytes()[1:])
    write_journal(runtime_dir, "staging_ready")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    report = inst.recover(runtime_dir)
    assert not runtime_dir.exists()
    failed_dirs = fails(parent)
    assert len(failed_dirs) == 1
    assert any(".failed" in line or "не пройдена" in line for line in report)

    # Следующий запуск установщика: recovery не трогает .failed.
    ffr.clear_cache()
    report2 = inst.recover(runtime_dir)
    assert fails(parent) == failed_dirs
    assert any("диагностический артефакт" in line for line in report2)


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 2, пункт 4 — manifest отклоняется до staging
# ---------------------------------------------------------------------------

def test_install_rejects_bad_manifest_before_staging(tmp_path, monkeypatch):
    """Traversal в manifest: установщик отказывает до распаковки и до
    обращения к файлам staging."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    path = runtime_dir / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["files"][0]["path"] = "../evil.exe"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path)
    set_archive_sha(runtime_dir, archive)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    assert stagings(runtime_dir.parent) == []
    assert olds(runtime_dir.parent) == []
    # Журнал не двинут: отказ происходит до записи planned
    # (валидация manifest выполняется раньше).
    journal = read_journal(runtime_dir)
    assert journal is None or journal["status"] != "staging_ready"


def test_install_rejects_duplicate_manifest_paths(tmp_path, monkeypatch):
    """Дублирующиеся пути в manifest — отказ до staging."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    path = runtime_dir / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["files"].append(dict(data["files"][0]))
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path)
    set_archive_sha(runtime_dir, archive)
    with pytest.raises(inst.InstallerError):
        inst.install(runtime_dir, archive=archive)
    assert stagings(runtime_dir.parent) == []
    assert olds(runtime_dir.parent) == []


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 3, пункт 2 — symlink/junction escape в staging
# ---------------------------------------------------------------------------

def test_verify_kit_rejects_staging_escape(tmp_path):
    """Junction bin/ -> каталог вне staging: отказ до хеширования.
    Zip-распаковка создаёт только обычные файлы, поэтому проверка
    закрывает пост-распаковочные подмены и ручные вмешательства."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    manifest, error, _ = ffr._load_manifest(runtime_dir)
    assert error is None
    staging = tmp_path / "staging"
    external = tmp_path / "external-bin"
    for rel, content in OLD_FILES.items():
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    shutil.move(str(staging / "bin"), str(external))
    _make_junction(staging / "bin", external)
    try:
        with pytest.raises(inst.InstallerError):
            inst.validate_staging_paths(staging, manifest)
        with pytest.raises(inst.InstallerError):
            inst.verify_kit(staging, manifest)
    finally:
        _remove_junction(staging / "bin")


def test_verify_kit_normal_files_unchanged(tmp_path):
    """Обычные файлы (без ссылок) — поведение прежнее: проверка проходит."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    manifest, error, _ = ffr._load_manifest(runtime_dir)
    assert error is None
    staging = tmp_path / "staging"
    for rel, content in OLD_FILES.items():
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    inst.validate_staging_paths(staging, manifest)
    inst.verify_kit(staging, manifest)


def test_34_lock_and_temp_file_conflicts(tmp_path, monkeypatch):
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg",
                            manifest_files=NEW_FILES, bin_files=OLD_FILES)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path, NEW_FILES)
    set_archive_sha(runtime_dir, archive)
    parent = runtime_dir.parent
    lock_path = parent / inst.LOCK_NAME

    # Блокировка живым процессом — отказ.
    lock_path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    with pytest.raises(inst.InstallerBusy):
        inst.install(runtime_dir, archive=archive)
    assert (runtime_dir / "bin" / "ffmpeg.exe").read_bytes() == OLD_FILES["bin/ffmpeg.exe"]

    # Устаревшая блокировка мёртвого процесса — крадём и устанавливаем.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock_path.write_text(json.dumps({"pid": dead.pid}), encoding="utf-8")
    # Остаточный .tmp чужого процесса не мешает.
    stray = parent / f"{inst.JOURNAL_NAME}.999999999.tmp"
    stray.write_text("{garbage", encoding="utf-8")
    inst.install(runtime_dir, archive=archive)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert read_journal(runtime_dir)["status"] == "done"


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 5 — containment самого manifest.json
# ---------------------------------------------------------------------------

def test_install_rejects_manifest_link_escape_before_reading(tmp_path, monkeypatch):
    """manifest.json — junction на каталог ВНЕ runtime: установщик отказывает
    ДО чтения внешнего manifest. Внешний файл намеренно невалиден: если бы
    его прочитали, ошибка была бы manifest_error, а не link_escape."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    external_dir = tmp_path / "outside-manifest"
    external_dir.mkdir()
    (external_dir / "manifest.json").write_text("{garbage", encoding="utf-8")
    (runtime_dir / "manifest.json").unlink()
    _make_junction(runtime_dir / "manifest.json", external_dir)
    try:
        monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
        archive = make_archive(tmp_path)
        with pytest.raises(inst.InstallerError) as exc_info:
            inst.install(runtime_dir, archive=archive)
        message = str(exc_info.value)
        assert ffr.STATE_LINK_ESCAPE in message, message
        assert ffr.STATE_MANIFEST_ERROR not in message, message
        # Отказ до staging и до записи журнала planned.
        assert stagings(runtime_dir.parent) == []
        assert olds(runtime_dir.parent) == []
        assert read_journal(runtime_dir) is None
    finally:
        _remove_junction(runtime_dir / "manifest.json")


def test_install_normal_manifest_unchanged(tmp_path, monkeypatch):
    """Обычный manifest внутри runtime — установщик работает как прежде."""
    runtime_dir = write_kit(tmp_path / "runtime" / "ffmpeg")
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    archive = make_archive(tmp_path)
    set_archive_sha(runtime_dir, archive)
    inst.install(runtime_dir, archive=archive)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK