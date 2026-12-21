"""Offline closed loops for the provider-authoring Skill and the provider studio.

``AC-5219`` requires the exact sequence the Skill documents —
``init → check(FAIL) → fix → check(PASS) → register → sync`` — to run through the
real CLI in a child process.  ``AC-5217`` requires the same loop through the Web
workbench with a Mock OpenAI-compatible server on loopback, and that the model
never sees a token value.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from quantide.data.datasets.schema import REQUIRED_DATASETS, schema_for
from quantide.service.ai_studio_store import get_session, latest_assistant_cards
from tests.e2e.support.openai_stub import OpenAIStub, _assistant
from tests.e2e.support.system_settings_session import system_settings_e2e_session

pytestmark = [pytest.mark.e2e, pytest.mark.release_gate]

_PROVIDER_TOKEN = "sk-provider-e2e-secret-7777"
_DECLARED_DATASETS = (*REQUIRED_DATASETS, "st_status")
_PARQUET_FILES = {
    "calendar": "calendar.parquet",
    "security_list": "security_list.parquet",
    "bars:1d": "bars_1d.parquet",
    "adj_factor": "adj_factor.parquet",
    "limit_price": "limit_price.parquet",
    "st_status": "st_status.parquet",
}

#: A 7-method provider that reads parquets seeded beside it (R-03 forbids
#: importing the sample API).  The bad variant multiplies daily volume by 100
#: (shares instead of lots) so the wind tunnel must reject it with the unit hint.
_PROVIDER_TEMPLATE = """
import datetime as dt
import pathlib

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame

_HERE = pathlib.Path(__file__).resolve().parent
_EXCHANGES = {{"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}}


def _filter_frame(frame: pl.DataFrame, request: DatasetRequest) -> pl.DataFrame:
    if frame.is_empty():
        return frame
    if request.markets:
        if "exchange" in frame.columns and "asset" not in frame.columns:
            wanted = [_EXCHANGES.get(m.upper(), m.upper()) for m in request.markets]
            frame = frame.filter(pl.col("exchange").is_in(wanted))
        elif "asset" in frame.columns:
            wanted = [m.upper() for m in request.markets]
            frame = frame.filter(pl.col("asset").str.split(".").list.last().is_in(wanted))
    if request.assets and "asset" in frame.columns:
        frame = frame.filter(pl.col("asset").is_in(list(request.assets)))
    if request.start and "date" in frame.columns:
        start = dt.date.fromisoformat(str(request.start)[:10])
        frame = frame.filter(pl.col("date").cast(pl.Date) >= start)
    if request.end and "date" in frame.columns:
        end = dt.date.fromisoformat(str(request.end)[:10])
        frame = frame.filter(pl.col("date").cast(pl.Date) <= end)
    return frame


class _SampleProvider:
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter_frame(pl.read_parquet(_HERE / "calendar.parquet"), request)

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter_frame(pl.read_parquet(_HERE / "security_list.parquet"), request)

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        frame = _filter_frame(pl.read_parquet(_HERE / "bars_1d.parquet"), request)
{bars_transform}

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter_frame(pl.read_parquet(_HERE / "adj_factor.parquet"), request)

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter_frame(pl.read_parquet(_HERE / "limit_price.parquet"), request)

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter_frame(pl.read_parquet(_HERE / "st_status.parquet"), request)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id={provider_id!r},
    display_name="Skill Core Provider",
    version="1.0.0",
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH", "SZ")),
        DatasetCapability(dataset="limit_price", markets=("SH", "SZ")),
        DatasetCapability(dataset="st_status", markets=("SH", "SZ")),
    ),
    provider=_SampleProvider(),
    unavailable_reasons={{"bars:30m": "sample source does not provide 30m bars"}},
)
"""

_BAD_BARS = '        return frame.with_columns((pl.col("volume") * 100.0).alias("volume"))'
_GOOD_BARS = "        return frame"

_BAD_UNITS = _PROVIDER_TEMPLATE.format(provider_id="skill_core", bars_transform=_BAD_BARS)
_GOOD = _PROVIDER_TEMPLATE.format(provider_id="skill_core", bars_transform=_GOOD_BARS)


def _seed_provider_parquets(directory: Path) -> None:
    """Write the six sample dataset frames beside the provider (pure contract)."""
    from quantide.data.datasets.samples import read_sample

    directory.mkdir(parents=True, exist_ok=True)
    for dataset, filename in _PARQUET_FILES.items():
        frame = read_sample(dataset)  # type: ignore[arg-type]
        if dataset == "bars:1d" and "sec_type" in frame.columns:
            frame = frame.filter(pl.col("sec_type") == "stock")
        columns = list(schema_for(dataset).columns)  # type: ignore[arg-type]
        frame.select(columns).write_parquet(directory / filename)


def _runner(tmp_path: Path) -> Path:
    path = tmp_path / "cli_runner.py"
    path.write_text(
        "from quantide.cli import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    return path


def _env(tmp_path: Path, runner: Path, config_home: Path, data_home: Path) -> dict[str, str]:
    return {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config_home),
        "QUANTIDE_DATA_HOME": str(data_home),
        "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "CLI_RUNNER": str(runner),
        "SKILL_PROVIDER_TOKEN": _PROVIDER_TOKEN,
    }


def _run(env: dict[str, str], *args: str) -> tuple[int, dict[str, Any]]:
    completed = subprocess.run(
        [sys.executable, env["CLI_RUNNER"], *args],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        check=False,
    )
    streams = completed.stdout + completed.stderr
    assert "NaN" not in streams and "Infinity" not in streams, completed.stderr[-1000:]
    assert _PROVIDER_TOKEN not in streams
    assert completed.stdout.strip(), completed.stderr[-2000:]
    return completed.returncode, json.loads(completed.stdout)


@pytest.mark.timeout(300)
def test_skill_closed_loop_init_check_fix_register_sync(tmp_path: Path) -> None:
    """The Skill's documented sequence works end to end with the real CLI."""
    config_home = tmp_path / "config"
    data_home = tmp_path / "market"
    env = _env(tmp_path, _runner(tmp_path), config_home, data_home)
    provider_dir = config_home / "providers"

    rc, created = _run(
        env,
        "provider",
        "init",
        "skill_core",
        "--dataset",
        ",".join(_DECLARED_DATASETS),
        "--market",
        "SH,SZ",
        "--json",
    )
    assert rc == 0 and created["ok"] is True
    path = Path(str((created["data"] or {})["path"]))
    assert path.parent.resolve() == provider_dir.resolve()

    _seed_provider_parquets(provider_dir)
    path.write_text(_BAD_UNITS, encoding="utf-8")
    rc, bad = _run(env, "provider", "check", "skill_core", "--json")
    assert rc == 3 and bad["status"] == "FAIL"
    diffs = [
        diag["first_difference"]
        for diag in bad["diagnostics"]
        if diag.get("first_difference") is not None
    ]
    assert diffs
    first = next((item for item in diffs if item.get("field") == "volume"), diffs[0])
    assert first["field"] == "volume"
    assert "手" in (first["hint"] or "")

    # Register must refuse the failing implementation and write nothing.
    rc, refused = _run(env, "provider", "register", "skill_core", "--json")
    assert rc == 3 and refused["data"]["registered"] is False
    assert not (provider_dir / "registry.json").exists()

    path.write_text(_GOOD, encoding="utf-8")
    rc, passed = _run(env, "provider", "check", "skill_core", "--json")
    assert rc == 0 and passed["status"] == "PASS"
    assert passed["data"]["coverage"]["rows_compared"] > 0

    rc, registered = _run(env, "provider", "register", "skill_core", "--json")
    assert rc == 0 and registered["data"]["registered"] is True
    registry = json.loads((provider_dir / "registry.json").read_text(encoding="utf-8"))
    record = registry["providers"]["skill_core"]
    assert record["status"] == "PASS"
    for key in ("source_hash", "sample_version", "checker_version", "fingerprint"):
        assert record[key]

    for dataset in _DECLARED_DATASETS:
        interval = "1d" if dataset == "bars:1d" else "-"
        for market in ("SH", "SZ"):
            rc, enabled = _run(
                env,
                "provider",
                "enable",
                "skill_core",
                "--dataset",
                dataset,
                "--market",
                market,
                "--interval",
                interval,
                "--json",
            )
            assert rc == 0 and enabled["data"]["key"] == f"{dataset}|{market}|{interval}"

    rc, synced = _run(
        env,
        "provider",
        "sync",
        "skill_core",
        "--dataset",
        "bars:1d",
        "--start",
        "2024-01-01",
        "--end",
        "2024-12-31",
        "--json",
    )
    assert rc == 0, synced
    assert synced["data"]["rows_written"] > 0

    # Editing the source after registration must make the badge STALE.
    path.write_text(_GOOD + "\n# edited after registration\n", encoding="utf-8")
    rc, listed = _run(env, "provider", "list", "--json")
    status = {item["provider_id"]: item["status"] for item in listed["data"]["providers"]}
    assert status["skill_core"] == "STALE"


def _session_id(location: str) -> str:
    values = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    return str(values["session_id"][0])


def _wait_until(predicate, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out waiting for the provider studio round")


def _save_ai_config(session, base_url: str, api_key: str) -> None:
    response = session.client.post(
        "/system/ai/save",
        data={
            "provider_preset": "custom",
            "base_url": base_url,
            "model": "mock-model",
            "api_key": api_key,
            "timeout_seconds": "5",
            "max_repair_rounds": "3",
            "max_tool_steps": "12",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


@pytest.mark.timeout(300)
def test_web_provider_studio_closed_loop_with_mock_model() -> None:
    """AC-5217: the provider workbench runs the five tools, never the token."""
    bad = _PROVIDER_TEMPLATE.format(provider_id="ai_core", bars_transform=_BAD_BARS)
    good = _PROVIDER_TEMPLATE.format(provider_id="ai_core", bars_transform=_GOOD_BARS)
    responses = [
        _assistant(calls=[("write_provider_plugin", {"provider_id": "ai_core", "code": bad})]),
        _assistant(calls=[("run_provider_wind_tunnel", {"provider_id": "ai_core"})]),
        _assistant(calls=[("write_provider_plugin", {"provider_id": "ai_core", "code": good})]),
        _assistant(calls=[("run_provider_wind_tunnel", {"provider_id": "ai_core"})]),
        _assistant(calls=[("register_provider", {"provider_id": "ai_core"})]),
        _assistant(content="数据源已注册；等待用户选择立即接入或稍后切换。"),
    ]
    with OpenAIStub(responses) as server, system_settings_e2e_session() as session:
        _save_ai_config(session, server.base_url, server.api_key)
        # R-03: the "good" provider reads parquets beside itself, not the API.
        _seed_provider_parquets(session.app_config_dir / "providers")
        created = session.client.get("/factors/studio/?kind=data_provider")
        assert created.status_code == 200
        session_id = str(
            [row for row in _provider_sessions() if row["artifact_kind"] == "data_provider"][0][
                "session_id"
            ]
        )
        posted = session.client.post(
            f"/factors/studio/sessions/{session_id}/messages",
            data={"message": "接入一个覆盖 5 个必需数据集和 st_status 的数据源"},
            follow_redirects=False,
        )
        assert posted.status_code == 303
        _wait_until(lambda: (get_session(session_id) or {}).get("status") == "completed")

        cards = latest_assistant_cards(session_id)
        stages = [card.get("stage") for card in cards]
        assert stages == [
            "understand",
            "generate",
            "wind_tunnel",
            "repair",
            "generate",
            "wind_tunnel",
            "register",
        ]
        failed = next(
            card for card in cards if card.get("stage") == "wind_tunnel" and card["status"] == "failed"
        )
        assert (failed.get("first_difference") or {}).get("field") == "volume"
        assert any(card.get("stage") == "repair" for card in cards)
        passed = next(
            card for card in cards if card.get("stage") == "wind_tunnel" and card["status"] == "passed"
        )
        assert passed.get("fingerprint")
        assert next(card for card in cards if card["stage"] == "register")["registered"] is True
        assert not any(card.get("stage") == "sync" for card in cards)

        # The model saw the five provider tools (including URL reading) and never a token value.
        payloads = [json.dumps(request, ensure_ascii=False) for request in server.state.requests]
        assert all(_PROVIDER_TOKEN not in payload for payload in payloads)
        tool_names = {item["function"]["name"] for item in server.state.requests[0]["tools"]}
        assert tool_names == {
            "read_user_source_url",
            "install_provider_dependencies",
            "write_provider_plugin",
            "run_provider_wind_tunnel",
            "register_provider",
        }
        assert not any(
            name in tool_names for name in ("run_shell", "read_file", "fetch_url")
        )

        panel = session.client.get(f"/factors/studio/sessions/{session_id}/panel")
        assert panel.status_code == 200
        for text in ("数据风洞体检", "注册数据源", "指纹", "立即接入", "稍后切换"):
            assert text in panel.text
        assert "缺少必需数据集" not in panel.text

        # Enabling is the user's action on the data-source page; once the keys are
        # enabled, the same sync tool writes the sample window.
        from quantide.service import ai_provider_tools
        from quantide.service.provider_service import enable

        for dataset in _DECLARED_DATASETS:
            interval = "1d" if dataset == "bars:1d" else None
            for market in ("SH", "SZ"):
                enable("ai_core", dataset=dataset, market=market, interval=interval)
        synced = ai_provider_tools.sync_provider_sample(
            {
                "provider_id": "ai_core",
                "start": "2024-01-01",
                "end": "2024-12-31",
            }
        )
        assert synced["ok"] is True, synced.get("diagnostics")
        assert synced["rows_written"] > 0


def _provider_sessions() -> list[dict[str, Any]]:
    from quantide.service.ai_studio_store import list_sessions

    return list_sessions()


@pytest.mark.timeout(300)
def test_web_strategy_studio_closed_loop_with_mock_model() -> None:
    """AC-5319: the strategy workbench writes, tunnels and backtests, no shell."""
    from tests.e2e.support.strategy_workbench import bad_strategy_source, good_strategy_source

    bad = bad_strategy_source("ai_breakout")
    good = good_strategy_source("ai_breakout")
    responses = [
        _assistant(calls=[("write_strategy_plugin", {"strategy_id": "ai_breakout", "code": bad})]),
        _assistant(calls=[("run_strategy_wind_tunnel", {"strategy_id": "ai_breakout"})]),
        _assistant(calls=[("write_strategy_plugin", {"strategy_id": "ai_breakout", "code": good})]),
        _assistant(calls=[("run_strategy_wind_tunnel", {"strategy_id": "ai_breakout"})]),
        _assistant(calls=[("run_strategy_backtest", {"strategy_id": "ai_breakout"})]),
        _assistant(content="策略已通过风洞并完成回测。"),
    ]
    with OpenAIStub(responses) as server, system_settings_e2e_session() as session:
        _save_ai_config(session, server.base_url, server.api_key)
        created = session.client.get("/factors/studio/?kind=strategy")
        assert created.status_code == 200
        session_id = str(
            [row for row in _provider_sessions() if row["artifact_kind"] == "strategy"][0][
                "session_id"
            ]
        )
        posted = session.client.post(
            f"/factors/studio/sessions/{session_id}/messages",
            data={"message": "写一个 30 分钟动量策略，只做已闭合 bar"},
            follow_redirects=False,
        )
        assert posted.status_code == 303
        _wait_until(lambda: (get_session(session_id) or {}).get("status") == "completed")

        cards = latest_assistant_cards(session_id)
        assert any(card.get("stage") == "backtest" for card in cards)
        backtest = next(card for card in cards if card.get("stage") == "backtest")
        assert backtest["badge_status"] in {"PASS", "FAIL", "INCONCLUSIVE"}
        assert backtest["backtest"]

        tool_names = {item["function"]["name"] for item in server.state.requests[0]["tools"]}
        assert tool_names == {
            "write_strategy_plugin",
            "run_strategy_wind_tunnel",
            "run_strategy_backtest",
        }
        assert not any(name in tool_names for name in ("run_shell", "read_file", "fetch_url"))
        payloads = [json.dumps(request, ensure_ascii=False) for request in server.state.requests]
        assert all(_PROVIDER_TOKEN not in payload for payload in payloads)
