from __future__ import annotations

import os
from pathlib import Path

# Test/portable override: absolute path of the library home container.
# Without it the platform default is used (see default_library_home).
HOME_ENV_VAR = "IMAGEVAULT_LIBRARY_HOME"


def default_library_home() -> Path:
    """Standard home container for libraries.

    Windows: ``%USERPROFILE%\\ImageVault.lib``. POSIX (CI): ``~/.imagevault-lib``.
    The container holds zero or more libraries as its IMMEDIATE children;
    it is never a library itself and existing registrations outside it
    stay valid. ``IMAGEVAULT_LIBRARY_HOME`` overrides the location.
    """
    override = os.environ.get(HOME_ENV_VAR)
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{HOME_ENV_VAR} must be an absolute path: {override!r}")
        return path
    return platform_default_library_home(os.name == "nt")


def platform_default_library_home(is_windows: bool, home_lookup=None) -> Path:
    """Pure platform choice without os.name side effects — testable on CI.

    ``home_lookup`` replaces ``Path.home()`` in tests (a callable returning
    the home directory). On Windows ``USERPROFILE`` wins when set.
    """
    home = Path.home() if home_lookup is None else Path(home_lookup())
    if is_windows:
        profile = os.environ.get("USERPROFILE")
        return Path(profile) / "ImageVault.lib" if profile else home / "ImageVault.lib"
    return home / ".imagevault-lib"


def ensure_home(home: Path | None = None) -> Path:
    """Create the home container when missing; idempotent, never destructive."""
    path = Path(home) if home is not None else default_library_home()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except FileExistsError as exc:
        raise RuntimeError(f"library home exists but is not a directory: {path}") from exc
    if not path.is_dir():
        raise RuntimeError(f"library home exists but is not a directory: {path}")
    return path


def validate_library_location(path: Path, home: Path) -> Path:
    """Reject locations that would confuse the home container with a library.

    Rules (owner decision, 19.12.2026):
    - the container itself (``ImageVault.lib``) is not a library;
    - inside the container a library must be an IMMEDIATE child (one level
      of nesting, no deeper);
    - any location outside the container is allowed (the home directory is
      a default suggestion, not a mandatory place).

    Returns the resolved path with the ORIGINAL case preserved (the
    normcase'd strings are used for comparisons only). Raises ValueError
    with a Russian message suitable for the manager's 409 responses.
    """
    resolved_home = Path(home).expanduser().resolve()
    resolved_path = Path(path).expanduser().resolve()
    canonical_home = os.path.normcase(str(resolved_home))
    canonical_path = os.path.normcase(str(resolved_path))
    home_pure = Path(canonical_home)
    path_pure = Path(canonical_path)
    if canonical_path == canonical_home:
        raise ValueError(
            "каталог ImageVault.lib — это контейнер библиотек, а не библиотека; "
            "создайте каталог непосредственно внутри него или укажите другое место"
        )
    if path_pure.is_relative_to(home_pure) and path_pure.parent != home_pure:
        raise ValueError(
            "библиотека внутри ImageVault.lib должна лежать непосредственно в нём "
            "(ровно один уровень вложенности)"
        )
    return resolved_path