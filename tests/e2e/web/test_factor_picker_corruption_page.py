"""AC-6011: corrupt wind-tunnel records degrade the picker page, gate still rejects."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.release_gate]

REPO_ROOT = Path(__file__).resolve().parents[3]
BROKEN_RECORDS = '{"schema_version": "1.0", "factors": '
NOTICE = "记录损坏"

_SERVE_SCRIPT = """
import sys

sys.path.insert(0, sys.argv[3])

import datetime

import uvicorn

from quantide.app_factory import create_app
from quantide.data.models.app_state import AppState
from quantide.service.init_wizard import init_wizard

app = create_app(app_config_dir=sys.argv[1], enforce_single_instance=False)
from tests.e2e.support.auth_fixture import ensure_test_admin
ensure_test_admin()
init_wizard.save_state(
    AppState(
        app_home=sys.argv[4],
        init_completed=True,
        init_step=10,
        init_started_at=datetime.datetime.now(),
        init_completed_at=datetime.datetime.now(),
        gateway_enabled=False,
        tushare_token="seed-token",
    )
)
init_wizard.reset_state_cache()
uvicorn.run(
    app,
    host="127.0.0.1",
    port=int(sys.argv[2]),
    log_level="error",
)
"""

_GATE_SCRIPT = """
import sys

sys.path.insert(0, sys.argv[1])

from quantide.factors.registry import resolve_feature_selection

try:
    resolve_feature_selection(["bias_5"], "1d")
except (ValueError, RuntimeError) as exc:
    print(type(exc).__name__)
    raise SystemExit(0)
print("GATE_PASSED")
raise SystemExit(1)
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for_health(base: str, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        assert process.poll() is None, "server exited during startup"
        try:
            httpx.get(base + "/api/health", timeout=1.0)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise AssertionError("server did not answer /api/health")


@pytest.mark.timeout(240)
def test_corrupt_records_degrade_the_real_picker_page_and_gate(tmp_path: Path) -> None:
    """A real out-of-checkout profile, a real server process and a real gate run."""
    from quantide.migrations import initialize_v1_profile

    config_home = tmp_path / "config-home"
    config_home.mkdir(parents=True, exist_ok=True)
    market_home = tmp_path / "market-data"
    market_home.mkdir(parents=True, exist_ok=True)
    initialize_v1_profile(config_home, data_home=market_home)
    records = config_home / "wind-tunnel-records.json"
    records.write_text(BROKEN_RECORDS, encoding="utf-8")
    before = records.read_bytes()

    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config_home),
        "QUANTIDE_DATA_HOME": str(market_home),
        "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SERVE_SCRIPT,
            str(config_home),
            str(port),
            str(REPO_ROOT),
            str(market_home),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        _wait_for_health(base, process)
        with httpx.Client(base_url=base, timeout=60.0, trust_env=False) as client:
            login = client.post(
                "/auth/login",
                data={"username": "admin", "password": "admin123"},
                follow_redirects=False,
            )
            assert login.status_code == 303

            page = client.get("/strategy/presets")
            assert page.status_code == 200
            assert NOTICE in page.text
            assert "无法显示验证状态" in page.text
            assert "data-factor-picker" in page.text
    finally:
        process.terminate()
        process.wait(timeout=30)

    assert records.read_bytes() == before

    gate = subprocess.run(
        [sys.executable, "-c", _GATE_SCRIPT, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert gate.returncode == 0, gate.stdout + gate.stderr
    assert gate.stdout.strip() in {"ValueError", "RuntimeError"}
