from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

REGISTRY_VERSION = 2
_SUPPORTED_VERSIONS = (1, 2)
_VALID_STATES = ("connected", "detached")
_THREAD_LOCK = threading.RLock()
_LOG = logging.getLogger(__name__)


def default_registry_dir() -> Path:
    """Return a per-user configuration directory without creating it."""
    if os.name == "nt":
        root = os.environ.get("APPDATA")
        return Path(root) / "ImageVault" if root else Path.home() / "AppData" / "Roaming" / "ImageVault"
    root = os.environ.get("XDG_CONFIG_HOME")
    return Path(root) / "imagevault" if root else Path.home() / ".config" / "imagevault"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical(path: Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Cross-process exclusive lock; the OS releases it after a crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        handle = path.open("a+b")
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            acquired = True
            yield
        finally:
            try:
                if acquired:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


class LibraryRegistry:
    """Persistent list of library locations; it never opens or creates a database."""

    def __init__(self, directory: Path | None = None):
        self.directory = Path(directory) if directory else default_registry_dir()
        self.path = self.directory / "registry.json"
        self.lock_path = self.directory / "registry.lock"

    def _empty(self) -> dict:
        return {"version": REGISTRY_VERSION, "libraries": [], "last_library_id": None}

    def _read_unlocked(self) -> dict:
        if not self.path.exists():
            return self._empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read ImageVault library registry {self.path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") not in _SUPPORTED_VERSIONS:
            raise RuntimeError(f"unsupported or invalid ImageVault registry: {self.path}")
        libraries = data.get("libraries")
        if not isinstance(libraries, list):
            raise RuntimeError(f"invalid libraries list in ImageVault registry: {self.path}")
        seen_ids, seen_paths = set(), set()
        for item in libraries:
            if not isinstance(item, dict):
                raise RuntimeError(f"invalid library entry in ImageVault registry: {self.path}")
            required = ("id", "name", "data_dir", "created_at")
            if any(not isinstance(item.get(key), str) or not item[key].strip() for key in required):
                raise RuntimeError(f"incomplete library entry in ImageVault registry: {self.path}")
            # v1 entries carry no state and normalize to connected; v2
            # entries must carry a valid state explicitly.
            if "state" not in item:
                if data.get("version") == 2:
                    raise RuntimeError(
                        f"missing library state in ImageVault registry: {self.path}"
                    )
                item["state"] = "connected"
            elif item["state"] not in _VALID_STATES:
                raise RuntimeError(f"invalid library state in ImageVault registry: {self.path}")
            key = _canonical(Path(item["data_dir"]))
            if item["id"] in seen_ids or key in seen_paths:
                raise RuntimeError(f"duplicate library id or data directory in ImageVault registry: {self.path}")
            seen_ids.add(item["id"])
            seen_paths.add(key)
        last_id = data.get("last_library_id")
        if last_id is not None and last_id not in seen_ids:
            raise RuntimeError(f"last_library_id is not registered in ImageVault registry: {self.path}")
        return data

    def _write_unlocked(self, data: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        # Every write produces format v2; v1 entries read from disk were
        # already normalized on read.
        data["version"] = REGISTRY_VERSION
        for item in data.get("libraries", []):
            item.setdefault("state", "connected")
        self._backup_v1_once()
        temporary = self.directory / f".registry-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def _backup_v1_once(self) -> None:
        """Keep the original v1 file for downgrade, one time only.

        The snapshot is copied once into memory, written to a temporary
        file and atomically moved into place, so an interrupted copy can
        never leave a truncated ``registry.v1.bak`` behind: on failure no
        backup file remains, no stray temporary file is left, and a later
        write can still retry while the original v1 file is untouched.
        A failed backup never blocks the migration itself; the atomic
        replace in ``_write_unlocked`` keeps the original intact until the
        new file is fully written.
        """
        backup = self.directory / "registry.v1.bak"
        if not self.path.exists() or backup.exists():
            return
        try:
            previous = self.path.read_bytes()
            parsed = json.loads(previous.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(parsed, dict) or parsed.get("version") != 1:
            return
        temporary = self.directory / f".registry-v1-bak-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        try:
            temporary.write_bytes(previous)
            os.replace(temporary, backup)
        except OSError:
            temporary.unlink(missing_ok=True)
            _LOG.warning("could not create registry v1 backup %s", backup)

    def list_libraries(self) -> list[dict]:
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            return [dict(item) for item in data["libraries"]]

    def get(self, library_id: str) -> dict | None:
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            item = next((item for item in data["libraries"] if item["id"] == library_id), None)
            return dict(item) if item else None

    def register(self, name: str, data_dir: Path) -> dict:
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("library name must not be empty")
        path = Path(data_dir).expanduser()
        if not path.is_absolute():
            raise ValueError("library data directory must be an absolute path")
        canonical = _canonical(path)
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            if any(_canonical(Path(item["data_dir"])) == canonical for item in data["libraries"]):
                raise ValueError("this data directory is already registered")
            if any(item["name"].casefold() == name.casefold() for item in data["libraries"]):
                raise ValueError("a library with this name is already registered")
            item = {
                "id": uuid.uuid4().hex,
                "name": name,
                "data_dir": str(path.resolve()),
                "created_at": _utcnow(),
                "last_used": None,
                "state": "connected",
            }
            data["libraries"].append(item)
            self._write_unlocked(data)
            return dict(item)

    def create(self, name: str, data_dir: Path) -> dict:
        """Atomically register a newly created empty directory."""
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("library name must not be empty")
        path = Path(data_dir).expanduser()
        if not path.is_absolute():
            raise ValueError("library data directory must be an absolute path")
        canonical = _canonical(path)
        created_directory = False
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            if any(_canonical(Path(item["data_dir"])) == canonical for item in data["libraries"]):
                raise ValueError("this data directory is already registered")
            if any(item["name"].casefold() == name.casefold() for item in data["libraries"]):
                raise ValueError("a library with this name is already registered")
            if path.exists() and (not path.is_dir() or any(path.iterdir())):
                raise ValueError("new library directory must be empty")
            try:
                if not path.exists():
                    path.mkdir(parents=True, exist_ok=False)
                    created_directory = True
                item = {
                    "id": uuid.uuid4().hex,
                    "name": name,
                    "data_dir": str(path.resolve()),
                    "created_at": _utcnow(),
                    "last_used": None,
                    "state": "connected",
                }
                data["libraries"].append(item)
                self._write_unlocked(data)
                return dict(item)
            except Exception:
                # Do not leave a newly-created orphan directory if registration fails.
                if created_directory:
                    try:
                        path.rmdir()
                    except OSError:
                        pass
                raise

    def mark_used(self, library_id: str) -> dict:
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            item = next((item for item in data["libraries"] if item["id"] == library_id), None)
            if item is None:
                raise KeyError(library_id)
            item["last_used"] = _utcnow()
            data["last_library_id"] = library_id
            self._write_unlocked(data)
            return dict(item)

    def last_used(self) -> dict | None:
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            library_id = data["last_library_id"]
            item = next((item for item in data["libraries"] if item["id"] == library_id), None)
            return dict(item) if item else None

    def detach(self, library_id: str) -> dict:
        """Mark a library detached; the registry entry stays.

        The data directory, database, thumbnails and logs stay on disk and
        the entry keeps its id, name and path, so the library can be found
        again and reattached. If the detached library was the last-used one,
        the most recently used CONNECTED remaining library becomes last-used
        (or None when nothing remains); detached entries do not compete.
        """
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            item = next((item for item in data["libraries"] if item["id"] == library_id), None)
            if item is None:
                raise KeyError(library_id)
            item["state"] = "detached"
            if data.get("last_library_id") == library_id:
                data["last_library_id"] = self._next_last_used(data)
            self._write_unlocked(data)
            return dict(item)

    def forget(self, library_id: str) -> dict:
        """Remove the registry entry without touching its files.

        Unlike detach(), the entry disappears from the list; the library can
        be found again by a directory search and registered anew.
        """
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            item = next((item for item in data["libraries"] if item["id"] == library_id), None)
            if item is None:
                raise KeyError(library_id)
            data["libraries"] = [x for x in data["libraries"] if x["id"] != library_id]
            if data.get("last_library_id") == library_id:
                data["last_library_id"] = self._next_last_used(data)
            self._write_unlocked(data)
            return dict(item)

    def set_state(self, library_id: str, state: str) -> dict:
        """Set the library state; used to reattach a detached library."""
        if state not in _VALID_STATES:
            raise ValueError(f"unknown library state: {state}")
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            item = next((item for item in data["libraries"] if item["id"] == library_id), None)
            if item is None:
                raise KeyError(library_id)
            item["state"] = state
            self._write_unlocked(data)
            return dict(item)

    def reattach(self, library_id: str) -> dict:
        """Return a library to the connected state (idempotent)."""
        return self.set_state(library_id, "connected")

    def import_library(self, name: str, data_dir: Path) -> dict:
        """Register an existing library directory, or reattach a detached one.

        A detached entry with the same data directory keeps its id and turns
        connected; its name is updated when a different name is supplied
        (case-insensitive collisions with other entries are rejected).
        An already connected entry with the same directory is an error.
        """
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("library name must not be empty")
        path = Path(data_dir).expanduser()
        if not path.is_absolute():
            raise ValueError("library data directory must be an absolute path")
        canonical = _canonical(path)
        with _file_lock(self.lock_path):
            data = self._read_unlocked()
            existing = next(
                (item for item in data["libraries"]
                 if _canonical(Path(item["data_dir"])) == canonical),
                None,
            )
            if existing is not None:
                if existing["state"] == "connected":
                    raise ValueError("this data directory is already registered")
                if any(
                    other["id"] != existing["id"]
                    and other["name"].casefold() == name.casefold()
                    for other in data["libraries"]
                ):
                    raise ValueError("a library with this name is already registered")
                existing["state"] = "connected"
                existing["name"] = name
                self._write_unlocked(data)
                return dict(existing)
            if any(_canonical(Path(item["data_dir"])) == canonical for item in data["libraries"]):
                raise ValueError("this data directory is already registered")
            if any(item["name"].casefold() == name.casefold() for item in data["libraries"]):
                raise ValueError("a library with this name is already registered")
            item = {
                "id": uuid.uuid4().hex,
                "name": name,
                "data_dir": str(path.resolve()),
                "created_at": _utcnow(),
                "last_used": None,
                "state": "connected",
            }
            data["libraries"].append(item)
            self._write_unlocked(data)
            return dict(item)

    @staticmethod
    def _next_last_used(data: dict) -> str | None:
        """Most recently used connected library other than the removed one."""
        remaining = [
            x for x in data["libraries"]
            if x.get("state", "connected") == "connected" and x.get("last_used")
        ]
        if not remaining:
            return None
        return max(remaining, key=lambda x: x["last_used"])["id"]
