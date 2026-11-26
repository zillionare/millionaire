"""One slippage resolver feeds every execution path, and the contract records n.

Slippage used to be read by six independent helpers with different defaults
(0.0 vs 0.001) and legacy-key handling.  The runner, the ablation contract, the
shadow broker, paper creation and paper restart must all agree on one value, and
the contract must record the resolved decision lead ``n`` (D-47), where
``auction_close`` and ``close`` are now the same plan.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from quantide.core.enums import BrokerKind
from quantide.service.backtest_options import resolve_slippage
from quantide.service.research_backtest import _contract_conflicts, _effective_contract
from quantide.service.runtime_state import _restore_paper_fees
from quantide.service.shadow_broker import ShadowBroker

CONFIGS = [
    ({}, 0.001),
    ({"slippage": 0.004}, 0.004),
    ({"slippage_pct": 0.003}, 0.003),
    ({"auction_epsilon": 0.002}, 0.002),
    ({"slippage": "bad", "slippage_pct": 0.005}, 0.005),
]


@pytest.mark.parametrize(("config", "expected"), CONFIGS)
def test_slippage_is_identical_across_execution_paths(config, expected) -> None:
    value = resolve_slippage(config)
    assert value == pytest.approx(expected)

    # Ablation contract
    assert _effective_contract(config)["slippage"] == pytest.approx(value)

    # Shadow / dry-run broker
    shadow = ShadowBroker(
        portfolio_id="p",
        principal=1000.0,
        config=config,
        trade_date=dt.date(2024, 1, 2),
    )
    assert shadow._slippage == pytest.approx(value)

    # Paper restart restores the same fee snapshot
    captured: dict[str, object] = {}

    def apply_fee_config(**kwargs):
        captured.update(kwargs)

    broker = SimpleNamespace(port=SimpleNamespace(apply_fee_config=apply_fee_config))
    _restore_paper_fees(BrokerKind.SIMULATION.value, broker, {"config": config})
    assert captured["slippage"] == pytest.approx(value)


def test_contract_records_the_fill_variant_not_just_the_coarse_mode() -> None:
    auction = _effective_contract({"fill_timing": "auction_close"})
    close = _effective_contract({"fill_timing": "close"})
    next_open = _effective_contract({"fill_mode": "next_open"})

    assert auction["fill_mode"] == close["fill_mode"] == "cheat_on_close"
    # D-47: auction_close and close are the same plan.
    assert auction["fill_variant"] == close["fill_variant"] == "cheat_on_close"
    assert auction["decision_lead_minutes"] == close["decision_lead_minutes"] == 3
    assert next_open["fill_variant"] == "next_open"


def test_changing_the_lead_minutes_changes_the_contract() -> None:
    """D-47: n is part of the ablation contract, so a change is a conflict."""
    base = _effective_contract({"fill_mode": "cheat_on_close"})
    moved = _effective_contract(
        {"fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 5}
    )

    assert base["decision_lead_minutes"] == 3
    assert moved["decision_lead_minutes"] == 5
    assert "decision_lead_minutes" in _contract_conflicts(base, moved)


def test_auction_close_and_close_are_no_longer_a_contract_conflict() -> None:
    auction = _effective_contract({"fill_timing": "auction_close"})
    close = _effective_contract({"fill_timing": "close"})

    assert _contract_conflicts(auction, close) == []
