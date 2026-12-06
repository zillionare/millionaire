from __future__ import annotations

import json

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


def test_doctor_json_dispatches_before_research_runtime(monkeypatch, capsys) -> None:
    from quantide.service import upgrade_cli

    payload = upgrade_cli.envelope(
        "doctor",
        ok=True,
        status="CURRENT",
        exit_code=0,
        data={"pending": [], "versions": {"skill": None, "storage": {}}},
    )

    def fake_doctor_payload(*args, **kwargs):
        del args, kwargs
        return payload, 0

    monkeypatch.setattr(upgrade_cli, "doctor_payload", fake_doctor_payload)

    assert cli.main(["doctor", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "doctor"
    assert output["status"] == "CURRENT"


def test_migrate_check_json_returns_contract_exit_code(monkeypatch, capsys) -> None:
    from quantide.service import upgrade_cli

    payload = upgrade_cli.envelope(
        "migrate.check",
        ok=False,
        status="MIGRATION_REQUIRED",
        exit_code=3,
        data={"pending": [], "versions": {"skill": None, "storage": {}}},
    )

    def fake_migrate_check_payload(*args, **kwargs):
        del args, kwargs
        return payload, 3

    monkeypatch.setattr(
        upgrade_cli, "migrate_check_payload", fake_migrate_check_payload
    )

    assert cli.main(["migrate", "check", "--json"]) == 3
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "migrate.check"


def test_migrate_without_subcommand_is_a_request_error(capsys) -> None:
    assert cli.main(["migrate"]) == 2
    assert "缺少子命令" in capsys.readouterr().err


def test_doctor_keeps_json_contract_on_lower_level_failure(monkeypatch, capsys) -> None:
    from quantide.service import upgrade_cli

    def broken_payload(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("failed in /home/secret/config")

    monkeypatch.setattr(upgrade_cli, "doctor_payload", broken_payload)

    assert cli.main(["doctor", "--json"]) == 5
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "ERROR"
    assert output["diagnostics"][0]["code"] == "EXECUTION_FAILED"
    assert "secret" not in json.dumps(output)
