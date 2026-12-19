"""PR #60: guarded physical deletion of library directories.

Pure server-side safety logic used by ``WorkerManager.delete()``: the
client supplies only a library id; the deletion path comes exclusively
from the trusted registry record, is canonicalised, and is checked
component by component (without following links) before anything is
removed. The traversal never follows symlinks/junctions, so a deletion
cannot escape the real directory tree rooted at the library's
``data_dir``.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from launcher.home import default_library_home

_REPARSE_ATTRIBUTE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT


def _is_reparse(st: os.stat_result) -> bool:
    reparse = getattr(st, "st_reparse_point", None)
    if reparse is not None:
        return bool(reparse)
    return bool((getattr(st, "st_file_attributes", 0) or 0) & _REPARSE_ATTRIBUTE)


def is_reparse_point(path: Path) -> bool:
    """True for symlinks, Windows junctions and any reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        return _is_reparse(st)
    return False


def _lexical(path: Path) -> Path:
    """Normalise without following links (unlike Path.resolve())."""
    return Path(os.path.abspath(os.fspath(path)))


def ancestry_refusal(path: Path) -> str | None:
    """Refuse link/junction/reparse components and forbidden targets.

    Checks the final path and every ancestor component with lstat (no
    link following). Refused targets: a drive root, the user home
    directory and the ``ImageVault.lib`` home container itself. A single
    ``Path.resolve()`` is deliberately NOT the guard here: it follows
    links and hides exactly what must be detected.
    """
    candidate = _lexical(path)
    home = _lexical(Path.home())
    container = _lexical(default_library_home())
    if len(candidate.parts) == 1 and candidate.anchor:
        # A single-component absolute path is a root: "/" or "C:\".
        return f"нельзя удалить корень диска: {candidate}"
    if candidate == home:
        return f"нельзя удалить домашний каталог пользователя: {candidate}"
    if candidate == container:
        return f"нельзя удалить контейнер библиотек ImageVault.lib: {candidate}"
    # Walk from the root down to the candidate; refuse link components.
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        current = current / part
        try:
            exists = os.lstat(current)
        except OSError:
            continue  # a missing component cannot be a link
        if stat.S_ISLNK(exists.st_mode):
            return f"компонент пути — символическая ссылка: {current}"
        if os.name == "nt" and _is_reparse(exists):
            return f"компонент пути — junction/reparse point: {current}"
    return None


def ancestor_of_registered_refusal(path: Path, other_data_dirs: list[Path]) -> str | None:
    """Refuse deleting a directory that contains other registered libraries.

    Any parent directory of a registered library's ``data_dir`` is a
    deletion hazard: removing it would wipe libraries it never declared.
    """
    candidate = os.path.normcase(str(_lexical(path)))
    for other in other_data_dirs:
        other_canonical = os.path.normcase(str(_lexical(Path(other))))
        if other_canonical != candidate and other_canonical.startswith(candidate + os.sep):
            return (
                f"каталог содержит другие зарегистрированные библиотеки "
                f"(например: {other}) — уберите или перенесите их перед удалением"
            )
    return None


def eligibility_refusal(path: Path) -> str | None:
    """A deletable library directory: contains imagevault.db, or is empty.

    A non-empty directory without a database is not a library and is
    refused; a missing directory is refused too (the stale registry
    entry is cleaned via unregister, not by a pretend deletion).
    """
    if not path.exists():
        return f"каталог библиотеки не существует: {path}"
    if not path.is_dir():
        return f"путь библиотеки не является каталогом: {path}"
    if (path / "imagevault.db").exists():
        return None
    try:
        with os.scandir(path) as iterator:
            if next(iterator, None) is not None:
                return f"каталог не пуст и не содержит imagevault.db: {path}"
    except OSError:
        return f"каталог недоступен: {path}"
    return None


def delete_refusal(data_dir: Path, other_data_dirs: list[Path]) -> str | None:
    """Full server-side validation; returns the refusal reason or None.

    Order: link/reparse ancestry and forbidden targets first (the path
    itself must be trustworthy), then the registered-ancestor hazard,
    then library eligibility.
    """
    return (
        ancestry_refusal(data_dir)
        or ancestor_of_registered_refusal(data_dir, other_data_dirs)
        or eligibility_refusal(data_dir)
    )


def _remove_link(path: Path) -> None:
    """Remove a link/junction leaf: unlink, falling back to rmdir for
    Windows junctions (os.unlink rejects some reparse directories)."""
    try:
        path.unlink()
    except OSError:
        path.rmdir()


def safe_rmtree(root: Path) -> None:
    """Delete a directory tree without ever following links.

    Symlinks, junctions and other reparse points inside the tree are
    removed as leaves (never traversed), so the deletion cannot escape
    the real directory tree rooted at ``root``. Files are removed
    eagerly; a directory is revisited and removed only once its
    entries are gone. Raises OSError on failure; the caller keeps the
    registry entry in that case.
    """
    stack: list[Path] = [Path(root)]
    while stack:
        current = stack.pop()
        with os.scandir(current) as iterator:
            entries = list(iterator)
        if not entries:
            os.rmdir(current)
            continue
        # Revisit this directory AFTER its entries are removed (LIFO:
        # everything pushed below is processed before the revisit).
        stack.append(current)
        for entry in entries:
            entry_path = Path(entry.path)
            try:
                st = os.lstat(entry_path)
            except OSError:
                continue  # vanished concurrently: nothing left to remove
            if stat.S_ISLNK(st.st_mode) or (os.name == "nt" and _is_reparse(st)):
                _remove_link(entry_path)
            elif stat.S_ISDIR(st.st_mode):
                stack.append(entry_path)
            else:
                os.unlink(entry_path)