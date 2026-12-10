import json
import logging
from logging.handlers import RotatingFileHandler

import pytest

from config import Config, load_config
from app import setup_logging


@pytest.mark.parametrize(("key", "value"), [
    ("port", True), ("port", 0), ("port", 65536),
    ("thumb_size", "large"), ("workers", 0), ("workers", 17),
    ("follow_symlinks", 1), ("skip_hidden", "false"),
    ("extra_exclude_dirs", "node_modules"), ("extra_exclude_dirs", ["", 3]),
    ("ocr_timeout_seconds", -1), ("embedding_timeout_seconds", 3601),
    ("embedding_dimension", 0), ("embedding_api_base", "localhost:8791"),
    ("auth_token", 42),
])
def test_load_config_rejects_invalid_values(tmp_path, key, value):
    (tmp_path / "config.json").write_text(json.dumps({key: value}), encoding="utf-8")
    with pytest.raises(ValueError, match=key):
        load_config(tmp_path)


def test_load_config_ignores_unknown_keys_and_keeps_defaults(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"future_setting": "ignored", "workers": 3}), encoding="utf-8")
    cfg = load_config(tmp_path)
    assert cfg.workers == 3
    assert not hasattr(cfg, "future_setting")


def test_load_config_rejects_non_object_json(tmp_path):
    (tmp_path / "config.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_config(tmp_path)


def test_setup_logging_uses_bounded_rotation(tmp_path):
    logger = logging.getLogger("imagevault")
    previous = logger.handlers[:]
    for handler in previous:
        logger.removeHandler(handler)
        handler.close()
    try:
        cfg = Config(data_dir=tmp_path)
        cfg.logs_dir.mkdir(parents=True, exist_ok=True)
        setup_logging(cfg)
        file_handlers = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(file_handlers) == 1
        assert file_handlers[0].maxBytes == 5 * 1024 * 1024
        assert file_handlers[0].backupCount == 4
    finally:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
        for handler in previous:
            logger.addHandler(handler)


def test_separate_data_dirs_produce_separate_databases(tmp_path):
    first = load_config(tmp_path / "instance-a")
    second = load_config(tmp_path / "instance-b")

    assert first.db_path != second.db_path
    assert first.data_dir != second.data_dir
    assert first.db_path.parent == first.data_dir
    assert second.db_path.parent == second.data_dir
