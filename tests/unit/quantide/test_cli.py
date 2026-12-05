from __future__ import annotations

import pytest

import quantide.cli as cli


def test_cli_starts_uvicorn_with_requested_bind(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_run(app: str, **kwargs: object) -> None:
        captured.update({"app": app, **kwargs})

    monkeypatch.setattr(cli.uvicorn, "run", fake_run)
    monkeypatch.setenv("QUANTIDE_OPEN_BROWSER", "0")

    assert cli.main(["--host", "127.0.0.1", "--port", "9123", "--no-browser"]) == 0
    assert captured == {
        "app": "quantide.app:app",
        "host": "127.0.0.1",
        "port": 9123,
        "reload": False,
    }


def test_cli_no_longer_accepts_stub_flag(monkeypatch) -> None:
    """AC-6008: the retired --stub flag is gone; use scripts/dev_stub_server.py."""
    monkeypatch.setattr(cli.uvicorn, "run", lambda *args, **kwargs: None)
    monkeypatch.delenv("QUANTIDE_ENABLE_DEV_STUBS", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--stub", "--no-browser"])
    assert excinfo.value.code == 2
    assert "QUANTIDE_ENABLE_DEV_STUBS" not in cli.os.environ


def test_cli_help_omits_stub_and_keeps_web_options(capsys) -> None:
    """AC-6008: help lists the web flags but no --stub."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    help_text = capsys.readouterr().out
    assert "--stub" not in help_text
    for flag in ("--host", "--port", "--reload", "--open", "--no-browser"):
        assert flag in help_text
