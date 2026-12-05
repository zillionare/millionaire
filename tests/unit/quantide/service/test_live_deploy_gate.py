"""AC-6012: every community-edition live-deploy entry refuses, with auditable evidence."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import quantide.cli as cli_mod
from quantide.config.features import (
    LIVE_TRADING_UNAVAILABLE_MESSAGE,
    FeatureUnavailableError,
)
from quantide.core.enums import BrokerKind
from quantide.service.registry import BrokerRegistry
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.web.middleware_feature import _match_feature_for_path


@pytest.fixture
def manager(tmp_path: Path) -> StrategyRuntimeManager:
    """Build a CE manager that has a gateway broker, so only the edition gate can refuse."""
    instance = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    instance._lock = threading.RLock()
    instance._account_runtimes = {}
    instance._strategy_runtimes = {}
    instance._backtest_runtimes = {}
    instance._backtest_history = {}
    instance._runtime_specs = {}
    instance._blocked_accounts = {}
    instance._blocked_strategies = {}
    instance._risk_events = []
    instance._runtime = None
    registry = BrokerRegistry()
    gateway = MagicMock()
    registry.register(BrokerKind.QMT, "gateway", gateway)
    instance._registry = registry
    instance._adapters = None
    instance._market_data = None
    instance._gateway_broker = gateway
    instance._state_file = lambda: tmp_path / "strategy_runtimes.json"
    return instance


def _live_spec(mode: str = "live") -> dict[str, object]:
    return {
        "runtime_id": "live:gateway",
        "mode": mode,
        "account_kind": "qmt",
        "portfolio_id": "gateway",
        "interval": "1d",
        "config": {},
        "principal": 0.0,
        "status": "running",
    }


def test_deploy_to_live_refuses_before_resolving_the_backtest(
    manager: StrategyRuntimeManager,
) -> None:
    """The Web deploy path must refuse on the edition gate, not later on missing state."""
    manager._resolve_backtest_run = MagicMock(side_effect=AssertionError("must not resolve"))

    with pytest.raises(FeatureUnavailableError, match="CE edition"):
        manager.deploy_to_live(
            portfolio_id="bt-1",
            account_id="gateway:default",
            registry=manager._registry,
            market_data=None,
        )

    manager._resolve_backtest_run.assert_not_called()


@pytest.mark.parametrize("mode", ["live", "LIVE", "Live", " live", "live "])
def test_start_strategy_runtime_refuses_every_live_spelling(
    manager: StrategyRuntimeManager, mode: str
) -> None:
    """A live mode must not slip through on case or surrounding whitespace."""
    manager._start_verified_runtime = MagicMock(return_value="started")

    with pytest.raises(FeatureUnavailableError, match="CE edition"):
        manager._start_strategy_runtime(
            mode=mode,
            strategy_name="DualMAStrategy",
            config={},
            broker=MagicMock(),
            portfolio_id="gateway",
            source_backtest_portfolio_id="bt-1",
            account_kind="qmt",
            interval="1d",
            market_data=None,
        )

    manager._start_verified_runtime.assert_not_called()


@pytest.mark.parametrize("mode", ["live", "LIVE", "live ", " Live"])
def test_restoring_a_persisted_live_spec_is_refused(
    manager: StrategyRuntimeManager, mode: str
) -> None:
    """A persisted/hand-edited state file cannot restart a live runtime in CE."""
    manager._start_verified_runtime = MagicMock(return_value="started")

    with pytest.raises(FeatureUnavailableError, match="CE edition"):
        manager._start_from_spec(_live_spec(mode))

    manager._start_verified_runtime.assert_not_called()


@pytest.mark.parametrize("mode", ["live", "live "])
def test_manual_start_of_a_persisted_live_spec_is_refused(
    manager: StrategyRuntimeManager, mode: str
) -> None:
    """The runtime-monitor start button must not resume a live spec in CE."""
    manager._runtime_specs["live:gateway"] = _live_spec(mode)
    manager._start_verified_runtime = MagicMock(return_value="started")

    with pytest.raises(FeatureUnavailableError, match="CE edition"):
        manager.start_strategy_runtime("live:gateway")

    manager._start_verified_runtime.assert_not_called()
    spec = manager._runtime_specs["live:gateway"]
    assert spec["status"] == "blocked"
    assert spec["block_scope"] == "edition"
    assert "CE edition" in str(spec["block_reason"])


@pytest.mark.parametrize("mode", ["live", "live ", "Live"])
def test_restart_restoration_blocks_a_live_spec_with_the_edition_scope(
    manager: StrategyRuntimeManager, mode: str
) -> None:
    """Restart restoration marks the spec blocked instead of silently skipping the gate."""
    spec = _live_spec(mode)

    assert manager._edition_prevents_restoration(spec, "live:gateway") is True
    assert spec["status"] == "blocked"
    assert spec["block_scope"] == "edition"


@pytest.mark.parametrize(
    "path",
    [
        "/strategy/backtest/bt-1/deploy/live",
        "/strategy/backtest/bt-1/deploy/live/modal",
        "/live/",
        "/trade/live/p1",
        "/system/accounts/live",
    ],
)
def test_middleware_matches_every_live_web_route(path: str) -> None:
    """The Web layer's edition gate must cover each live route prefix."""
    assert _match_feature_for_path(path) == "live_trading"


def test_middleware_gates_the_broker_api_for_a_live_kind() -> None:
    """`/broker?kind=qmt` (order placement API) must be refused as live trading."""
    from starlette.requests import Request

    from quantide.web.middleware_feature import _request_feature_key

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/broker/buy",
        "query_string": b"kind=qmt&id=gateway",
        "headers": [],
        "session": {},
    }
    assert _request_feature_key(Request(scope)) == "live_trading"

    paper_scope = {**scope, "query_string": b"kind=sim&id=sim_1"}
    assert _request_feature_key(Request(paper_scope)) is None


def test_no_cli_live_deploy_command_exists() -> None:
    """CLI exposes no deploy entry at all, so it cannot bypass the edition gate."""
    for argv in (["strategy", "deploy"], ["deploy", "live"], ["live"]):
        with pytest.raises(SystemExit):
            cli_mod.main(argv)


def test_no_ai_tool_can_deploy() -> None:
    """The AI tool whitelists contain no deploy handler and refuse unknown names."""
    from quantide.service import (
        ai_factor_tools,
        ai_provider_tools,
        ai_strategy_tools,
    )
    from quantide.service.ai_tool_support import execute_whitelisted

    for module in (ai_factor_tools, ai_provider_tools, ai_strategy_tools):
        names = set(module.TOOL_HANDLERS)
        assert not any("deploy" in name or "live" in name for name in names), names
        refusal = execute_whitelisted(module.TOOL_HANDLERS, set(), "deploy_to_live", {})
        assert refusal["code"] == "unknown_tool"
        assert refusal["ok"] is False


@pytest.mark.parametrize("mode", ["live", "Live", "live "])
def test_runtime_bootstrap_coerces_live_modes_to_paper(mode: str) -> None:
    """The runtime context must not stay in live mode in CE, whatever the spelling."""
    from quantide.core.runtime.modes import RuntimeBootstrap

    bootstrap = RuntimeBootstrap(mode=mode)  # type: ignore[arg-type]

    assert bootstrap._mode == "paper"


def test_runtime_bootstrap_registers_no_live_broker_in_ce() -> None:
    """Even with a configured gateway, CE must not register a QMT broker at all."""
    from quantide.core.runtime.adapter_registry import AdapterRegistry
    from quantide.core.runtime.modes import RuntimeBootstrap

    class _RecordingRegistry:
        def __init__(self) -> None:
            self.registered: list[object] = []

        def register(self, kind: object, portfolio_id: str, broker: object) -> None:
            self.registered.append((kind, portfolio_id, broker))

    bootstrap = RuntimeBootstrap(mode="paper")
    registry = _RecordingRegistry()
    bootstrap._registry_ref = registry  # type: ignore[assignment]
    bootstrap._register_gateway_broker_adapter(AdapterRegistry(), None)

    assert registry.registered == []


def test_private_edition_still_starts_live_runtimes(monkeypatch, manager) -> None:
    """The CE gate must not block a pro edition; normalisation only canonicalises the mode."""
    monkeypatch.setattr("quantide.config.features.get_runtime_edition", lambda: "millionaire-pro")
    started = MagicMock(return_value="started")
    manager._start_verified_runtime = started

    manager._start_strategy_runtime(
        mode=" Live ",
        strategy_name="DualMAStrategy",
        config={},
        broker=MagicMock(),
        portfolio_id="gateway",
        source_backtest_portfolio_id="bt-1",
        account_kind="qmt",
        interval="1d",
        market_data=None,
    )

    assert started.call_args.kwargs["mode"] == "live"


def test_ce_message_is_the_stable_user_facing_text() -> None:
    """All entry points must surface the same auditable refusal message."""
    assert LIVE_TRADING_UNAVAILABLE_MESSAGE == "CE edition 暂不支持实盘交易"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("live", True),
        ("LIVE", True),
        (" Live ", True),
        ("paper", False),
        ("backtest", False),
        ("", False),
        (None, False),
    ],
)
def test_is_live_mode_normalises_case_and_whitespace(mode: object, expected: bool) -> None:
    """Persisted mode text is user-editable, so the gate must normalise it."""
    from quantide.config.features import is_live_mode

    assert is_live_mode(mode) is expected
