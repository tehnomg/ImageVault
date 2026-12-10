import subprocess
import sys

import pytest

from core.process_lock import DatabaseInUseError, DatabaseProcessLock


def test_lock_rejects_second_owner_in_same_process(tmp_path):
    database = tmp_path / "imagevault.db"
    first = DatabaseProcessLock(database)
    second = DatabaseProcessLock(database)
    first.acquire()
    try:
        with pytest.raises(DatabaseInUseError, match="already using database"):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


def test_lock_is_exclusive_across_processes_and_released_on_exit(tmp_path):
    database = tmp_path / "imagevault.db"
    code = (
        "import sys; from pathlib import Path; "
        "from core.process_lock import DatabaseProcessLock; "
        "lock=DatabaseProcessLock(Path(sys.argv[1])); lock.acquire(); "
        "print('ready', flush=True); sys.stdin.readline()"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(database)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(DatabaseInUseError, match="Another ImageVault instance"):
            DatabaseProcessLock(database).acquire()
    finally:
        child.terminate()
        child.wait(timeout=10)

    # The OS releases the lock even after an abrupt process termination.
    lock = DatabaseProcessLock(database)
    lock.acquire()
    lock.release()


def test_different_databases_can_be_locked_simultaneously(tmp_path):
    first = DatabaseProcessLock(tmp_path / "one" / "imagevault.db")
    second = DatabaseProcessLock(tmp_path / "two" / "imagevault.db")
    first.acquire()
    second.acquire()
    second.release()
    first.release()


def test_app_blocks_second_instance_for_same_database_and_releases_lock(tmp_path):
    from fastapi.testclient import TestClient
    from app import create_app
    from config import Config

    cfg = Config(data_dir=tmp_path / "shared")
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    first = create_app(cfg)
    second = create_app(cfg)
    with TestClient(first):
        with pytest.raises(Exception, match="already using database"):
            with TestClient(second):
                pass

    # Once the first app shuts down cleanly, the second may own the DB.
    with TestClient(second):
        assert second.state.db.conn().execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_apps_with_separate_databases_can_run_together(tmp_path):
    from fastapi.testclient import TestClient
    from app import create_app
    from config import Config

    first_cfg = Config(data_dir=tmp_path / "catalog-one")
    second_cfg = Config(data_dir=tmp_path / "catalog-two")
    first_cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    second_cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    first = create_app(first_cfg)
    second = create_app(second_cfg)
    with TestClient(first):
        with TestClient(second):
            assert first.state.db.path != second.state.db.path
