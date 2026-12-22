"""Тесты этапа C: core/ffmpeg_runtime.py (матрица C1 §9, строки 1–12, 16–18,
23–25, 27, 31).

Реальные медиа и системный FFmpeg не требуются: комплекты строятся в
``tmp_path``, subprocess эмулируется monkeypatch (паттерн tests/test_ocr.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import core.ffmpeg_runtime as ffr

REPO_ROOT = Path(__file__).resolve().parents[1]

FFMPEG_BYTES = b"MZ-fake-ffmpeg" + bytes(range(100))
FFPROBE_BYTES = b"MZ-fake-ffprobe" + bytes(range(200))
FFPLAY_BYTES = b"MZ-fake-ffplay" + bytes(range(150))
DLL_BYTES = b"fake-dll-avcodec-61" + bytes(range(50))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def default_files(*, ffplay: bool = True, dll: bool = True) -> dict:
    files = {
        "bin/ffmpeg.exe": FFMPEG_BYTES,
        "bin/ffprobe.exe": FFPROBE_BYTES,
    }
    if ffplay:
        files["bin/ffplay.exe"] = FFPLAY_BYTES
    if dll:
        files["bin/avcodec-61.dll"] = DLL_BYTES
    return files


def write_kit(runtime_dir: Path, *, version: str = "8.1",
              ffplay: bool = True, dll: bool = True,
              manifest_files: dict | None = None,
              bin_files: dict | None = None,
              include_bin: bool = True) -> Path:
    """Создаёт комплект runtime-каталога: manifest + (опционально) bin.

    ``manifest_files`` описывает целевой архив, ``bin_files`` — что лежит на
    диске (в сценариях установки они могут различаться).
    """
    manifest_files = (default_files() if manifest_files is None
                      else manifest_files)
    bin_files = manifest_files if bin_files is None else bin_files
    runtime_dir = Path(runtime_dir)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    if include_bin:
        for rel, content in bin_files.items():
            target = runtime_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    manifest = {
        "manifest_version": 1,
        "product": "ffmpeg",
        "version": version,
        "build": {
            "provider": "test",
            "release_tag": "test-tag",
            "build_id": "test-build",
            "build_date": "2026-12-22",
            "toolchain": "test",
        },
        "source": {
            "url": "https://example.invalid/ffmpeg-test.zip",
            "archive": "ffmpeg-test.zip",
            "archive_sha256": sha256_bytes(b"archive"),
        },
        "license": {
            "family": "LGPL-2.1-or-later",
            "gpl": False,
            "nonfree": False,
            "notices_file": "NOTICE.txt",
        },
        "platform": {"os": "windows", "arch": "x64"},
        "prepared_at": "2026-12-22",
        "files": [
            {"path": rel, "sha256": sha256_bytes(content),
             "size": len(content), "required": True}
            for rel, content in sorted(manifest_files.items())
        ],
    }
    (runtime_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return runtime_dir


def make_kit(root, **kwargs) -> Path:
    return write_kit(Path(root) / "runtime" / "ffmpeg", **kwargs)


def fake_run_tool(ffmpeg_version: str = "8.1", ffprobe_version: str | None = None,
                  fail_tools=()):
    """Подменяемый run_tool: фейковый вывод -version. Возвращает (fn, calls)."""
    calls: list = []

    def _run(exe, args, *, timeout: float = 30.0):
        name = Path(str(exe)).name.lower()
        calls.append(name)
        if name in fail_tools:
            return subprocess.CompletedProcess([], 1, stdout="", stderr="boom")
        tool = "ffprobe" if "ffprobe" in name else "ffmpeg"
        version = ffprobe_version if tool == "ffprobe" else ffmpeg_version
        if version is None:
            version = ffmpeg_version
        # C2c.1: парсер возвращает полный токен версии, поэтому фейковый
        # вывод содержит токен без дополнительных суффиксов (manifest
        # в write_kit использует то же значение).
        out = (f"{tool} version {version} "
               f"Copyright (c) 2000-2026 the FFmpeg developers\n")
        return subprocess.CompletedProcess([], 0, stdout=out, stderr="")

    return _run, calls


@pytest.fixture(autouse=True)
def _clean_cache():
    ffr.clear_cache()
    yield
    ffr.clear_cache()


# ---------------------------------------------------------------------------
# Блок 1 — состояния и проверки (строки 1–12)
# ---------------------------------------------------------------------------

def test_01_runtime_absent(tmp_path):
    runtime_dir = tmp_path / "runtime" / "ffmpeg"
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_ABSENT
    assert result.check_level == ffr.CHECK_LIGHT
    with pytest.raises(ffr.RuntimeAbsentError):
        ffr.require_ok(runtime_dir=runtime_dir)


def test_02_empty_directory(tmp_path):
    runtime_dir = tmp_path / "runtime" / "ffmpeg"
    runtime_dir.mkdir(parents=True)
    assert ffr.status(runtime_dir=runtime_dir).state == ffr.STATE_ABSENT


def test_03_missing_binary(tmp_path):
    runtime_dir = make_kit(tmp_path)
    (runtime_dir / "bin" / "ffplay.exe").unlink()
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_INCOMPLETE
    assert any("ffplay.exe" in detail for detail in result.details)
    with pytest.raises(ffr.IncompleteKitError):
        ffr.require_ok(runtime_dir=runtime_dir)


def test_04_missing_dll(tmp_path):
    runtime_dir = make_kit(tmp_path, dll=True)
    (runtime_dir / "bin" / "avcodec-61.dll").unlink()
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_INCOMPLETE
    assert any("avcodec-61.dll" in detail for detail in result.details)


def test_05_hash_mismatch(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    target = runtime_dir / "bin" / "ffmpeg.exe"
    target.write_bytes(b"DANIEL" + target.read_bytes()[6:])
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_HASH_MISMATCH
    assert any("ffmpeg.exe" in detail for detail in result.details)
    with pytest.raises(ffr.HashMismatchError):
        ffr.require_ok(runtime_dir=runtime_dir)


def test_06_broken_manifest(tmp_path):
    runtime_dir = make_kit(tmp_path)
    (runtime_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    assert ffr.status(runtime_dir=runtime_dir).state == ffr.STATE_MANIFEST_ERROR

    other = make_kit(tmp_path / "b")
    data = json.loads((other / "manifest.json").read_text(encoding="utf-8"))
    data["manifest_version"] = 999
    (other / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    assert ffr.status(runtime_dir=other).state == ffr.STATE_MANIFEST_ERROR


def test_07_launch_error(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool(fail_tools=("ffmpeg.exe",))
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_LAUNCH_FAILED
    assert result.details


def test_08_timeout(tmp_path, monkeypatch):
    """Таймаут subprocess.run преобразуется run_tool в LaunchError (C1 §3.4)."""
    runtime_dir = make_kit(tmp_path)

    def exploding_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=30)

    monkeypatch.setattr(ffr.subprocess, "run", exploding_run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_LAUNCH_FAILED
    assert any("таймаут" in detail for detail in result.details)


def test_09_version_mismatch(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool(ffmpeg_version="8.1", ffprobe_version="8.0")
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_VERSION_MISMATCH
    assert result.ffmpeg_version == "8.1"
    assert result.ffprobe_version == "8.0"


def test_10_success(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_OK
    assert result.ffmpeg_version == "8.1"
    assert result.ffprobe_version == "8.1"
    assert result.check_level == ffr.CHECK_FULL
    assert sorted(calls) == ["ffmpeg.exe", "ffprobe.exe"]


def test_11_path_not_used(tmp_path, monkeypatch):
    """FFmpeg никогда не ищется через PATH (решение C1-2)."""
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    which_calls: list = []
    import shutil as shutil_module
    monkeypatch.setattr(shutil_module, "which",
                        lambda name: which_calls.append(name))
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_OK
    assert which_calls == []


def test_12_cache_invalidation(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert len(calls) == 2
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert len(calls) == 2  # кэш: повторного запуска нет
    target = runtime_dir / "bin" / "ffplay.exe"
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns + 5_000_000_000,
                         stat.st_mtime_ns + 5_000_000_000))
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert len(calls) == 4  # ключ эвристики изменился — перепроверка


# ---------------------------------------------------------------------------
# Строки 17–18 — границы доверия кэшу (C1 §3.5.1)
# ---------------------------------------------------------------------------

def test_17_same_size_content_swap(tmp_path, monkeypatch):
    """Подмена при том же size+mtime: лёгкая проверка проходит, полная — нет."""
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    target = runtime_dir / "bin" / "ffmpeg.exe"
    original = target.read_bytes()
    stat = target.stat()
    target.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    light = ffr.status(full=False, runtime_dir=runtime_dir)
    assert light.state == ffr.STATE_OK
    assert light.check_level == ffr.CHECK_LIGHT
    full = ffr.status(full=True, runtime_dir=runtime_dir)
    assert full.state == ffr.STATE_HASH_MISMATCH
    with pytest.raises(ffr.HashMismatchError):
        ffr.require_ok(runtime_dir=runtime_dir)


def test_18_new_process_without_cache(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    ffr.clear_cache()  # «новый процесс»
    light = ffr.status(full=False, runtime_dir=runtime_dir)
    assert light.state == ffr.STATE_OK
    assert light.check_level == ffr.CHECK_LIGHT
    paths = ffr.require_ok(runtime_dir=runtime_dir)  # навязывает полную проверку
    assert len(calls) == 4
    assert paths.ffmpeg.name == "ffmpeg.exe"
    assert paths.ffprobe.name == "ffprobe.exe"
    assert paths.ffplay.name == "ffplay.exe"


# ---------------------------------------------------------------------------
# Блок 2 — DLL (строки 23–24)
# ---------------------------------------------------------------------------

def test_23_all_dlls_hashed(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path, dll=True)
    run, _ = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    hashed: list = []
    original_sha = ffr._sha256

    def counting_sha(path):
        hashed.append(Path(path).name)
        return original_sha(path)

    monkeypatch.setattr(ffr, "_sha256", counting_sha)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_OK
    assert "avcodec-61.dll" in hashed


def test_24_dll_only_in_system(tmp_path):
    """Checker не смотрит в системные каталоги: DLL нет в bin — incomplete."""
    runtime_dir = make_kit(tmp_path, dll=True)
    (runtime_dir / "bin" / "avcodec-61.dll").unlink()
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_INCOMPLETE
    assert any("avcodec-61.dll" in detail for detail in result.details)


# ---------------------------------------------------------------------------
# ffprobe_json — контракт этапа D (C1 §3.3)
# ---------------------------------------------------------------------------

def test_ffprobe_json_contract(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)

    def fake(exe, args, *, timeout: float = 30.0):
        name = Path(str(exe)).name.lower()
        if "ffprobe" in name and args and args[0] == "-v":
            return subprocess.CompletedProcess(
                [], 0, stdout='{"format": {"format_name": "mov,mp4"}}', stderr="")
        tool = "ffprobe" if "ffprobe" in name else "ffmpeg"
        return subprocess.CompletedProcess([], 0,
                                           stdout=f"{tool} version 8.1\n",
                                           stderr="")

    monkeypatch.setattr(ffr, "run_tool", fake)
    data = ffr.ffprobe_json(tmp_path / "x.mp4", runtime_dir=runtime_dir)
    assert data["format"]["format_name"] == "mov,mp4"

    def failing(exe, args, *, timeout: float = 30.0):
        name = Path(str(exe)).name.lower()
        if "ffprobe" in name and args and args[0] == "-v":
            return subprocess.CompletedProcess([], 1, stdout="", stderr="no such file")
        tool = "ffprobe" if "ffprobe" in name else "ffmpeg"
        return subprocess.CompletedProcess([], 0,
                                           stdout=f"{tool} version 8.1\n",
                                           stderr="")

    monkeypatch.setattr(ffr, "run_tool", failing)
    with pytest.raises(ffr.LaunchError):
        ffr.ffprobe_json(tmp_path / "x.mp4", runtime_dir=runtime_dir)


# ---------------------------------------------------------------------------
# Блок 4 — API и приложение (строки 16, 25, 27, 31)
# ---------------------------------------------------------------------------

def _make_client(monkeypatch, tmp_path, runtime_dir, auth_token=None):
    from app import create_app
    from config import Config
    cfg = Config(data_dir=tmp_path / "data")
    for path in (cfg.data_dir, cfg.thumbs_dir, cfg.logs_dir, cfg.backups_dir):
        path.mkdir(parents=True, exist_ok=True)
    if auth_token is not None:
        cfg.auth_token = auth_token
    monkeypatch.setattr(ffr, "RUNTIME_DIR", runtime_dir)
    return TestClient(create_app(cfg))


def test_16_check_env_states(tmp_path, monkeypatch, capsys):
    """check_env печатает состояние по каждой ветке; WARN не меняет exit-код."""
    tools_dir = REPO_ROOT / "tools"
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import check_env

    fragments = {
        ffr.STATE_ABSENT: "не установлен",
        ffr.STATE_INCOMPLETE: "неполный комплект",
        ffr.STATE_HASH_MISMATCH: "хеш не совпал",
        ffr.STATE_MANIFEST_ERROR: "manifest не читается",
        ffr.STATE_LAUNCH_FAILED: "бинарник не запускается",
        ffr.STATE_VERSION_MISMATCH: "версии не совпадают",
        ffr.STATE_OK: "8.1",
    }
    for state, fragment in fragments.items():
        def fake_status(*, full=False, runtime_dir=None, _state=state):
            version = "8.1" if _state == ffr.STATE_OK else None
            return ffr.FFmpegStatus(_state, None, None, version, version,
                                    ["detail"], None, ffr.CHECK_FULL)

        monkeypatch.setattr(ffr, "status", fake_status)
        code = check_env.main([])
        output = capsys.readouterr().out
        assert code == 0, output
        assert "[FAIL] ffmpeg runtime" not in output
        assert fragment in output, (state, output)


def test_16_check_env_real_absent(tmp_path, monkeypatch, capsys):
    """Реальный check_env при отсутствии runtime: WARN, exit-код 0."""
    tools_dir = REPO_ROOT / "tools"
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import check_env
    monkeypatch.setattr(ffr, "RUNTIME_DIR", tmp_path / "runtime" / "ffmpeg")
    code = check_env.main([])
    output = capsys.readouterr().out
    assert code == 0
    assert "не установлен" in output


def test_25_no_silent_download(tmp_path, monkeypatch):
    """Старт приложения при absent runtime: ничего не скачивается молча."""
    import urllib.request
    absent = tmp_path / "runtime" / "ffmpeg"
    client = _make_client(monkeypatch, tmp_path, absent)
    urlopen_calls: list = []
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *args, **kwargs: urlopen_calls.append(args))
    with client:
        response = client.get("/api/system/ffmpeg-status")
        assert response.status_code == 200
        body = response.json()
        assert body["state"] == ffr.STATE_ABSENT
        assert body["runtime_dir"] is None
        assert client.get("/api/system/manager-status").status_code == 200
    assert urlopen_calls == []


def test_27_api_boundaries(tmp_path, monkeypatch):
    """По умолчанию лёгкий статус; полная проверка только при ?full=1."""
    runtime_dir = make_kit(tmp_path)
    monkeypatch.setattr(ffr, "run_tool", fake_run_tool()[0])
    recorded: list = []
    real_status = ffr.status

    def recording_status(*, full=False, runtime_dir=None):
        recorded.append(full)
        return real_status(full=full, runtime_dir=runtime_dir)

    monkeypatch.setattr(ffr, "status", recording_status)
    client = _make_client(monkeypatch, tmp_path, runtime_dir)
    with client:
        response = client.get("/api/system/ffmpeg-status")
        assert response.status_code == 200
        assert response.json()["check_level"] == ffr.CHECK_LIGHT
        response = client.get("/api/system/ffmpeg-status?full=1")
        assert response.status_code == 200
        assert response.json()["check_level"] == ffr.CHECK_FULL
    assert recorded == [False, True]


def test_27_api_requires_auth(tmp_path, monkeypatch):
    runtime_dir = make_kit(tmp_path)
    client = _make_client(monkeypatch, tmp_path, runtime_dir, auth_token="secret")
    with client:
        assert client.get("/api/system/ffmpeg-status").status_code == 401


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 2, пункт 4 — строгая валидация путей manifest
# ---------------------------------------------------------------------------

def _rewrite_manifest(runtime_dir: Path, mutate) -> None:
    path = runtime_dir / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize("bad_path", [
    "bin/../../evil.exe",            # traversal за пределы runtime-каталога
    "../outside/ffmpeg.exe",
    r"C:\Windows\ffmpeg.exe",        # абсолютный путь с диском
    "/etc/ffmpeg.exe",               # ведущий слэш
    r"\\server\share\ffmpeg.exe",    # UNC
])
def test_manifest_rejects_bad_paths(tmp_path, bad_path):
    runtime_dir = make_kit(tmp_path)
    _rewrite_manifest(runtime_dir, lambda data: data["files"].append(
        {"path": bad_path, "sha256": "a" * 64, "required": True}))
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("абсолютный" in detail or "пустой" in detail
               for detail in result.details), result.details


def test_manifest_rejects_duplicates(tmp_path):
    """Дубли после нормализации разделителей и регистра — ошибка."""
    runtime_dir = make_kit(tmp_path)
    _rewrite_manifest(runtime_dir, lambda data: data["files"].append(
        {"path": "BIN/FFMPEG.EXE", "sha256": "b" * 64, "required": True}))
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("дублирующийся" in detail for detail in result.details)


@pytest.mark.parametrize("bad_sha", [
    "", "a" * 63, "a" * 65, "z" * 64, "A" * 64,
])
def test_manifest_rejects_bad_sha256(tmp_path, bad_sha):
    runtime_dir = make_kit(tmp_path)
    _rewrite_manifest(runtime_dir, lambda data: data["files"][0].update(
        {"sha256": bad_sha}))
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("sha256" in detail for detail in result.details)


def test_manifest_requires_both_exes(tmp_path):
    """Без обязательного bin/ffmpeg.exe manifest невалиден."""
    runtime_dir = make_kit(tmp_path)
    _rewrite_manifest(runtime_dir, lambda data: data["files"].remove(
        next(entry for entry in data["files"]
             if entry["path"] == "bin/ffmpeg.exe")))
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("bin/ffmpeg.exe" in detail for detail in result.details)


def test_manifest_exe_must_be_directly_in_bin(tmp_path):
    """ffmpeg.exe/ffprobe.exe вне bin/ — нарушение структуры путей."""
    runtime_dir = make_kit(tmp_path)

    def move_ffprobe(data):
        for entry in data["files"]:
            if entry["path"] == "bin/ffprobe.exe":
                entry["path"] = "tools/ffprobe.exe"

    _rewrite_manifest(runtime_dir, move_ffprobe)
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("структура" in detail or "bin/ffprobe.exe" in detail
               for detail in result.details)


def test_manifest_backslash_paths_normalized(tmp_path, monkeypatch):
    """Пути с ``\\`` нормализуются и валидируются как ``/``."""
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    _rewrite_manifest(runtime_dir, lambda data: [
        entry.update({"path": entry["path"].replace("/", "\\")})
        for entry in data["files"]])
    # Валидный манифест с обратными слэшами — не ошибка.
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    # А абсолютный путь с диском отклоняется.
    _rewrite_manifest(runtime_dir, lambda data: data["files"].append(
        {"path": r"D:\ffmpeg\bin\ffmpeg.exe", "sha256": "d" * 64}))
    assert ffr.status(runtime_dir=runtime_dir).state == ffr.STATE_MANIFEST_ERROR


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 3, пункт 1 — обязательность bin/ffplay.exe
# ---------------------------------------------------------------------------

def test_ffplay_entry_must_exist(tmp_path):
    """Запись ffplay полностью удалена из manifest — manifest_error."""
    runtime_dir = make_kit(tmp_path)
    _rewrite_manifest(runtime_dir, lambda data: data["files"].remove(
        next(entry for entry in data["files"]
             if entry["path"] == "bin/ffplay.exe")))
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("bin/ffplay.exe" in detail for detail in result.details)


def test_ffplay_must_be_required_true(tmp_path):
    """Запись ffplay присутствует, но required=false — manifest_error."""
    runtime_dir = make_kit(tmp_path)

    def demote(data):
        for entry in data["files"]:
            if entry["path"] == "bin/ffplay.exe":
                entry["required"] = False

    _rewrite_manifest(runtime_dir, demote)
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR
    assert any("required=false" in detail for detail in result.details)


def test_ffplay_wrong_structure_rejected(tmp_path):
    """ffplay вне bin/ — manifest_error."""
    runtime_dir = make_kit(tmp_path)

    def move(data):
        for entry in data["files"]:
            if entry["path"] == "bin/ffplay.exe":
                entry["path"] = "lib/ffplay.exe"

    _rewrite_manifest(runtime_dir, move)
    result = ffr.status(runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_MANIFEST_ERROR


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 3, пункт 2 — symlink/junction escape
# ---------------------------------------------------------------------------

def _make_junction(link: Path, target: Path) -> None:
    """Каталоговая ссылка: junction на Windows (не требует прав),
    symlink на POSIX."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, check=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_junction(link: Path) -> None:
    try:
        os.rmdir(link)
    except OSError:
        pass


def test_link_escape_junction_bin_rejected(tmp_path, monkeypatch):
    """Junction bin/ -> каталог ВНЕ runtime: отказ до чтения и хеширования,
    даже когда содержимое файла совпадает с manifest."""
    runtime_dir = make_kit(tmp_path)
    external = tmp_path / "external-bin"
    shutil.move(str(runtime_dir / "bin"), str(external))
    _make_junction(runtime_dir / "bin", external)
    try:
        run, calls = fake_run_tool()
        monkeypatch.setattr(ffr, "run_tool", run)
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_LINK_ESCAPE
        # Отказ по первому же required-файлу вне runtime (порядок manifest).
        assert any("вне" in detail and "bin/" in detail
                   for detail in result.details), result.details
        assert calls == []  # ничего не запускалось
        light = ffr.status(full=False, runtime_dir=runtime_dir)
        assert light.state == ffr.STATE_LINK_ESCAPE
        with pytest.raises(ffr.LinkEscapeError):
            ffr.require_ok(runtime_dir=runtime_dir)
    finally:
        _remove_junction(runtime_dir / "bin")


def test_link_escape_file_symlink_rejected(tmp_path, monkeypatch):
    """Symlink внутри runtime на файл ВНЕ runtime (POSIX или Windows
    с правами); на Windows без прав тест пропускается — junction-случай
    покрыт отдельно."""
    runtime_dir = make_kit(tmp_path)
    external = tmp_path / "outside"
    external.mkdir()
    external_target = external / "ffmpeg.exe"
    external_target.write_bytes(FFMPEG_BYTES)
    link = runtime_dir / "bin" / "ffmpeg.exe"
    link.unlink()
    try:
        link.symlink_to(external_target)
    except OSError:
        pytest.skip("файловые symlink недоступны без прав; "
                    "junction-случай покрыт отдельно")
    try:
        run, calls = fake_run_tool()
        monkeypatch.setattr(ffr, "run_tool", run)
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_LINK_ESCAPE
        assert calls == []
    finally:
        link.unlink(missing_ok=True)


def test_link_inside_runtime_allowed(tmp_path, monkeypatch):
    """Junction на каталог ВНУТРИ runtime — не escape; обычные файлы
    и вложенные каталоги работают как прежде."""
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    inner = runtime_dir / "payload"
    shutil.move(str(runtime_dir / "bin"), str(inner))
    _make_junction(runtime_dir / "bin", inner)
    try:
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_OK
        assert len(calls) == 2
    finally:
        _remove_junction(runtime_dir / "bin")


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 4 — кэш не обходит проверку ссылок; разрешённые пути
# ---------------------------------------------------------------------------

def test_cache_does_not_bypass_link_check(tmp_path, monkeypatch):
    """Регрессия (раунд 4, A): кэш не должен обходить containment.

    Полный комплект -> успешная полная проверка (кэш заполнен) -> подмена
    bin на junction ЗА пределы runtime (размеры и mtime внешних файлов
    сохранены — shutil.move их не меняет) -> повторная проверка обязана
    дать LINK_ESCAPE, а не кэшированный OK.
    """
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert len(calls) == 2

    external = tmp_path / "external-bin"
    before = {name: (runtime_dir / "bin" / name).stat()
              for name in os.listdir(runtime_dir / "bin")}
    shutil.move(str(runtime_dir / "bin"), str(external))
    _make_junction(runtime_dir / "bin", external)
    try:
        # Размер и mtime внешних файлов не изменились (move их сохраняет).
        for name, stat in before.items():
            after = (external / name).stat()
            assert after.st_size == stat.st_size
            assert after.st_mtime_ns == stat.st_mtime_ns
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_LINK_ESCAPE  # не кэшированный OK
        light = ffr.status(full=False, runtime_dir=runtime_dir)
        assert light.state == ffr.STATE_LINK_ESCAPE
        with pytest.raises(ffr.LinkEscapeError):
            ffr.require_ok(runtime_dir=runtime_dir)
    finally:
        _remove_junction(runtime_dir / "bin")


def test_run_tool_receives_resolved_path(tmp_path, monkeypatch):
    """Раунд 4, B: в run_tool передаётся разрешённый путь, а не путь
    с компонентом junction."""
    runtime_dir = make_kit(tmp_path)
    run, _ = fake_run_tool()
    executed: list = []

    def recording_run(exe, args, *, timeout: float = 30.0):
        executed.append(Path(str(exe)))
        return run(exe, args, timeout=timeout)

    monkeypatch.setattr(ffr, "run_tool", recording_run)
    inner = runtime_dir / "payload"
    shutil.move(str(runtime_dir / "bin"), str(inner))
    _make_junction(runtime_dir / "bin", inner)
    try:
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_OK
        assert len(executed) == 2
        for exe in executed:
            # Разрешённый путь содержит целевой каталог, а не junction-имя.
            assert "payload" in exe.parts
            assert "bin" not in exe.parts
        # require_ok возвращает разрешённые пути.
        paths = ffr.require_ok(runtime_dir=runtime_dir)
        for tool in (paths.ffmpeg, paths.ffprobe, paths.ffplay):
            assert "payload" in tool.parts
            assert "bin" not in tool.parts
    finally:
        _remove_junction(runtime_dir / "bin")


def test_junction_swap_invalidates_cache(tmp_path, monkeypatch):
    """Подмена junction на другой ВНУТРИ-runtime каталог с теми же размерами
    и mtime_ns инвалидирует кэш (перепроверка, состояние остаётся OK)."""
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    first = runtime_dir / "payload-1"
    shutil.move(str(runtime_dir / "bin"), str(first))
    _make_junction(runtime_dir / "bin", first)
    try:
        assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
        assert len(calls) == 2
        assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
        assert len(calls) == 2  # кэш сработал
        second = runtime_dir / "payload-2"  # внутри runtime — не escape
        shutil.copytree(first, second)  # copystat: размер и mtime сохранены
        os.rmdir(runtime_dir / "bin")
        _make_junction(runtime_dir / "bin", second)
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_OK  # внутри runtime — по-прежнему ok
        assert len(calls) == 4  # кэш инвалидирован identity resolved-путём
    finally:
        _remove_junction(runtime_dir / "bin")


# ---------------------------------------------------------------------------
# Ревью C2a, раунд 5 — containment самого manifest.json
# ---------------------------------------------------------------------------

def test_manifest_normal_inside_runtime_accepted(tmp_path, monkeypatch):
    """Обычный manifest внутри runtime — поведение прежнее: проверка проходит."""
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_OK
    assert len(calls) == 2


def test_manifest_file_symlink_to_outside_rejected(tmp_path, monkeypatch):
    """manifest.json — symlink на файл ВНЕ runtime: отказ ДО чтения.

    Внешний файл — валидный manifest: если бы его прочитали, проверка бы
    прошла, поэтому LINK_ESCAPE доказывает отказ до чтения.
    """
    runtime_dir = make_kit(tmp_path)
    manifest_text = (runtime_dir / "manifest.json").read_text(encoding="utf-8")
    external_dir = tmp_path / "outside"
    external_dir.mkdir()
    external_manifest = external_dir / "manifest.json"
    external_manifest.write_text(manifest_text, encoding="utf-8")
    link = runtime_dir / "manifest.json"
    link.unlink()
    try:
        link.symlink_to(external_manifest)
    except OSError:
        pytest.skip("файловые symlink недоступны без прав; "
                    "junction-случай покрыт отдельно")
    try:
        run, calls = fake_run_tool()
        monkeypatch.setattr(ffr, "run_tool", run)
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_LINK_ESCAPE
        assert any("manifest.json" in detail for detail in result.details), \
            result.details
        assert calls == []  # ничего не запускалось
        light = ffr.status(full=False, runtime_dir=runtime_dir)
        assert light.state == ffr.STATE_LINK_ESCAPE
        with pytest.raises(ffr.LinkEscapeError):
            ffr.require_ok(runtime_dir=runtime_dir)
    finally:
        link.unlink(missing_ok=True)


def test_manifest_junction_to_external_dir_rejected(tmp_path, monkeypatch):
    """manifest.json — junction на каталог ВНЕ runtime: отказ до чтения
    (fail-closed resolve_within); status/require_ok — LINK_ESCAPE."""
    runtime_dir = make_kit(tmp_path)
    manifest_text = (runtime_dir / "manifest.json").read_text(encoding="utf-8")
    external_dir = tmp_path / "outside-manifest"
    external_dir.mkdir()
    (external_dir / "manifest.json").write_text(manifest_text, encoding="utf-8")
    (runtime_dir / "manifest.json").unlink()
    _make_junction(runtime_dir / "manifest.json", external_dir)
    try:
        run, calls = fake_run_tool()
        monkeypatch.setattr(ffr, "run_tool", run)
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_LINK_ESCAPE
        assert any("manifest.json" in detail for detail in result.details), \
            result.details
        assert calls == []
        light = ffr.status(full=False, runtime_dir=runtime_dir)
        assert light.state == ffr.STATE_LINK_ESCAPE
        with pytest.raises(ffr.LinkEscapeError):
            ffr.require_ok(runtime_dir=runtime_dir)
    finally:
        _remove_junction(runtime_dir / "manifest.json")


def test_cache_does_not_bypass_manifest_link_check(tmp_path, monkeypatch):
    """Регрессия (раунд 5): ранее успешный кэш не позволяет обойти проверку
    после подмены manifest.json на junction ЗА пределы runtime. Внешний
    manifest валиден — чтение прошло бы, но отказ происходит до кэша."""
    runtime_dir = make_kit(tmp_path)
    run, calls = fake_run_tool()
    monkeypatch.setattr(ffr, "run_tool", run)
    assert ffr.status(full=True, runtime_dir=runtime_dir).state == ffr.STATE_OK
    assert len(calls) == 2  # кэш заполнен полной проверкой

    manifest_text = (runtime_dir / "manifest.json").read_text(encoding="utf-8")
    external_dir = tmp_path / "outside-manifest"
    external_dir.mkdir()
    (external_dir / "manifest.json").write_text(manifest_text, encoding="utf-8")
    (runtime_dir / "manifest.json").unlink()
    _make_junction(runtime_dir / "manifest.json", external_dir)
    try:
        result = ffr.status(full=True, runtime_dir=runtime_dir)
        assert result.state == ffr.STATE_LINK_ESCAPE  # не кэшированный OK
        light = ffr.status(full=False, runtime_dir=runtime_dir)
        assert light.state == ffr.STATE_LINK_ESCAPE
        with pytest.raises(ffr.LinkEscapeError):
            ffr.require_ok(runtime_dir=runtime_dir)
        assert len(calls) == 2  # бинарники не перезапускались
    finally:
        _remove_junction(runtime_dir / "manifest.json")


def test_31_serialization(tmp_path, monkeypatch):
    """runtime_dir сериализуется в строку или null; ответ всегда JSON-safe."""
    runtime_dir = make_kit(tmp_path)
    client = _make_client(monkeypatch, tmp_path, runtime_dir)
    with client:
        body = client.get("/api/system/ffmpeg-status").json()
        assert isinstance(body["runtime_dir"], str)
        assert body["runtime_dir"] == str(runtime_dir)
        json.dumps(body)  # валидный JSON без special-типов

    absent = tmp_path / "nowhere"
    other_client = _make_client(monkeypatch, tmp_path / "d2", absent)
    with other_client:
        body = other_client.get("/api/system/ffmpeg-status").json()
        assert body["runtime_dir"] is None
        json.dumps(body)


# ---------------------------------------------------------------------------
# C2c.1 — парсер токена версии сборок BtbN (n9.1-55-g7b14643730-20261222)
# ---------------------------------------------------------------------------

BTBN_VERSION = "n9.1-55-g7b14643730-20261222"


def test_32_parse_btbn_token():
    """Фактическая версия BtbN распознаётся полным токеном во всех трёх инструментах."""
    for tool in ("ffmpeg", "ffprobe", "ffplay"):
        stdout = (f"{tool} version {BTBN_VERSION} "
                  f"Copyright (c) 2000-2026 the FFmpeg developers\n")
        assert ffr._parse_version(stdout) == BTBN_VERSION


def test_33_parse_legacy_formats():
    """Ранее поддерживаемые форматы не сломаны; суффиксы сборки сохраняются."""
    assert ffr._parse_version(
        "ffmpeg version 8.1 Copyright (c) 2000-2026\n") == "8.1"
    assert ffr._parse_version(
        "ffprobe version 7.1.1 Copyright\n") == "7.1.1"
    assert ffr._parse_version(
        "ffmpeg version 9.1.100-abc123 Copyright\n") == "9.1.100-abc123"
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651 Copyright\n"
    ) == "N-130566-g43ba638651"
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651-20261222 Copyright\n"
    ) == "N-130566-g43ba638651-20261222"


def test_34_parse_rejects_invalid():
    """Парсер не permissive: строки без корректного токена версии дают None."""
    assert ffr._parse_version(
        "ffmpeg Copyright 2000-2026 the FFmpeg developers\n") is None
    assert ffr._parse_version("ffmpeg version\n") is None
    assert ffr._parse_version("") is None
    assert ffr._parse_version(None) is None
    assert ffr._parse_version(
        "this is version stuff about nothing\n") is None
    assert ffr._parse_version("ffmpeg version blah\n") is None
    assert ffr._parse_version("ffmpeg version 12abc\n") is None
    assert ffr._parse_version("ffmpeg version 2\n") is None


def test_39_parse_grammar_tightened_examples():
    """C2c.1 раунд 2: грамматика принята ровно под два подтверждённых формата.

    Позитивные: BtbN-формат, обычные цифровые версии, master-формат
    ``N-<число>-g<hash>[-дата]``. Негативные: «похожие», но не являющиеся
    версиями токены, которые допускала прежняя вторая альтернатива.
    """
    # Позитивные примеры.
    assert ffr._parse_version(
        "ffmpeg version n9.1-55-g7b14643730-20261222 Copyright\n"
    ) == "n9.1-55-g7b14643730-20261222"
    assert ffr._parse_version("ffprobe version 8.1 Copyright\n") == "8.1"
    assert ffr._parse_version(
        "ffmpeg version 7.1.1 Copyright\n") == "7.1.1"
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651 Copyright\n"
    ) == "N-130566-g43ba638651"
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651-20261222 Copyright\n"
    ) == "N-130566-g43ba638651-20261222"
    # Негативные примеры: прежняя вторая альтернатива их принимала.
    assert ffr._parse_version("ffmpeg version n9\n") is None
    assert ffr._parse_version("ffmpeg version n9-55\n") is None
    assert ffr._parse_version("ffmpeg version N+130566\n") is None
    assert ffr._parse_version("ffmpeg version N.130566\n") is None


def test_40_parse_master_grammar_exact():
    """C2c.1 раунд 3: master-грамматика точная — hex-hash, дата из 8 цифр,
    без произвольных суффиксов. BtbN-альтернатива не затронута."""
    # Позитивные: два корректных master-формата.
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651 Copyright\n"
    ) == "N-130566-g43ba638651"
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651-20261222 Copyright\n"
    ) == "N-130566-g43ba638651-20261222"
    # Негативные: произвольные суффиксы и неhex-значения hash.
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651-extra\n") is None
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651-20261222-extra\n") is None
    assert ffr._parse_version("ffmpeg version N-130566-gNOTHEX\n") is None
    # Дата должна быть ровно 8 цифр; BtbN-формат по-прежнему принимается.
    assert ffr._parse_version(
        "ffmpeg version N-130566-g43ba638651-2026122\n") is None
    assert ffr._parse_version(
        "ffmpeg version n9.1-55-g7b14643730-20261222 Copyright\n"
    ) == "n9.1-55-g7b14643730-20261222"


def test_35_full_check_btbn_token_match(tmp_path, monkeypatch):
    """manifest.version = полный токен BtbN — полная проверка проходит."""
    runtime_dir = make_kit(tmp_path, version=BTBN_VERSION)
    run, _ = fake_run_tool(ffmpeg_version=BTBN_VERSION)
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_OK
    assert result.ffmpeg_version == BTBN_VERSION
    assert result.ffprobe_version == BTBN_VERSION


def test_36_full_check_build_drift_rejected(tmp_path, monkeypatch):
    """Другая сборка той же ветки не принимается за закреплённую."""
    runtime_dir = make_kit(tmp_path, version=BTBN_VERSION)
    other_build = "n9.1-56-gdeadbeef000-20261222"
    run, _ = fake_run_tool(ffmpeg_version=other_build)
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_VERSION_MISMATCH


def test_37_full_check_manifest_mismatch_rejected(tmp_path, monkeypatch):
    """Несовпадение ожидаемой и фактической версии обнаруживается."""
    runtime_dir = make_kit(tmp_path, version=BTBN_VERSION)
    run, _ = fake_run_tool(ffmpeg_version="8.1")
    monkeypatch.setattr(ffr, "run_tool", run)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_VERSION_MISMATCH


def test_38_full_check_garbage_version_launch_failed(tmp_path, monkeypatch):
    """Непарсящаяся версия не проходит полную проверку после смягчения парсера."""
    runtime_dir = make_kit(tmp_path)

    def garbage(exe, args, *, timeout: float = 30.0):
        name = Path(str(exe)).name.lower()
        tool = "ffprobe" if "ffprobe" in name else "ffmpeg"
        return subprocess.CompletedProcess(
            [], 0, stdout=f"{tool} version not-a-version\n", stderr="")

    monkeypatch.setattr(ffr, "run_tool", garbage)
    result = ffr.status(full=True, runtime_dir=runtime_dir)
    assert result.state == ffr.STATE_LAUNCH_FAILED