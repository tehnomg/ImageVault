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


# ---------------------------------------------------------------- fail-closed helpers (PR #60 review A)
#
# lock_owner_pid() and pid_alive() are advisory: both collapse "unknown"
# into a negative answer. The reveal/delete flow needs the opposite
# bias — an undecidable state must refuse, never assume the owner is
# gone. These helpers are additive; existing call sites are unchanged.


def classify_lock_owner(lock_path: Path) -> tuple[str, int | None]:
    """Classify a database lock file for fail-closed checks.

    Returns ``(state, pid)`` where state is one of:
      ``missing``    — the lock file does not exist (nobody held the lock);
      ``unreadable`` — it exists but cannot be opened or read (OSError);
      ``empty``      — readable but carries no ``pid=`` marker (the owner
                       may be mid-acquire: byte lock taken, pid not written);
      ``invalid``    — a ``pid=`` marker exists but its value is not an int;
      ``owner``      — a pid was read; ``pid`` is that value.

    Only ``missing`` and ``owner``-with-a-dead-pid justify proceeding.
    """
    try:
        with Path(lock_path).open("rb") as handle:
            handle.seek(1)
            raw = handle.read(128)
    except FileNotFoundError:
        return ("missing", None)
    except OSError:
        return ("unreadable", None)
    text = raw.decode("ascii", errors="ignore")
    for line in text.splitlines():
        marker = line.find("pid=")
        if marker < 0:
            continue
        try:
            return ("owner", int(line[marker + 4:].strip()))
        except ValueError:
            return ("invalid", None)
    return ("empty", None)


def windows_open_error_is_alive(error: int) -> bool | None:
    """Map an OpenProcess failure code to a liveness verdict.

    ``True``  — the process exists (ERROR_ACCESS_DENIED: it is there, we
                simply may not query it);
    ``False`` — there is no such process (ERROR_INVALID_PARAMETER);
    ``None``  — inconclusive; the caller must fail closed.
    """
    if error == 5:    # ERROR_ACCESS_DENIED
        return True
    if error == 87:   # ERROR_INVALID_PARAMETER
        return False
    return None


def _windows_liveness(pid: int) -> str:
    """Windows liveness via kernel32 (PR #60 final review, point 1).

    Returns ``"alive"``, ``"dead"`` or ``"unknown"``. The process handle
    is pointer-sized (``wintypes.HANDLE``) and every kernel32 entry point
    gets explicit argtypes/restype declarations instead of relying on the
    ctypes default ``c_int`` truncation. A failed ``GetExitCodeProcess``
    query yields ``"unknown"`` — an error while asking is not proof that
    the process is gone — and the handle is always closed.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(0x0400, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        verdict = windows_open_error_is_alive(kernel32.GetLastError())
        if verdict is True:
            return "alive"
        if verdict is False:
            return "dead"
        return "unknown"
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            # The query itself failed: the process may well be alive.
            return "unknown"
        return "alive" if exit_code.value == 259 else "dead"
    finally:
        kernel32.CloseHandle(handle)


def pid_alive_fail_closed(pid: int) -> str:
    """Liveness verdict: ``"alive"``, ``"dead"`` or ``"unknown"``.

    Unlike :func:`pid_alive`, errors that do not prove the process is
    gone never yield ``False``: POSIX ``EPERM`` (process owned by another
    user) is ``"alive"``, Windows ``ERROR_ACCESS_DENIED`` is ``"alive"``,
    a failed Windows ``GetExitCodeProcess`` query is ``"unknown"``, and
    any other inconclusive error is ``"unknown"``.
    """
    if not pid or pid <= 0:
        return "dead"
    if os.name == "nt":
        return _windows_liveness(pid)
    try:
        os.kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        # EPERM: the process exists, owned by another user — not a proof
        # of death (PR #60 review A, point 3).
        return "alive"
    except OSError:
        return "unknown"
