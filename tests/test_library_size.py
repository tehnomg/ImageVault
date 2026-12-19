"""PR A (size metrics stage 1): the library DB size metric.

Plan v3.2.1 (owner, 19.12.2026): synchronous stat of the three SQLite
files with exact-name matching, per-library request generations, memory-
only snapshots, stale-preserving failure semantics and the unified size
contract. Background tasks, the thumbnails walk and the UI arrive later;
the tests below pin the agreed contract so later stages cannot drift.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import launcher.sizes as sizes_module
from launcher.manager import WorkerManager, _ManagerHandler
from launcher.registry import LibraryRegistry
from launcher.sizes import LibrarySizeService, SizeLockedError

METRICS = ("db", "thumbnails", "full")


# ----------------------------------------------------------------- fixtures


def _make_registry(tmp_path: Path) -> LibraryRegistry:
    return LibraryRegistry(tmp_path / "registry")


def _register_library(registry: LibraryRegistry, tmp_path: Path, name: str,
                      db_size: int = 1000) -> tuple[dict, Path]:
    data_dir = tmp_path / name
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "imagevault.db").write_bytes(b"\0" * db_size)
    item = registry.register(name, data_dir)
    return item, data_dir


def _start_manager_server(manager: WorkerManager):
    handler = type("SizeHandler", (_ManagerHandler,), {"manager": manager})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


def _http(base: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


# ------------------------------------------------------- DB stat contract


def test_db_stat_exact_sum_of_three_files(tmp_path):
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 100)
    (data_dir / "imagevault.db-wal").write_bytes(b"\0" * 10)
    (data_dir / "imagevault.db-shm").write_bytes(b"\0" * 5)
    # Exact-name matching: a lookalike file is NOT a database file.
    (data_dir / "imagevault.db.backup").write_bytes(b"\0" * 777)

    block = service.measure_db("lib1", data_dir)

    assert block["state"] == "ok"
    cached = block["cached"]
    assert cached["status"] == "complete"
    assert cached["metric"] == "db"
    assert cached["bytes_total"] == 115  # 100 + 10 + 5, backup excluded
    assert cached["files"] == {
        "imagevault.db": 100,
        "imagevault.db-wal": 10,
        "imagevault.db-shm": 5,
    }
    assert cached["files_count"] == 3
    assert cached["components"] is None  # filled by the full walk in PR B
    assert cached["computed_at"]  # time of the successful measurement
    assert block["last_attempt"]["status"] == "complete"


def test_missing_sidecars_are_zero_not_error(tmp_path):
    """Absent -wal/-shm is the normal "SQLite did not create them" case."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 42)

    block = service.measure_db("lib1", data_dir)

    assert block["state"] == "ok"
    assert block["cached"]["bytes_total"] == 42
    assert block["cached"]["files"]["imagevault.db-wal"] is None
    assert block["cached"]["files"]["imagevault.db-shm"] is None
    assert block["last_attempt"]["status"] == "complete"


def test_missing_main_db_is_failed_with_clear_diagnostic(tmp_path):
    """A registered library that was never opened: failed + diagnostic,
    worded so it does not read as library corruption."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db-wal").write_bytes(b"\0" * 3)

    block = service.measure_db("lib1", data_dir)

    assert block["state"] == "error"
    assert block["cached"] is None
    attempt = block["last_attempt"]
    assert attempt["status"] == "failed"
    assert "не найдена" in attempt["error"]
    assert "не открывалась" in attempt["error"]
    assert "поврежд" not in attempt["error"]  # no corruption impression


def test_unavailable_directory_is_failed_not_zero(tmp_path):
    service = LibrarySizeService()

    block = service.measure_db("lib1", tmp_path / "nowhere")

    assert block["state"] == "error"
    assert block["cached"] is None
    assert block["last_attempt"]["status"] == "failed"
    assert "недоступен" in block["last_attempt"]["error"]


def test_failed_stat_keeps_previous_cache_and_marks_stale(tmp_path, monkeypatch):
    """A failed attempt never destroys or zeros the previous successful
    result; computed_at stays the time of the last SUCCESSFUL measurement."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 100)

    first = service.measure_db("lib1", data_dir)
    assert first["state"] == "ok"
    computed_before = first["cached"]["computed_at"]

    real_lstat = sizes_module.os.lstat

    def failing_lstat(path, **kwargs):
        if Path(path).name == "imagevault.db":
            raise PermissionError(13, "access denied")
        return real_lstat(path, **kwargs)

    monkeypatch.setattr(sizes_module.os, "lstat", failing_lstat)
    second = service.measure_db("lib1", data_dir)

    assert second["state"] == "stale"
    assert second["cached"]["bytes_total"] == 100  # previous result kept
    assert second["cached"]["stale"] is True
    assert second["cached"]["computed_at"] == computed_before  # unchanged
    assert second["last_attempt"]["status"] == "failed"
    assert "ошибка доступа" in second["last_attempt"]["error"]


# ----------------------------------------------------- unified API shape


def test_snapshot_is_memory_only_and_unified(tmp_path, monkeypatch):
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 7)
    service.measure_db("lib1", data_dir)

    def explode(*args, **kwargs):
        raise AssertionError("filesystem touched during snapshot")

    monkeypatch.setattr(sizes_module.os, "stat", explode)
    monkeypatch.setattr(sizes_module.os, "scandir", explode)

    snapshot = service.snapshot("lib1")
    assert set(snapshot) == set(METRICS)
    db_block = snapshot["db"]
    assert db_block["state"] == "ok"
    for metric in ("thumbnails", "full"):
        assert snapshot[metric] == {
            "state": "not_computed",
            "cached": None,
            "running": None,
            "last_attempt": None,
        }
    # An unknown library reports the same unified shape, all empty.
    empty = service.snapshot("lib-unknown")
    assert set(empty) == set(METRICS)
    assert all(block["state"] == "not_computed" for block in empty.values())


# ------------------------------------------------- per-library generation


def test_same_library_stale_request_never_overwrites_newer(tmp_path, monkeypatch):
    """Owner test case 1: two requests of ONE library finish in reverse
    order — the newer request (by start moment) wins; the stale one is
    discarded even though it finishes last."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 100)

    real_stat = sizes_module._stat_db_files
    b_done = threading.Event()
    a_started = threading.Event()
    calls: list[str] = []

    def gated(library_id, dd):
        calls.append(library_id)
        result, attempt = real_stat(library_id, dd)
        result = dict(result)
        result["bytes_total"] = 1 if len(calls) == 1 else 2  # distinguishable
        if len(calls) == 1:
            a_started.set()
            assert b_done.wait(timeout=10)  # let the newer request finish
        else:
            b_done.set()
        return result, attempt

    monkeypatch.setattr(sizes_module, "_stat_db_files", gated)

    results: list[dict] = []
    thread_a = threading.Thread(
        target=lambda: results.append(service.measure_db("lib1", data_dir))
    )
    thread_a.start()
    assert a_started.wait(timeout=10)
    thread_b = threading.Thread(
        target=lambda: results.append(service.measure_db("lib1", data_dir))
    )
    thread_b.start()
    thread_a.join(timeout=15)
    thread_b.join(timeout=15)
    assert not thread_a.is_alive() and not thread_b.is_alive()

    assert calls == ["lib1", "lib1"]  # first request started first
    final = service.snapshot("lib1")["db"]
    assert final["state"] == "ok"
    assert final["cached"]["bytes_total"] == 2  # newer result kept
    assert final["cached"]["stale"] is False


def test_different_libraries_do_not_compete(tmp_path, monkeypatch):
    """Owner test case 2: requests of DIFFERENT libraries finish in
    reverse order — both results survive in their own caches; a library's
    generation never discards another library's result."""
    service = LibrarySizeService()
    lib1_dir = tmp_path / "lib1"
    lib1_dir.mkdir()
    (lib1_dir / "imagevault.db").write_bytes(b"\0" * 111)
    lib2_dir = tmp_path / "lib2"
    lib2_dir.mkdir()
    (lib2_dir / "imagevault.db").write_bytes(b"\0" * 222)

    real_stat = sizes_module._stat_db_files
    lib2_done = threading.Event()
    lib1_started = threading.Event()

    def gated(library_id, dd):
        result, attempt = real_stat(library_id, dd)
        if library_id == "lib1":
            lib1_started.set()
            assert lib2_done.wait(timeout=10)  # lib2 finishes and writes first
        else:
            lib2_done.set()
        return result, attempt

    monkeypatch.setattr(sizes_module, "_stat_db_files", gated)

    thread1 = threading.Thread(target=lambda: service.measure_db("lib1", lib1_dir))
    thread1.start()
    assert lib1_started.wait(timeout=10)
    thread2 = threading.Thread(target=lambda: service.measure_db("lib2", lib2_dir))
    thread2.start()
    thread1.join(timeout=15)
    thread2.join(timeout=15)
    assert not thread1.is_alive() and not thread2.is_alive()

    snap1 = service.snapshot("lib1")["db"]
    snap2 = service.snapshot("lib2")["db"]
    assert snap1["state"] == "ok" and snap1["cached"]["bytes_total"] == 111
    assert snap2["state"] == "ok" and snap2["cached"]["bytes_total"] == 222


def test_stale_request_writes_nothing_while_newer_in_flight(tmp_path, monkeypatch):
    """Owner procedure (review of 4f7fbf4): A starts; B starts after A;
    B is blocked until the measurement completes; A completes — and must
    have written NEITHER the cache NOR the last_attempt (a newer request
    is already registered, even though B has not finished yet); then B
    completes and writes its result."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 100)

    real_stat = sizes_module._stat_db_files
    a_in_stat = threading.Event()
    b_in_stat = threading.Event()
    a_returned = threading.Event()
    calls: list[str] = []

    def gated(library_id, dd):
        calls.append(library_id)
        if len(calls) == 1:
            # A: signal that it is inside the measurement (its generation
            # is already registered), then wait for B to register a newer
            # one before finishing.
            a_in_stat.set()
            assert b_in_stat.wait(timeout=10)
            result, attempt = real_stat(library_id, dd)
            result = dict(result)
            result["bytes_total"] = 111  # A's marker
            return result, attempt
        # B: newer generation registered; enter the measurement and wait
        # for A's measure_db to return completely before finishing.
        b_in_stat.set()
        assert a_returned.wait(timeout=10)
        result, attempt = real_stat(library_id, dd)
        result = dict(result)
        result["bytes_total"] = 222  # B's marker
        return result, attempt

    monkeypatch.setattr(sizes_module, "_stat_db_files", gated)

    outcome: dict = {}

    def run_a():
        outcome["a"] = service.measure_db("lib1", data_dir)
        # Capture the state right when A's measure_db returns: A must
        # have written neither the cache nor the last_attempt.
        outcome["snapshot_after_a"] = service.snapshot("lib1")["db"]
        a_returned.set()

    def run_b():
        outcome["b"] = service.measure_db("lib1", data_dir)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    assert a_in_stat.wait(timeout=10)  # A registered seq=1
    thread_b = threading.Thread(target=run_b)
    thread_b.start()  # B registers seq=2 AFTER A
    thread_a.join(timeout=15)
    thread_b.join(timeout=15)
    assert not thread_a.is_alive() and not thread_b.is_alive()

    # Step 5: A wrote nothing — the metric was still untouched when A
    # returned (the old seq < last_written guard would have written here).
    assert outcome["snapshot_after_a"] == {
        "state": "not_computed",
        "cached": None,
        "running": None,
        "last_attempt": None,
    }
    # Step 6: B completed and wrote its result.
    final = service.snapshot("lib1")["db"]
    assert final["state"] == "ok"
    assert final["cached"]["bytes_total"] == 222  # B's marker, not A's 111
    assert final["last_attempt"]["status"] == "complete"
    assert calls == ["lib1", "lib1"]


# ------------------------------------------------------- library lock (PR A)


def test_locked_library_refuses_measurement_but_snapshot_works(tmp_path):
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 7)

    service.lock("lib1")
    assert service.is_locked("lib1")
    with pytest.raises(SizeLockedError):
        service.measure_db("lib1", data_dir)
    # Reads stay available while the library is locked.
    assert service.snapshot("lib1")["db"]["state"] == "not_computed"

    service.unlock("lib1")
    assert not service.is_locked("lib1")
    assert service.measure_db("lib1", data_dir)["state"] == "ok"


# ------------------------------------------- lock/measure race (review fix)


def test_measurement_cannot_register_after_lock(tmp_path):
    """Deterministic proof that a measurement never registers for a library
    locked before its critical section: the lock check and the generation
    assignment share one critical section under the service lock, the same
    lock ``lock()``/``unlock()`` use."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 5)

    outcome: dict = {}

    def run():
        try:
            outcome["block"] = service.measure_db("lib1", data_dir)
        except SizeLockedError:
            outcome["locked"] = True

    # Park the measurement at its first critical section, lock the library
    # underneath it (white-box: exactly what lock() does under the same
    # lock), then let the measurement through.
    service._lock.acquire()
    thread = threading.Thread(target=run)
    thread.start()
    service._locked.add("lib1")
    service._lock.release()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert outcome.get("locked") is True
    assert service._db_seq.get("lib1", 0) == 0  # nothing registered


def test_two_step_lock_check_would_lose_the_race(tmp_path, monkeypatch):
    """Regression guard for the fixed race: if an implementation ever
    splits the lock check from the generation assignment again, parking a
    measurement in the gap and locking underneath it must still reject the
    measurement (no generation registered)."""
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 5)

    gate_checked = threading.Event()
    gate_release = threading.Event()
    real_is_locked = service.is_locked

    def gated_is_locked(library_id):
        result = real_is_locked(library_id)
        gate_checked.set()
        gate_release.wait(timeout=10)
        return result

    monkeypatch.setattr(service, "is_locked", gated_is_locked)

    outcome: dict = {}

    def run():
        try:
            outcome["block"] = service.measure_db("lib1", data_dir)
        except SizeLockedError:
            outcome["locked"] = True

    thread = threading.Thread(target=run)
    thread.start()
    if gate_checked.wait(timeout=5):
        # The two-step gap exists: lock the library underneath it.
        service.lock("lib1")
        gate_release.set()
        thread.join(timeout=10)
        assert outcome.get("locked") is True
        assert service._db_seq.get("lib1", 0) == 0
    else:
        # Merged critical section: is_locked is not a separate step, the
        # measurement completed normally (library was not locked yet).
        gate_release.set()
        thread.join(timeout=10)
        assert "block" in outcome
        assert service._db_seq.get("lib1", 0) == 1


# ------------------------------------- symlinks/reparse points (review fix)


def _can_create_symlink(tmp_path: Path) -> bool:
    target = tmp_path / "_symlink_probe_target"
    target.write_bytes(b"\0")
    link = tmp_path / "_symlink_probe_link"
    try:
        os.symlink(str(target), str(link))
        return True
    except OSError:
        return False


def test_symlink_sidecar_outside_data_dir_not_followed(tmp_path):
    service = LibrarySizeService()
    if not _can_create_symlink(tmp_path):
        pytest.skip("symlink creation unavailable on this system")
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 100)
    external = tmp_path / "external_wal"
    external.write_bytes(b"\0" * 500)
    os.symlink(str(external), str(data_dir / "imagevault.db-wal"))

    block = service.measure_db("lib1", data_dir)

    assert block["state"] == "ok"
    assert block["cached"]["bytes_total"] == 100  # external 500 not counted
    assert block["cached"]["files"]["imagevault.db-wal"] is None


def test_symlink_main_db_outside_data_dir_not_followed(tmp_path):
    service = LibrarySizeService()
    if not _can_create_symlink(tmp_path):
        pytest.skip("symlink creation unavailable on this system")
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    external = tmp_path / "external_db"
    external.write_bytes(b"\0" * 900)
    os.symlink(str(external), str(data_dir / "imagevault.db"))

    block = service.measure_db("lib1", data_dir)

    # The main database is effectively absent: a failed diagnostic, and
    # the external file's size never enters the metric.
    assert block["state"] == "error"
    assert block["cached"] is None
    assert "не найдена" in block["last_attempt"]["error"]


def test_directory_named_like_db_files_not_counted(tmp_path):
    service = LibrarySizeService()
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").mkdir()               # directory, not a file
    (data_dir / "imagevault.db-shm").mkdir()           # directory sidecar
    (data_dir / "imagevault.db-wal").write_bytes(b"\0" * 7)  # real sidecar

    block = service.measure_db("lib1", data_dir)

    # The main entry is a directory -> not a db file -> missing-db diagnostic.
    assert block["state"] == "error"
    assert block["cached"] is None
    assert "не найдена" in block["last_attempt"]["error"]

    # With a regular main db and a directory sidecar: sidecar excluded,
    # no error, only the real files counted (42 main + 7 wal).
    (data_dir / "imagevault.db").rmdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 42)
    block2 = service.measure_db("lib1", data_dir)
    assert block2["state"] == "ok"
    assert block2["cached"]["bytes_total"] == 49
    assert block2["cached"]["files"]["imagevault.db-shm"] is None


def test_junction_named_like_db_file_not_followed(tmp_path):
    if sys.platform != "win32":
        pytest.skip("junctions are Windows-only")
    data_dir = tmp_path / "lib"
    data_dir.mkdir()
    (data_dir / "imagevault.db").write_bytes(b"\0" * 60)
    external_dir = tmp_path / "external_dir"
    external_dir.mkdir()
    (external_dir / "payload").write_bytes(b"\0" * 300)
    junction = data_dir / "imagevault.db-wal"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(external_dir)],
        capture_output=True, timeout=30,
    )
    if result.returncode != 0:
        pytest.skip(f"mklink /J failed: {result.stderr!r}")

    service = LibrarySizeService()
    block = service.measure_db("lib1", data_dir)

    assert block["state"] == "ok"
    assert block["cached"]["bytes_total"] == 60  # junction payload excluded
    assert block["cached"]["files"]["imagevault.db-wal"] is None


def test_symlink_data_dir_root_refused_without_descending(tmp_path):
    """The library root itself may be a symlink: Path.is_dir() would
    follow it and count files outside the library. The root is checked
    with lstat + reparse check BEFORE descending, and the measurement is
    refused."""
    service = LibrarySizeService()
    if not _can_create_symlink(tmp_path):
        pytest.skip("symlink creation unavailable on this system")
    real = tmp_path / "real_lib"
    real.mkdir()
    (real / "imagevault.db").write_bytes(b"\0" * 123)
    link = tmp_path / "lib_link"
    os.symlink(str(real), str(link), target_is_directory=True)

    block = service.measure_db("lib1", link)

    assert block["state"] == "error"
    assert block["cached"] is None
    attempt = block["last_attempt"]
    assert attempt["status"] == "failed"
    assert "ссылкой" in attempt["error"]
    assert "обход не выполняется" in attempt["error"]
    # The external database's size never entered the metric: no cached
    # result exists at all (asserted above).


def test_junction_data_dir_root_refused_without_descending(tmp_path):
    if sys.platform != "win32":
        pytest.skip("junctions are Windows-only")
    real = tmp_path / "real_lib"
    real.mkdir()
    (real / "imagevault.db").write_bytes(b"\0" * 77)
    link = tmp_path / "lib_junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(real)],
        capture_output=True, timeout=30,
    )
    if result.returncode != 0:
        pytest.skip(f"mklink /J failed: {result.stderr!r}")

    service = LibrarySizeService()
    block = service.measure_db("lib1", link)

    assert block["state"] == "error"
    assert block["cached"] is None
    attempt = block["last_attempt"]
    assert attempt["status"] == "failed"
    assert "reparse point" in attempt["error"]
    assert "обход не выполняется" in attempt["error"]


# ------------------------------------------------------------- HTTP layer


def test_http_size_endpoints_contract(tmp_path):
    registry = _make_registry(tmp_path)
    item, data_dir = _register_library(registry, tmp_path, "Archiv", db_size=1000)
    manager = WorkerManager(registry)
    server, thread, base = _start_manager_server(manager)
    try:
        # GET before any measurement: unified shape, everything not_computed.
        status, payload = _http(base, f"/libraries/size?library_id={item['id']}")
        assert status == 200
        assert set(payload) == set(METRICS)
        assert payload["db"] == {
            "state": "not_computed", "cached": None,
            "running": None, "last_attempt": None,
        }
        assert payload["thumbnails"]["state"] == "not_computed"
        assert payload["full"]["state"] == "not_computed"

        # POST db: synchronous measurement, exact size, unified block.
        status, payload = _http(base, "/libraries/size/db", {"library_id": item["id"]})
        assert status == 200
        assert payload["db"]["state"] == "ok"
        assert payload["db"]["cached"]["bytes_total"] == 1000

        # GET now serves the cached result from memory.
        status, payload = _http(base, f"/libraries/size?library_id={item['id']}")
        assert status == 200
        assert payload["db"]["state"] == "ok"
        assert payload["db"]["cached"]["bytes_total"] == 1000

        # Unknown library → 409 on both endpoints.
        status, payload = _http(base, "/libraries/size?library_id=nope")
        assert status == 409
        status, payload = _http(base, "/libraries/size/db", {"library_id": "nope"})
        assert status == 409

        # Missing library_id → 409.
        status, payload = _http(base, "/libraries/size")
        assert status == 409
        status, payload = _http(base, "/libraries/size/db", {})
        assert status == 409

        # Locked library → 409 size_locked on measurement; snapshot stays 200.
        manager.size_service.lock(item["id"])
        status, payload = _http(base, "/libraries/size/db", {"library_id": item["id"]})
        assert status == 409
        assert payload["kind"] == "size_locked"
        status, payload = _http(base, f"/libraries/size?library_id={item['id']}")
        assert status == 200
        manager.size_service.unlock(item["id"])

        # After unlock the measurement works again.
        status, payload = _http(base, "/libraries/size/db", {"library_id": item["id"]})
        assert status == 200 and payload["db"]["state"] == "ok"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()