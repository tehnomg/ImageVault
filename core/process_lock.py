from __future__ import annotations

import os
import threading
from pathlib import Path

_LOCAL_GUARD = threading.Lock()
_LOCAL_OWNERS: set[str] = set()


class DatabaseInUseError(RuntimeError):
    """Raised when another ImageVault process owns the same database."""


def lock_owner_pid(lock_path: Path) -> int | None:
    """Best-effort read of the owner pid stored by DatabaseProcessLock.

    The lock file starts with a locked zero byte followed by a ``pid=N``
    line written by the owner. The owner may be gone (stale lock file),
    so the result is advisory only.

    The read starts at offset 1: on Windows the owner's byte-range lock
    covers byte 0, and reading a locked region through another handle
    fails with a permission error. The marker is searched for anywhere
    in case the leading NUL byte is glued to the first line.
    """
    try:
        with Path(lock_path).open("rb") as handle:
            handle.seek(1)
            raw = handle.read(128)
    except OSError:
        return None
    text = raw.decode("ascii", errors="ignore")
    # The leading NUL byte stays glued to the first line; search for the
    # marker anywhere instead of assuming it starts a line.
    for line in text.splitlines():
        marker = line.find("pid=")
        if marker < 0:
            continue
        try:
            return int(line[marker + 4:].strip())
        except ValueError:
            return None
    return None


class DatabaseProcessLock:
    """Exclusive, crash-released lock scoped to one SQLite database path."""

    def __init__(self, database_path: Path):
        database_path = Path(database_path).expanduser().resolve()
        self.path = database_path.with_name(database_path.name + ".lock")
        self._key = os.path.normcase(str(database_path))
        self._file = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCAL_GUARD:
            if self._key in _LOCAL_OWNERS:
                raise DatabaseInUseError(
                    f"ImageVault is already using database '{self.path.with_suffix('')}'. "
                    "Use a different database for another instance."
                )
            _LOCAL_OWNERS.add(self._key)

        handle = None
        try:
            handle = self.path.open("a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    owner = lock_owner_pid(self.path)
                    owner_info = f", owner pid: {owner}" if owner is not None else ""
                    raise DatabaseInUseError(
                        f"Another ImageVault instance already owns this database "
                        f"(lock: {self.path}{owner_info}). Choose a different data "
                        "directory or stop the other instance first."
                    ) from exc
            else:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    owner = lock_owner_pid(self.path)
                    owner_info = f", owner pid: {owner}" if owner is not None else ""
                    raise DatabaseInUseError(
                        f"Another ImageVault instance already owns this database "
                        f"(lock: {self.path}{owner_info}). Choose a different data "
                        "directory or stop the other instance first."
                    ) from exc

            # Keep byte zero intact on Windows: it is the byte-range lock.
            handle.seek(1)
            handle.truncate()
            handle.write(f"pid={os.getpid()}\n".encode("ascii"))
            handle.flush()
            self._file = handle
        except Exception:
            if handle is not None:
                handle.close()
            with _LOCAL_GUARD:
                _LOCAL_OWNERS.discard(self._key)
            raise

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            with _LOCAL_GUARD:
                _LOCAL_OWNERS.discard(self._key)
