"""The strategy workbench tool set: three tools, one sandbox, real S1–S5."""

from __future__ import annotations

import textwrap

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.service import ai_strategy_tools
from quantide.service.ai_strategy_tools import (
    TOOL_HANDLERS,
    TOOL_SCHEMAS,
    execute_tool,
    write_strategy_plugin,
)
from quantide.service.ai_tool_support import AIToolError

_GOOD = """
from __future__ import annotations

import datetime
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy


class AiBreakoutStrategy(BaseStrategy):
    \"\"\"30 分钟动量模板，只使用已闭合 bar。\"\"\"

    BAR_INTERVAL = "30m"
    STRATEGY_ID = "AiBreakoutStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "AI 30 分钟动量"
    fill_mode = "next_open"
    REQUIRED_DATASETS = ("bars:30m",)
    PARAMS: dict[str, Any] = {"symbols": ["000001.SZ"], "initial_cash": 100_000}

    @staticmethod
    def default_config() -> dict[str, Any]:
        return dict(AiBreakoutStrategy.PARAMS)

    async def on_bar(self, tm: datetime.datetime) -> None:
        for asset in self.config["symbols"]:
            bars = self.get_bars(
                asset, count=8, end_dt=tm,
                frame_type=FrameType.MIN30, include_forming_bar=False,
            )
            if bars is None or bars.is_empty():
                continue
"""

_NO_STRATEGY = """
VALUE = 1
"""

_WRONG_INTERVAL = """
from typing import Any

from quantide.core.strategy import BaseStrategy


class AiBadStrategy(BaseStrategy):
    \"\"\"周期非法的策略。\"\"\"

    BAR_INTERVAL = "5m"
    STRATEGY_ID = "AiBadStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "非法周期"
    PARAMS: dict[str, Any] = {}

    @staticmethod
    def default_config() -> dict[str, Any]:
        return {}
"""


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    directory = config / "strategies"
    directory.mkdir(parents=True)
    yield directory
    set_app_config_dir_override(previous)


def test_tool_set_is_exactly_the_three_strategy_tools():
    names = {item["function"]["name"] for item in TOOL_SCHEMAS}
    assert names == {
        "write_strategy_plugin",
        "run_strategy_wind_tunnel",
        "run_strategy_backtest",
    }
    assert set(TOOL_HANDLERS) == names


def test_no_shell_path_or_url_tool_is_exposed():
    names = {item["function"]["name"] for item in TOOL_SCHEMAS}
    for forbidden in ("shell", "run_command", "read_file", "write_file", "fetch_url"):
        assert forbidden not in names
    for item in TOOL_SCHEMAS:
        parameters = item["function"]["parameters"]["properties"]
        assert "url" not in parameters
        assert "path" not in parameters


def test_write_strategy_plugin_writes_one_direct_child(workbench):
    directory = workbench
    result = write_strategy_plugin(
        {"strategy_id": "ai_breakout", "code": textwrap.dedent(_GOOD)}
    )

    assert result["ok"] is True
    assert (directory / "ai_breakout.py").read_text(encoding="utf-8") == textwrap.dedent(_GOOD)
    assert result["smoke_check"]["passed"] is True
    assert result["smoke_check"]["bar_interval"] == "30m"


@pytest.mark.parametrize(
    "strategy_id", ["../escape", "/absolute/path", "LightGBM1DStrategy", "A_Bad"]
)
def test_write_strategy_plugin_rejects_traversal_absolute_and_builtin(workbench, strategy_id):
    with pytest.raises(AIToolError) as exc:
        write_strategy_plugin({"strategy_id": strategy_id, "code": _GOOD})
    assert exc.value.code in {"invalid_strategy_id", "builtin_conflict", "path_escape"}


def test_write_strategy_plugin_rejects_symlink_escape(workbench, tmp_path):
    directory = workbench
    outside = tmp_path / "outside.py"
    outside.write_text(_GOOD, encoding="utf-8")
    (directory / "ai_breakout.py").symlink_to(outside)

    with pytest.raises(AIToolError) as exc:
        write_strategy_plugin({"strategy_id": "ai_breakout", "code": _GOOD})
    assert exc.value.code == "path_escape"
    assert outside.read_text(encoding="utf-8") == _GOOD


def test_write_strategy_plugin_reports_a_file_without_a_strategy(workbench):
    result = write_strategy_plugin(
        {"strategy_id": "ai_breakout", "code": textwrap.dedent(_NO_STRATEGY)}
    )
    assert result["smoke_check"]["passed"] is False
    assert "BaseStrategy" in result["smoke_check"]["message"]


def test_write_strategy_plugin_rejects_an_invalid_interval(workbench):
    result = write_strategy_plugin(
        {"strategy_id": "ai_bad", "code": textwrap.dedent(_WRONG_INTERVAL)}
    )
    assert result["smoke_check"]["passed"] is False
    assert "BAR_INTERVAL" in result["smoke_check"]["message"]


def test_execute_tool_returns_a_structured_refusal(workbench):
    assert execute_tool("run_shell", {})["code"] == "unknown_tool"
    refused = execute_tool("write_strategy_plugin", {"strategy_id": "../x", "code": _GOOD})
    assert refused["code"] == "invalid_strategy_id"


@pytest.mark.parametrize("missing", [False, True])
def test_wind_tunnel_runs_the_real_engine_for_a_workshop_strategy(workbench, missing):
    code = textwrap.dedent(_GOOD)
    if missing:
        code = code.replace('["000001.SZ"]', '["000001.SZ", "999999.SZ"]')
    write_strategy_plugin({"strategy_id": "ai_breakout", "code": code})

    result = ai_strategy_tools.run_strategy_wind_tunnel({"strategy_id": "ai_breakout"})

    assert result["status"] in {"PASS", "FAIL", "INCONCLUSIVE"}, result["diagnostics"]
    assert result["fingerprint"]
    assert result["strategy_id"] == "AiBreakoutStrategy"
    checks = {item["check_id"]: item["status"] for item in result["checks"]}
    assert set(checks) == {"S1.contract", "S2.smoke", "S3.future", "S4.account", "S5.determinism"}
    assert checks["S1.contract"] == "PASS"
    assert checks["S2.smoke"] == "INCONCLUSIVE", result["diagnostics"]
    smoke = next(item for item in result["diagnostics"] if item["code"] == "S2.smoke")
    assert "零成交" in smoke["message"]
    expected = {"orders": 0, "signals": 0, "trades": 0}
    if missing:
        assert "999999.SZ" in smoke["message"]
        assert smoke["details"] == {**expected, "missing_assets": ["999999.SZ"]}
    else:
        assert smoke["details"] == expected
    assert all(checks[key] == "PASS" for key in ("S3.future", "S4.account", "S5.determinism"))
    assert "ModuleNotFoundError" not in str(result)
    assert result["paper_eligible"] is (result["status"] == "PASS")


def test_wind_tunnel_refuses_a_missing_file(workbench):
    with pytest.raises(AIToolError) as exc:
        ai_strategy_tools.run_strategy_wind_tunnel({"strategy_id": "ghost"})
    assert exc.value.code == "strategy_missing"


def test_wind_tunnel_validates_the_window(workbench):
    write_strategy_plugin({"strategy_id": "ai_breakout", "code": textwrap.dedent(_GOOD)})
    with pytest.raises(AIToolError) as exc:
        ai_strategy_tools.run_strategy_wind_tunnel(
            {"strategy_id": "ai_breakout", "start": "2024-12-31", "end": "2024-01-01"}
        )
    assert exc.value.code == "invalid_window"


def test_backtest_reports_the_badge_even_when_not_pass(workbench):
    """A non-PASS strategy may still run; the badge is reported, never hidden."""
    write_strategy_plugin({"strategy_id": "ai_breakout", "code": textwrap.dedent(_GOOD)})

    result = ai_strategy_tools.run_strategy_backtest({"strategy_id": "ai_breakout"})

    assert result["ok"] is True
    assert result["badge_status"] in {"PASS", "FAIL", "INCONCLUSIVE"}
    assert result["badge"]
    assert result["backtest"]
    assert result["backtest"]["initial_cash"] == 100_000
    assert result["backtest"]["equity_curve"][0]["total"] == 100_000
    assert result["backtest"]["start"] == result["start"]
    assert result["backtest"]["end"] == result["end"]
    assert result["fingerprint"]
    assert result["paper_eligible"] is (result["badge_status"] == "PASS")
