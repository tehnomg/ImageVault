"""Regression tests for hidden-directory alias protection (P2-4).

Every test drives the real scan_root() through the project's job/API stack.
"""
import json
import os
import uuid

import pytest

import core.scanner as scanner_mod
from database import repository as repo
from tests.util import register_and_scan, rescan, find_image


def _stats(client, jid):
    return json.loads(client.get(f"/api/jobs/{jid}").json()["result_json"])


def _base(client):
    """Catalog paths are relative to the volume anchor, which differs per platform."""
    rp = find_image(client, "solid.png")["relative_path"]
    return rp.rsplit("/", 1)[0] if "/" in rp else ""


def _rel(client, suffix):
    b = _base(client)
    return f"{b}/{suffix}" if b else suffix


def _old_row(client, vid, suffix):
    """Insert a pre-existing catalog row for a path that may be absent on disk."""
    rel = _rel(client, suffix)
    return repo.insert_image(client.app.state.db.conn(), {
        "id": uuid.uuid4().hex, "volume_id": vid, "relative_path": rel,
        "filename": rel.rsplit("/", 1)[-1],
        "extension": os.path.splitext(rel)[1].lower(),
        "file_size": 1, "mtime_ns": 1, "scan_status": "ok",
    })


def _status(client, iid):
    return client.app.state.db.conn().execute(
        "SELECT scan_status FROM images WHERE id=?", (iid,)).fetchone()["scan_status"]


def _png(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    Image.new("RGB", (8, 8), (10, 20, 30)).save(path)


def _symlink(target, link, is_dir=True):
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privileges on this system")


# 1
def test_real_rename_to_hidden_preserves_rows(client, sample):
    _png(sample / "Photos" / "a.png")
    vid, _ = register_and_scan(client, sample)
    iid = find_image(client, "a.png")["id"]
    (sample / "Photos").rename(sample / ".Photos")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "ok"
    assert st["aliases_created"] >= 1
    assert st["protected_by_alias"] >= 1


# 2
def test_coexisting_visible_dir_not_shielded(client, sample):
    _png(sample / "Photos" / "a.png")
    _png(sample / "Photos" / "b.png")
    _png(sample / ".Photos" / "c.png")
    vid, _ = register_and_scan(client, sample)
    a = find_image(client, "a.png")["id"]
    b = find_image(client, "b.png")["id"]
    (sample / "Photos" / "a.png").unlink()
    st = _stats(client, rescan(client, vid))
    assert _status(client, a) == "missing"
    assert _status(client, b) == "ok"
    assert st["protected_by_alias"] == 0


# 3
def test_excluded_dot_git_creates_no_alias(client, sample):
    _png(sample / ".git" / "x.png")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "git/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "missing"
    assert st["skipped_by_reason"].get("excluded", 0) >= 1
    assert st["protected_by_alias"] == 0


# 4
def test_excluded_dot_cache_creates_no_alias(client, sample):
    client.app.state.cfg.extra_exclude_dirs = [".cache"]
    _png(sample / ".cache" / "x.png")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "cache/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "missing"
    assert st["skipped_by_reason"].get("excluded", 0) >= 1


# 5
def test_hidden_without_counterpart_preserves_rows(client, sample):
    _png(sample / ".Photos" / "c.png")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "Photos/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "ok"
    assert st["protected_by_alias"] == 1
    assert st["protected_by_skipped_path"] == 0


# 6
def test_nested_alias_is_scoped(client, sample):
    _png(sample / "sub" / ".Photos" / "c.png")
    _png(sample / "other" / "Photos" / "keep.png")
    vid, _ = register_and_scan(client, sample)
    keep = _old_row(client, vid, "sub/Photos/a.jpg")
    gone = _old_row(client, vid, "other/Photos/gone.jpg")
    rescan(client, vid)
    assert _status(client, keep) == "ok"
    assert _status(client, gone) == "missing"


# 7
def test_dot_symlink_no_follow_creates_no_alias(client, sample):
    _png(sample / "real" / "r.png")
    _symlink(sample / "real", sample / ".link")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "link/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "missing"
    assert st["skipped_by_reason"].get("symlink", 0) >= 1


# 8
def test_dot_symlink_with_follow_creates_no_alias(client, sample):
    _png(sample / "store" / "s.png")
    _symlink(sample / "store", sample / ".Photos")
    client.app.state.cfg.follow_symlinks = True
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "Photos/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "missing"
    assert st["protected_by_alias"] == 0


# 9
def test_broken_dot_file_link_creates_no_alias(client, sample):
    _symlink(sample / "nope.png", sample / ".foo.png", is_dir=False)
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "foo.png")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "missing"
    # With follow_symlinks=False the link is rejected as a link before its
    # brokenness is examined, so the reason is "symlink", not "broken_link".
    assert st["skipped_by_reason"].get("symlink", 0) >= 1
    assert st["protected_by_alias"] == 0


def test_broken_dot_file_link_with_follow_reports_broken_link(client, sample):
    _symlink(sample / "nope.png", sample / ".foo.png", is_dir=False)
    client.app.state.cfg.follow_symlinks = True
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "foo.png")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "missing"
    assert st["skipped_by_reason"].get("broken_link", 0) >= 1
    assert st["protected_by_alias"] == 0


# 10
def test_dot_named_data_dir_creates_no_alias(tmp_path):
    from fastapi.testclient import TestClient
    from app import create_app
    from tests.conftest import make_cfg
    from tests.make_test_data import build_sample_tree
    lib = build_sample_tree(tmp_path / "library")
    cfg = make_cfg(lib / ".ivdata")
    with TestClient(create_app(cfg)) as c:
        vid, _ = register_and_scan(c, lib)
        iid = _old_row(c, vid, "ivdata/old.jpg")
        st = _stats(c, rescan(c, vid))
        assert _status(c, iid) == "missing"
        assert st["skipped_by_reason"].get("data_dir", 0) >= 1
        assert st["protected_by_alias"] == 0


# 11
def test_access_error_disables_missing_phase(client, sample, monkeypatch):
    sub = sample / "Photos"
    _png(sub / "a.png")
    _png(sample / ".Photos" / "c.png")
    vid, _ = register_and_scan(client, sample)
    a = find_image(client, "a.png")["id"]
    (sub / "a.png").unlink()
    real = os.scandir
    def fake(p):
        if os.path.normcase(str(p)) == os.path.normcase(str(sub)):
            raise PermissionError("denied")
        return real(p)
    monkeypatch.setattr(scanner_mod.os, "scandir", fake)
    st = _stats(client, rescan(client, vid))
    assert st["missing_check"] == "skipped_incomplete_walk"
    assert _status(client, a) == "ok"
    assert st["missing"] == 0


# 12
def test_exact_path_protection_excluded(client, sample):
    _png(sample / ".git" / "x.png")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, ".git/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "ok"
    assert st["protected_by_skipped_path"] >= 1


def test_exact_path_protection_dot_name(client, sample):
    _png(sample / ".Photos" / "c.png")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, ".Photos/old.jpg")
    rescan(client, vid)
    assert _status(client, iid) == "ok"


def test_exact_path_protection_symlink(client, sample):
    _png(sample / "real" / "r.png")
    _symlink(sample / "real", sample / ".link")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, ".link/old.jpg")
    rescan(client, vid)
    assert _status(client, iid) == "ok"


def test_exact_path_protection_cycle(client, sample):
    _symlink(sample, sample / "loop")
    client.app.state.cfg.follow_symlinks = True
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "loop/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "ok"
    assert st["skipped_by_reason"].get("cycle", 0) >= 1


@pytest.mark.skipif(os.name != "nt", reason="Windows Hidden attribute is platform-specific")
def test_exact_path_protection_windows_hidden(client, sample):
    import ctypes
    d = sample / "HiddenDir"
    _png(d / "h.png")
    ctypes.windll.kernel32.SetFileAttributesW(str(d), 0x2)
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "HiddenDir/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "ok"
    assert st["skipped_by_reason"].get("windows_hidden", 0) >= 1


# 13
def test_counters_no_double_count(client, sample):
    _png(sample / ".Photos" / "c.png")
    vid, _ = register_and_scan(client, sample)
    exact = _old_row(client, vid, ".Photos/old.jpg")
    aliased = _old_row(client, vid, "Photos/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, exact) == "ok"
    assert _status(client, aliased) == "ok"
    assert st["protected_by_skipped_path"] == 1
    assert st["protected_by_alias"] == 1
    assert st["aliases_created"] == 1
    assert st["skipped_by_reason"].get("dot_name") == 1


# 14
def test_skip_hidden_false_still_skips_dot_names(client, sample):
    client.app.state.cfg.skip_hidden = False
    _png(sample / ".Photos" / "c.png")
    vid, _ = register_and_scan(client, sample)
    iid = _old_row(client, vid, "Photos/old.jpg")
    st = _stats(client, rescan(client, vid))
    assert _status(client, iid) == "ok"
    assert st["skipped_by_reason"].get("dot_name") == 1