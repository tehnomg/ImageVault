from __future__ import annotations

import os
import threading
from pathlib import Path

_LOCAL_GUARD = threading.Lock()
_LOCAL_OWNERS: set[str] = set()


class DatabaseInUseError(RuntimeError):
    """Raised when another ImageVault process owns the same database."""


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
                    raise DatabaseInUseError(
                        f"Another ImageVault instance already owns this database "
                        f"(lock: {self.path}). Choose a different data directory."
                    ) from exc
            else:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise DatabaseInUseError(
                        f"Another ImageVault instance already owns this database "
                        f"(lock: {self.path}). Choose a different data directory."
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
