import json

import pytest

from local_bugle.__main__ import main


def test_check_config(tmp_path, capsys, monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("LOCAL_BUGLE_"):
            monkeypatch.delenv(key)
    cfg = tmp_path / "c.json"
    cfg.write_text('{"generation_interval": "weekly"}')
    assert main(["--config", str(cfg), "--check-config"]) == 0
    assert json.loads(capsys.readouterr().out)["generation_interval"] == 168


def test_bad_config_exit_code(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "missing.json")]) == 2
    assert "cannot read config file" in capsys.readouterr().err


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
