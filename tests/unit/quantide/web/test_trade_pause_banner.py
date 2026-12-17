"""Trade page: paused paper accounts show a plain-language banner and actions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fasthtml.common import to_xml

from quantide.core.enums import BrokerKind
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.pages import trade_main as tm
from quantide.web.services import paper_pause as pp

FORBIDDEN = ("指纹", "门禁", "快照", "fingerprint", "source_hash", "风洞")


def _info(kind: str) -> dict:
    if kind == "builtin_upgrade":
        return {
            "runtime_id": "paper:p1:s1",
            "status": "blocked",
            "strategy_name": "DualMAStrategy",
            "scope": "gate",
            "kind": kind,
            "reason": pp.BUILTIN_UPGRADE_REASON,
            "action": "restart",
        }
    if kind == "verification_required":
        return {
            "runtime_id": "paper:p1:s1",
            "status": "blocked",
            "strategy_name": "MyStrategy",
            "scope": "gate",
            "kind": kind,
            "reason": pp.VERIFICATION_REQUIRED_REASON,
            "action": "verify",
        }
    return {
        "runtime_id": "paper:p1:s1",
        "status": "blocked",
        "strategy_name": "DualMAStrategy",
        "scope": "account",
        "kind": "other",
        "reason": "账户触发风控：回撤超过限制",
        "action": None,
    }


def _registry_with(status: bool = True):
    registry = MagicMock()
    registry.list_by_kind.return_value = [{"id": "p1", "name": "我的仿真", "status": status}]
    return registry


def _render_accounts(monkeypatch, pause):
    monkeypatch.setattr(tm, "supports_live_trading", lambda: False)
    monkeypatch.setattr(tm, "_account_pause", lambda account: pause)
    accounts = tm._get_all_accounts(_registry_with())
    return to_xml(tm.SelectAccountView(accounts)), accounts


@pytest.mark.parametrize(
    ("kind", "expected_reason", "expected_button"),
    [
        ("builtin_upgrade", "已经过官方验证，升级后无需再做策略验证", "重新启动"),
        ("verification_required", "需要重新做一次策略验证后才能继续", "去验证"),
        ("other", "回撤超过限制", None),
    ],
)
def test_trade_page_shows_paused_badge_and_banner(
    monkeypatch, kind, expected_reason, expected_button
) -> None:
    info = _info(kind)
    html, accounts = _render_accounts(monkeypatch, info)
    assert accounts[0]["pause"] == info
    assert "已暂停" in html
    assert "在线" not in html
    banner = to_xml(tm.paper_pause_banner(info))
    assert "不会产生新的交易" in banner
    assert expected_reason in banner
    if expected_button:
        assert expected_button in banner
        assert 'cls="q-btn q-btn--sm q-btn--ghost"' in banner or "q-btn q-btn--sm q-btn--ghost" in banner
    else:
        assert "<button" not in banner
        assert "<a" not in banner
        assert "去验证" not in banner and "重新启动" not in banner


def test_verify_button_links_to_strategy_verification_entry(monkeypatch) -> None:
    banner = to_xml(tm.paper_pause_banner(_info("verification_required")))
    assert "去验证" in banner
    assert "/strategy/?verify=MyStrategy" in banner


def test_builtin_upgrade_banner_uses_restart_form() -> None:
    banner = to_xml(tm.paper_pause_banner(_info("builtin_upgrade")))
    assert "重新启动" in banner
    assert "/trade/restart-runtime" in banner
    assert "paper:p1:s1" in banner
    assert "不需要重新做回测" not in banner


def test_running_account_keeps_online_badge(monkeypatch) -> None:
    html, accounts = _render_accounts(monkeypatch, None)
    assert accounts[0]["pause"] is None
    assert "在线" in html
    assert "已暂停" not in html


def test_live_account_is_never_marked_paused(monkeypatch) -> None:
    monkeypatch.setattr(pp, "paper_pause_info", lambda _pid: pytest.fail("live must not pause"))
    assert tm._account_pause({"id": "live", "kind": "qmt", "is_live": True}) is None


def test_account_content_renders_banner_at_top(monkeypatch) -> None:
    monkeypatch.setattr(tm, "_account_signal_context", lambda _pid: ("1d", None))
    monkeypatch.setattr(tm, "AssetInfoBar", lambda **kw: SimpleNamespace())
    monkeypatch.setattr(tm, "LightningTradePanel", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(tm, "PositionsOrdersTabs", lambda *a, **k: SimpleNamespace())
    from fasthtml.common import Div

    monkeypatch.setattr(tm, "paper_pause_banner", lambda info: Div("BANNER", id="b"))
    html = to_xml(
        Div(
            tm._trade_account_content(
                {"name": "我的仿真", "label": "仿真", "id": "p1", "kind": "sim", "is_live": False,
                 "status": True, "pause": _info("builtin_upgrade")},
                "p1",
                "sim",
                {"total": 1.0, "cash": 1.0, "market_value": 0.0, "principal": 1.0},
                [],
                [],
                "positions",
            )
        )
    )
    assert "BANNER" in html


def test_pause_banner_texts_avoid_jargon() -> None:
    for kind in ("builtin_upgrade", "verification_required", "other"):
        text = to_xml(tm.paper_pause_banner(_info(kind)))
        for word in FORBIDDEN:
            assert word not in text, f"{word!r} leaked: {text}"
    for constant in (
        pp.BUILTIN_UPGRADE_REASON,
        pp.VERIFICATION_REQUIRED_REASON,
        pp.STOPPED_REASON,
    ):
        for word in FORBIDDEN:
            assert word not in constant


def test_paper_pause_info_classifies_builtin_upgrade_from_gate(monkeypatch) -> None:
    monkeypatch.setattr(
        strategy_runtime_manager,
        "list_runtime_rows",
        lambda: [
            {
                "runtime_id": "paper:p1:s1",
                "mode": "paper",
                "portfolio_id": "p1",
                "strategy_name": "DualMAStrategy",
                "status": "blocked",
                "blocked_scope": "gate",
                "alert_text": "旧文案可能包含技术词",
            }
        ],
    )
    monkeypatch.setattr(
        strategy_runtime_manager,
        "_runtime_specs",
        {
            "paper:p1:s1": {
                "runtime_id": "paper:p1:s1",
                "block_scope": "gate",
                "block_reason": "旧文案可能包含技术词",
                "config": {"fill_mode": "next_open"},
            }
        },
        raising=False,
    )
    monkeypatch.setattr(
        pp, "_gate_pause_kind", lambda _name, _cfg: "builtin_upgrade"
    )
    info = pp.paper_pause_info("p1")
    assert info is not None and info["kind"] == "builtin_upgrade"
    assert info["action"] == "restart"
    assert "旧文案" not in info["reason"]


def test_paper_pause_info_ignores_idle_account_row(monkeypatch) -> None:
    monkeypatch.setattr(
        strategy_runtime_manager,
        "list_runtime_rows",
        lambda: [
            {
                "runtime_id": "paper:p1",
                "mode": "paper",
                "portfolio_id": "p1",
                "strategy_name": "",
                "strategy_id": "",
                "status": "idle",
            },
            {
                "runtime_id": "paper:p1:s1",
                "mode": "paper",
                "portfolio_id": "p1",
                "strategy_name": "MyStrategy",
                "strategy_id": "s1",
                "status": "blocked",
                "blocked_scope": "gate",
            },
        ],
    )
    monkeypatch.setattr(
        strategy_runtime_manager,
        "_runtime_specs",
        {"paper:p1:s1": {"block_scope": "gate", "block_reason": "x", "config": {}}},
        raising=False,
    )
    monkeypatch.setattr(pp, "_gate_pause_kind", lambda _n, _c: "verification_required")
    info = pp.paper_pause_info("p1")
    assert info is not None and info["runtime_id"] == "paper:p1:s1"
    assert info["action"] == "verify"


def test_paper_pause_info_none_for_running_account(monkeypatch) -> None:
    monkeypatch.setattr(
        strategy_runtime_manager,
        "list_runtime_rows",
        lambda: [{"runtime_id": "paper:p1:s1", "mode": "paper", "portfolio_id": "p1", "status": "running"}],
    )
    assert pp.paper_pause_info("p1") is None


def test_restart_paused_runtime_route_calls_manager(monkeypatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(
        strategy_runtime_manager,
        "start_strategy_runtime",
        lambda runtime_id: called.append(runtime_id),
    )
    req = SimpleNamespace(scope={})
    req.form = AsyncMock(return_value={"runtime_id": "paper:p1:s1"})
    response = asyncio.run(tm.restart_paused_runtime(req))
    assert called == ["paper:p1:s1"]
    assert response.status_code == 303
    assert response.headers["location"] == "/trade"
