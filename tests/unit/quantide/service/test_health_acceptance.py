"""Strict installer health acceptance: readiness, migration state and versions."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from quantide.service.health_acceptance import (
    HealthAcceptanceError,
    HealthExpectation,
    check_health,
    wait_for_health,
)
from quantide.storage_versions import get_version_info

EXPECTED = HealthExpectation(
    app_version="0.6.0",
    db_schema=1,
    config=1,
    data_layout=1,
    edition="millionaire",
)


def _payload(**overrides):
    payload = {
        "status": "ok",
        "pid": 4321,
        "edition": "millionaire",
        "readiness": True,
        "business_ready": False,
        "version": {
            "app": "0.6.0",
            "db_schema": 1,
            "config": 1,
            "data_layout": 1,
            "plugin_api": 1,
            "model_format": 1,
            "cli_schema": "1.0",
            "skill": None,
        },
        "migration": {"state": "CURRENT", "pending": []},
    }
    payload.update(overrides)
    return payload


def test_accepts_a_fully_ready_current_payload():
    assert check_health(_payload(), EXPECTED) is None


def test_readiness_must_be_the_real_boolean_true():
    for readiness in (1, "true", None, False):
        assert check_health(_payload(readiness=readiness), EXPECTED) == "readiness"
    assert check_health({key: value for key, value in _payload().items() if key != "readiness"}, EXPECTED) == "readiness"


def test_status_and_migration_state_must_be_current():
    assert check_health(_payload(status="blocked"), EXPECTED) == "status"
    assert check_health(
        _payload(migration={"state": "MIGRATION_REQUIRED", "pending": []}), EXPECTED
    ) == "migration.state"
    assert check_health(
        _payload(migration={"state": "CURRENT", "pending": [{"version": 2}]}), EXPECTED
    ) == "migration.pending"
    assert check_health(_payload(migration={"pending": []}), EXPECTED) == "migration.state"


def test_expected_versions_come_from_the_expectation_not_the_response():
    assert check_health(_payload(version={**_payload()["version"], "app": "0.5.0"}), EXPECTED) == "version.app"
    for key, value in (("db_schema", 2), ("config", 2), ("data_layout", 2)):
        version = {**_payload()["version"], key: value}
        assert check_health(_payload(version=version), EXPECTED) == f"version.{key}"
    for key in ("app", "db_schema", "config", "data_layout"):
        version = {**_payload()["version"]}
        del version[key]
        assert check_health(_payload(version=version), EXPECTED) == f"version.{key}"


def test_versions_must_be_integers_not_booleans():
    version = {**_payload()["version"], "db_schema": True}
    assert check_health(_payload(version=version), EXPECTED) == "version.db_schema"


def test_pid_must_be_positive_and_change_after_restart():
    assert check_health(_payload(pid=0), EXPECTED) == "pid"
    assert check_health(_payload(pid="4321"), EXPECTED) == "pid"
    assert check_health(_payload(pid=4321), EXPECTED, previous_pid=4321) == "pid.unchanged"
    assert check_health(_payload(pid=4322), EXPECTED, previous_pid=4321) is None


def test_edition_is_checked():
    assert check_health(_payload(edition=""), EXPECTED) == "edition"
    assert check_health(_payload(edition="millionaire-pro"), EXPECTED) == "edition.mismatch"


def test_reasons_never_echo_response_values():
    payload = _payload(
        secret="LEAK-ME",
        version={**_payload()["version"], "app": "9.9.9"},
    )
    reason = check_health(payload, EXPECTED)
    assert reason == "version.app"
    assert "9.9.9" not in reason
    assert "LEAK-ME" not in reason


def test_expectation_current_uses_program_version_definitions():
    facts = get_version_info()
    expected = HealthExpectation.from_current()
    assert expected.app_version == facts.app_version
    assert expected.db_schema == facts.db_schema_version
    assert expected.config == facts.config_version
    assert expected.data_layout == facts.data_layout_version
    assert expected.edition


class _HealthHandler(BaseHTTPRequestHandler):
    payload: dict = {}
    status = 200

    def do_GET(self):  # noqa: N802 - HTTP handler API
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep test output free of request details
        return


def _serve(payload: dict, status: int = 200):
    handler = type(
        "Handler", (_HealthHandler,), {"payload": payload, "status": status}
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/api/health"


def test_real_loopback_service_is_accepted():
    server, url = _serve(_payload())
    try:
        result = wait_for_health(url, EXPECTED, timeout=2, interval=0.02)
    finally:
        server.shutdown()
        server.server_close()
    assert result["pid"] == 4321
    assert result["migration"]["state"] == "CURRENT"


def test_real_loopback_old_or_wrong_service_is_rejected_without_leaking():
    old_payload = {
        "status": "ok",
        "pid": 4321,
        "edition": "millionaire",
        "secret": "DO-NOT-LEAK",
    }
    server, url = _serve(old_payload)
    try:
        with pytest.raises(HealthAcceptanceError) as caught:
            wait_for_health(url, EXPECTED, timeout=0.2, interval=0.02)
    finally:
        server.shutdown()
        server.server_close()
    assert "readiness" in str(caught.value)
    assert "DO-NOT-LEAK" not in str(caught.value)


def test_real_loopback_http_error_is_retried_until_timeout():
    server, url = _serve(_payload(), status=503)
    try:
        with pytest.raises(HealthAcceptanceError) as caught:
            wait_for_health(url, EXPECTED, timeout=0.2, interval=0.02)
    finally:
        server.shutdown()
        server.server_close()
    assert "unreachable" in str(caught.value)
