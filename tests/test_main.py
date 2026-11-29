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


def test_data_dir_flag_overrides_config(tmp_path, capsys):
    assert main(["--data-dir", str(tmp_path / "d"), "--check-config"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data_dir"] == str(tmp_path / "d")
    assert out["db_path"] == str(tmp_path / "d" / "local_bugle.db")


def test_main_builds_and_runs_daemon(tmp_path, monkeypatch):
    import local_bugle.daemon as daemon_mod

    calls = {}

    class FakeDaemon:
        def start(self, *, serve_api, block):
            calls["start"] = (serve_api, block)

        def close(self):
            calls["closed"] = True

    def fake_build(settings, environ=None):
        calls["data_dir"] = settings.data_dir
        return FakeDaemon()

    monkeypatch.setattr(daemon_mod, "build_daemon", fake_build)
    assert main(["--data-dir", str(tmp_path / "x")]) == 0
    assert calls == {"data_dir": tmp_path / "x", "start": (True, True), "closed": True}


def test_build_daemon_smoke(tmp_path):
    from local_bugle.config import Settings
    from local_bugle.daemon import build_daemon

    daemon = build_daemon(Settings(data_dir=tmp_path / "data"))
    try:
        daemon.start(serve_api=False)
        assert daemon.scheduler.running
        assert (tmp_path / "data" / "local_bugle.db").exists()
        assert daemon.store.load_settings() is not None
    finally:
        daemon.close()
    assert any("DaemonStarted" in line for line in (tmp_path / "data/logs/local-bugle.log")
               .read_text().splitlines())  # fmt: skip
