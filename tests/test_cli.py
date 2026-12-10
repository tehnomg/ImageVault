import sys
from pathlib import Path

import app
from config import Config


def test_main_loads_config_from_data_dir_for_show_token(tmp_path, monkeypatch, capsys):
    requested = []

    def fake_load_config(data_dir=None):
        requested.append(data_dir)
        return Config(data_dir=Path(data_dir), auth_token="instance-token")

    monkeypatch.setattr(app, "load_config", fake_load_config)
    monkeypatch.setattr(sys, "argv", ["app.py", "--data-dir", str(tmp_path), "--show-token"])

    app.main()

    assert requested == [tmp_path]
    assert capsys.readouterr().out.strip() == "instance-token"


def test_main_uses_default_data_dir_when_argument_is_omitted(monkeypatch, capsys):
    requested = []

    def fake_load_config(data_dir=None):
        requested.append(data_dir)
        return Config(auth_token=None)

    monkeypatch.setattr(app, "load_config", fake_load_config)
    monkeypatch.setattr(sys, "argv", ["app.py", "--show-token"])

    app.main()

    assert requested == [None]
    assert "auth token is not set" in capsys.readouterr().out
