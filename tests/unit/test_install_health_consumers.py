"""Installation waiters must require the v0.6 version-aware health contract."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.service.health_acceptance import (
    HealthAcceptanceError,
    HealthExpectation,
)
from scripts.verify_installer import NativeInstallation, health, legacy_health

ROOT = Path(__file__).resolve().parents[2]
WAIT_SCRIPT = ROOT / "scripts" / "wait_for_service.py"


def _payload(expected: HealthExpectation, *, pid: int = 5001) -> dict:
    return {
        "status": "ok",
        "pid": pid,
        "edition": expected.edition or "millionaire",
        "readiness": True,
        "business_ready": False,
        "version": {
            "app": expected.app_version,
            "db_schema": expected.db_schema,
            "config": expected.config,
            "data_layout": expected.data_layout,
            "plugin_api": 1,
            "model_format": 1,
            "cli_schema": "1.0",
            "skill": None,
        },
        "migration": {"state": "CURRENT", "pending": []},
    }


class _Handler(BaseHTTPRequestHandler):
    payload: dict = {}
    status = 200

    def do_GET(self):  # noqa: N802 - HTTP handler API
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


def _serve(payload: dict):
    handler = type("Handler", (_Handler,), {"payload": payload})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/api/health"


def _profile_with_port(root: Path, port: int) -> Path:
    config = root / "config"
    data = root / "data"
    config.mkdir(parents=True)
    data.mkdir()
    initialize_v1_profile(config, data_home=data)
    connection = sqlite3.connect(config / "quantide.db")
    try:
        connection.execute(
            "INSERT OR REPLACE INTO app_state (id, app_host, app_port) VALUES (1, ?, ?)",
            ("127.0.0.1", port),
        )
        connection.commit()
    finally:
        connection.close()
    return config


def _run_wait_script(config: Path, *arguments: str) -> subprocess.CompletedProcess:
    env = dict(
        os.environ,
        QUANTIDE_CONFIG_HOME=str(config),
        QUANTIDE_DATA_HOME=str(config.parent / "data"),
        PYTHONPATH=str(ROOT),
        PYTHONDONTWRITEBYTECODE="1",
    )
    return subprocess.run(
        [sys.executable, str(WAIT_SCRIPT), *arguments],
        cwd=ROOT,
        env={**env, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def test_verify_installer_health_uses_strict_contract_and_restart_pid():
    expected = HealthExpectation.from_current()
    server, url = _serve(_payload(expected))
    try:
        accepted = health(previous_pid=5000, expected=expected, url=url, timeout=2)
        assert accepted["pid"] == 5001
        with pytest.raises(HealthAcceptanceError) as caught:
            health(previous_pid=5001, expected=expected, url=url, timeout=0.2)
    finally:
        server.shutdown()
        server.server_close()
    assert "pid.unchanged" in str(caught.value)


def test_verify_installer_health_rejects_wrong_versions():
    expected = HealthExpectation.from_current()
    payload = _payload(expected)
    payload["version"]["app"] = "0.5.0"
    server, url = _serve(payload)
    try:
        with pytest.raises(HealthAcceptanceError) as caught:
            health(expected=expected, url=url, timeout=0.2)
    finally:
        server.shutdown()
        server.server_close()
    assert "version.app" in str(caught.value)
    assert "0.5.0" not in str(caught.value)


def test_installer_expectation_is_read_from_the_installed_runtime():
    artifact = Path("dummy-installer")
    installation = NativeInstallation(artifact, Path("/tmp"))
    installation.python = Path(sys.executable)

    assert installation.expected_health() == HealthExpectation.from_current()


def test_installer_expectation_probes_the_installed_runtime_path(monkeypatch):
    from dataclasses import asdict

    artifact = Path("dummy-installer")
    installation = NativeInstallation(artifact, Path("/tmp"))
    installation.python = Path(sys.executable)
    captured = {}
    target = HealthExpectation(
        app_version="9.9.9",
        db_schema=7,
        config=7,
        data_layout=7,
        edition="millionaire",
    )

    def fake_check_output(command, **_kwargs):
        captured["command"] = command
        return json.dumps(asdict(target))

    monkeypatch.setattr("scripts.verify_installer.subprocess.check_output", fake_check_output)
    assert installation.expected_health() == target
    assert captured["command"][0] == str(Path(sys.executable))


def test_wait_script_accepts_a_ready_versioned_service(tmp_path):
    expected = HealthExpectation.from_current()
    server, url = _serve(_payload(expected))
    port = server.server_address[1]
    config = _profile_with_port(tmp_path, port)
    try:
        result = _run_wait_script(config, "--strict")
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stderr


def test_wait_script_rejects_an_old_status_only_service(tmp_path):
    old = {
        "status": "ok",
        "pid": 5001,
        "edition": "millionaire",
        "secret": "DO-NOT-LEAK",
    }
    server, _url = _serve(old)
    port = server.server_address[1]
    config = _profile_with_port(tmp_path, port)
    try:
        result = _run_wait_script(config, "--timeout", "0.3", "--interval", "0.02")
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode != 0
    assert "DO-NOT-LEAK" not in result.stderr


def test_wait_script_rejects_missing_fields_wrong_versions_and_bad_states(tmp_path):
    expected = HealthExpectation.from_current()
    broken = []

    missing = _payload(expected)
    del missing["readiness"]
    broken.append((missing, "readiness"))

    non_boolean = _payload(expected)
    non_boolean["readiness"] = "true"
    broken.append((non_boolean, "readiness"))

    not_ready = _payload(expected)
    not_ready["readiness"] = False
    broken.append((not_ready, "readiness"))

    not_current = _payload(expected)
    not_current["migration"] = {"state": "MIGRATION_REQUIRED", "pending": []}
    broken.append((not_current, "migration.state"))

    wrong_version = _payload(expected)
    wrong_version["version"]["app"] = "0.5.0"
    broken.append((wrong_version, "version.app"))

    for index, (payload, reason) in enumerate(broken):
        server, _url = _serve({**payload, "secret": "DO-NOT-LEAK"})
        port = server.server_address[1]
        config = _profile_with_port(tmp_path / f"case-{index}", port)
        try:
            result = _run_wait_script(config, "--strict", "--timeout", "0.3", "--interval", "0.02")
        finally:
            server.shutdown()
            server.server_close()
        assert result.returncode != 0, reason
        assert reason in result.stderr, (reason, result.stderr)
        assert "DO-NOT-LEAK" not in result.stderr


def test_wait_script_legacy_mode_is_explicit_and_accepts_status_only(tmp_path):
    old = {"status": "ok", "pid": 5001, "edition": "millionaire"}
    server, _url = _serve(old)
    port = server.server_address[1]
    config = _profile_with_port(tmp_path, port)
    try:
        result = _run_wait_script(
            config, "--legacy-status-only", "--timeout", "2", "--interval", "0.02"
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stderr


def test_legacy_health_keeps_port_only_contract_for_tray_and_menu():
    old = {"status": "ok", "pid": 5001, "edition": "millionaire"}
    server, url = _serve(old)
    try:
        accepted = legacy_health(url=url, timeout=2)
        with pytest.raises(RuntimeError):
            legacy_health(previous_pid=5001, url=url, timeout=0.05)
    finally:
        server.shutdown()
        server.server_close()
    assert accepted["pid"] == 5001
