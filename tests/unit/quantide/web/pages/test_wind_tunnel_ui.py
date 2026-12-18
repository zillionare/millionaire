"""Web rendering contracts for five-state wind-tunnel badges."""

from __future__ import annotations

from fasthtml.common import Div

from quantide.factors.metadata import FACTOR_METADATA
from quantide.service.factor_audit import WindTunnelBadgeView
from quantide.service.factor_tracking import TrackingView, default_profile


def _view(
    status: str,
    *,
    target_id: str = "bias_5",
    kind: str = "factor",
    message: str = "",
) -> WindTunnelBadgeView:
    return WindTunnelBadgeView(
        target_kind=kind,  # type: ignore[arg-type]
        target_id=target_id,
        badge_status=status,  # type: ignore[arg-type]
        run_id="run-1",
        checked_at="2026-01-01T15:00:00",
        source_hash="source",
        recorded_source_hash="source",
        data_hash="data",
        recorded_data_hash="data",
        config_hash="config",
        recorded_config_hash="config",
        check_items=({"id": "future", "required": True, "status": status, "message": message},),
        first_difference_summary="2025-01-01 · 000001.SZ：期望 1，实际 2",
        message=message,
    )


def test_badge_renders_all_five_states() -> None:
    from quantide.web.pages.wind_tunnel_ui import wind_tunnel_badge, wind_tunnel_card

    for status, text in zip(
        ("PASS", "FAIL", "INCONCLUSIVE", "STALE", "UNVERIFIED"),
        ("通过", "未通过", "证据不足", "已过期", "未检验"),
        strict=True,
    ):
        html = str(Div(wind_tunnel_badge(_view(status))))
        assert f">{text}</span>" in html
        assert status not in html
        card = str(Div(wind_tunnel_card(_view(status), run_url="/run", export_url="/export")))
        assert "风洞体检详情" in card
        assert "source" in card


def test_backtest_without_external_factors_omits_audit_card(monkeypatch) -> None:
    from quantide.web.pages import strategy_report_views

    monkeypatch.setattr(strategy_report_views, "backtest_factor_ids", lambda _: [])
    assert strategy_report_views._report_factor_evidence("dual-ma") is None

    monkeypatch.setattr(strategy_report_views, "backtest_factor_ids", lambda _: ["external"])
    monkeypatch.setattr(
        strategy_report_views, "backtest_wind_tunnel_badge", lambda _: _view("PASS")
    )
    text = str(Div(strategy_report_views._report_factor_evidence("with-factor")))
    assert "外部因子风洞证据" in text
    assert "通过" in text


def test_backtest_report_shows_the_strategy_gate_without_blocking(monkeypatch) -> None:
    """The report shows the gate verdict next to the backtest; the backtest still renders."""
    from types import SimpleNamespace

    from quantide.data.datasets.wind_tunnel import Status
    from quantide.web.pages import strategy_report_views

    run = SimpleNamespace(
        strategy_name="RuleRotationStrategy",
        config={},
        preset_id=None,
        start_date="2024-01-01",
        end_date="2024-12-31",
    )
    monkeypatch.setattr(
        strategy_report_views.strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda _pid: run,
    )
    monkeypatch.setattr("quantide.service.factor_presets.resolve_strategy", lambda _name: object())
    monkeypatch.setattr(
        "quantide.service.strategy_gate.deploy_gate_verdict",
        lambda *_a, **_k: SimpleNamespace(
            badge=Status.UNVERIFIED, reason="该策略、预设与区间尚未在本地行情上通过风洞"
        ),
    )
    html = str(Div(strategy_report_views._report_strategy_gate("bt-gate")))
    assert "策略验证与仿真" in html
    assert "暂不能转入仿真" in html
    assert 'data-status="UNVERIFIED"' in html
    assert "尚未在本地行情上通过风洞" in html


def test_backtest_report_gate_degrades_to_unverified_on_errors(monkeypatch) -> None:
    from quantide.web.pages import strategy_report_views

    def explode(_pid: str) -> None:
        raise RuntimeError("no runtime")

    monkeypatch.setattr(
        strategy_report_views.strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        explode,
    )
    html = str(Div(strategy_report_views._report_strategy_gate("bt-gate")))
    assert 'data-status="UNVERIFIED"' in html
    assert "无法核对策略验证结果" in html


def test_backtest_report_gate_links_to_list_and_shows_job_states(monkeypatch) -> None:
    from types import SimpleNamespace

    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service.strategy_gate_jobs import GateCheckJob
    from quantide.web.pages import strategy_report_views

    run = SimpleNamespace(
        strategy_name="DualMAStrategy",
        config={"fill_mode": "next_open"},
        preset_id=None,
        start_date="2024-06-03",
        end_date="2024-08-30",
        initial_cash=500_000.0,
        status="finished",
    )
    monkeypatch.setattr(
        strategy_report_views.strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda _pid: run,
    )
    monkeypatch.setattr("quantide.service.factor_presets.resolve_strategy", lambda _name: object())
    monkeypatch.setattr(
        "quantide.service.strategy_gate.deploy_gate_verdict",
        lambda *_a, **_k: SimpleNamespace(badge=Status.UNVERIFIED, reason="尚未通过风洞"),
    )

    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: None)
    from quantide.service.strategy_qualification import QualificationVerdict

    monkeypatch.setattr(
        "quantide.service.strategy_qualification.qualification_for",
        lambda *_a, **_k: QualificationVerdict("DualMAStrategy", "UNVERIFIED", False, "none", "fp"),
    )
    idle_html = str(Div(strategy_report_views._report_strategy_gate("bt-ui")))
    assert "/gate/check" not in idle_html
    assert 'href="/strategy/?verify=DualMAStrategy&amp;verify_run=bt-ui#qualification-DualMAStrategy"' in idle_html
    assert "every 1s" not in idle_html

    running_job = GateCheckJob(
        job_id="j1",
        scope_key="s1",
        portfolio_id="bt-ui",
        status="running",
        message="正在本地重放",
    )
    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: running_job)
    running_html = str(Div(strategy_report_views._report_strategy_gate("bt-ui")))
    assert 'hx-get="/strategy/backtest/bt-ui/gate/status"' in running_html
    assert 'hx-trigger="every 1s"' in running_html
    assert "正在本地重放" in running_html
    assert "/gate/check" not in running_html

    failed_job = GateCheckJob(
        job_id="j2",
        scope_key="s1",
        portfolio_id="bt-ui",
        status="failed",
        message="重检失败",
        error="本地行情不完整",
    )
    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: failed_job)
    failed_html = str(Div(strategy_report_views._report_strategy_gate("bt-ui")))
    assert "本地行情不完整" in failed_html
    assert "every 1s" not in failed_html


def test_backtest_report_gate_polls_while_running_without_scanning_and_stops_on_terminal(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from starlette.requests import Request

    from quantide.data.datasets.wind_tunnel import Status
    from quantide.web.auth.manager import AuthManager
    from quantide.web.pages import strategy_report_views

    # The request below carries no session.  Auth offers no action for this
    # check even when an earlier module-scoped app left its (closed) singleton.
    monkeypatch.setattr(AuthManager, "get_instance", staticmethod(lambda: None))
    badge_calls = 0
    run = SimpleNamespace(
        strategy_name="DualMAStrategy",
        config={"fill_mode": "next_open"},
        preset_id=None,
        start_date="2024-06-03",
        end_date="2024-08-30",
        initial_cash=500_000.0,
        status="running",
        error="",
    )
    monkeypatch.setattr(
        strategy_report_views.strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda _pid: run,
    )
    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: None)
    monkeypatch.setattr("quantide.service.factor_presets.resolve_strategy", lambda _name: object())

    def _fake_badge(*_a, **_k):
        nonlocal badge_calls
        badge_calls += 1
        return SimpleNamespace(badge=Status.UNVERIFIED, reason="尚未在本地行情上通过风洞")

    monkeypatch.setattr("quantide.service.strategy_gate.deploy_gate_verdict", _fake_badge)

    req = Request({"type": "http", "method": "GET", "path": "/gate/status", "query_string": b""})

    # While running: polls every 1s, no action, zero market/fingerprint scan.
    running_html = str(Div(strategy_report_views._report_strategy_gate("bt-poll")))
    assert 'hx-get="/strategy/backtest/bt-poll/gate/status"' in running_html
    assert 'hx-trigger="every 1s"' in running_html
    assert "回测进行中" in running_html
    assert "/gate/check" not in running_html
    assert badge_calls == 0

    # Once finished: /gate/status links back to the list and stops polling.
    run.status = "finished"
    finished_html = str(Div(strategy_report_views.backtest_gate_status(req, "bt-poll")))
    assert "验证本次回测组合" not in finished_html
    assert "every 1s" not in finished_html
    assert badge_calls == 1

    # Failed backtest stops polling, offers no action, shows error, skips market scan.
    run.status = "failed"
    run.error = "missing bars"
    failed_html = str(Div(strategy_report_views.backtest_gate_status(req, "bt-poll")))
    assert "请重新运行回测" in failed_html
    assert "missing bars" in failed_html
    assert "回测失败，暂不能转入仿真" in failed_html
    assert "UNVERIFIED ·" not in failed_html
    assert "/gate/check" not in failed_html
    assert "every 1s" not in failed_html
    assert badge_calls == 1


def test_factor_overview_marks_failed_factor_as_risk_block() -> None:
    from quantide.web.pages import factors_overview

    assert factors_overview.factor_wind_tunnel_badge is not None
    original = factors_overview.factor_wind_tunnel_badge
    factors_overview.factor_wind_tunnel_badge = lambda factor_id: _view("FAIL", target_id=factor_id)
    try:
        view = TrackingView(
            profile=default_profile("bias_5"),
            current=None,
            last_attempt=None,
            status="pending",
        )
        html = str(factors_overview.overview_row(FACTOR_METADATA["bias_5"], view))
    finally:
        factors_overview.factor_wind_tunnel_badge = original

    assert "风洞 FAIL" in html
    assert "默认阻断新建回测" in html


def test_backtest_wizard_disables_failed_factor_checkbox() -> None:
    from quantide.web.components import factor_picker as picker_mod
    from quantide.web.pages import strategy_backtest_views

    original = picker_mod.factor_wind_tunnel_badges
    picker_mod.factor_wind_tunnel_badges = lambda factor_ids: {
        factor_id: _view("FAIL" if factor_id == "bias_5" else "PASS", target_id=factor_id)
        for factor_id in factor_ids
    }
    try:
        html = str(strategy_backtest_views._build_feature_selection_panel())
    finally:
        picker_mod.factor_wind_tunnel_badges = original

    assert "风洞未通过，已阻断" in html
    assert "disabled" in html


def test_gate_status_polling_skips_market_scan_when_job_is_running_or_completed(
    monkeypatch,
) -> None:
    """R-18: polling /gate/status while job runs or completed must not rescan the market."""
    import json
    from types import SimpleNamespace

    from starlette.requests import Request

    from quantide.service.strategy_gate_jobs import GateCheckJob
    from quantide.web.auth.manager import AuthManager
    from quantide.web.pages import strategy_report_views

    monkeypatch.setattr(AuthManager, "get_instance", staticmethod(lambda: None))
    run = SimpleNamespace(
        strategy_name="DualMAStrategy",
        config={"fill_mode": "next_open"},
        preset_id=None,
        start_date="2024-06-03",
        end_date="2024-08-30",
        initial_cash=500_000.0,
        status="finished",
        error="",
    )
    monkeypatch.setattr(
        strategy_report_views.strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda _pid: run,
    )
    badge_calls = 0

    def _forbidden_scan(*_a, **_k):
        nonlocal badge_calls
        badge_calls += 1
        raise AssertionError("polling must not rescan whole market")

    monkeypatch.setattr("quantide.service.strategy_gate.deploy_gate_verdict", _forbidden_scan)

    active_job = GateCheckJob(
        job_id="j-active",
        scope_key="s-active",
        portfolio_id="bt-poll-r18",
        status="running",
        message="正在本地重放",
    )
    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: active_job)
    monkeypatch.setattr(
        "quantide.service.strategy_gate_jobs.get_backtest_gate_job", lambda _pid: active_job
    )

    json_req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/gate/status",
            "query_string": b"format=json",
            "headers": [],
        }
    )
    html_req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/gate/status",
            "query_string": b"",
            "headers": [],
        }
    )

    resp_active = strategy_report_views.backtest_gate_status(json_req, "bt-poll-r18")
    payload_active = json.loads(resp_active.body.decode("utf-8"))
    assert payload_active["badge"] == "UNVERIFIED"
    assert payload_active["job"]["status"] == "running"
    _ = str(Div(strategy_report_views.backtest_gate_status(html_req, "bt-poll-r18")))

    done_job = GateCheckJob(
        job_id="j-done",
        scope_key="s-done",
        portfolio_id="bt-poll-r18",
        status="completed",
        result_status="PASS",
        message="重检完成：PASS",
    )
    monkeypatch.setattr(strategy_report_views, "_current_gate_job", lambda _pid: done_job)
    monkeypatch.setattr(
        "quantide.service.strategy_gate_jobs.get_backtest_gate_job", lambda _pid: done_job
    )
    resp_done = strategy_report_views.backtest_gate_status(json_req, "bt-poll-r18")
    payload_done = json.loads(resp_done.body.decode("utf-8"))
    assert payload_done["badge"] == "PASS"
    assert payload_done["paper_eligible"] is True
    done_html = str(Div(strategy_report_views.backtest_gate_status(html_req, "bt-poll-r18")))
    assert "PASS" in done_html or "通过" in done_html
    assert badge_calls == 0


def test_verification_uses_one_action_and_explains_missing_backtest(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    import polars as pl
    from fasthtml.common import to_xml
    from starlette.requests import Request

    from quantide.data.sqlite import db
    from quantide.service.discovery import strategy_loader
    from quantide.service.strategy_qualification import QualificationVerdict
    from quantide.web.pages import qualification_ui as ui

    name = "LightGBM1DStrategy"
    cls = SimpleNamespace(DISPLAY_NAME="机器学习选股")

    verdict = QualificationVerdict(name, "STALE", False, "report", "default")
    monkeypatch.setattr(ui, "_qualification_for_class", lambda *_: verdict)
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {name: cls})
    monkeypatch.setattr(db, "get_portfolios_by_strategy", lambda _: pl.DataFrame())
    for status, label in (("STALE", "需重新验证"), ("FAIL", "验证未通过"), ("UNVERIFIED", "待验证")):
        verdict = replace(verdict, status=status)
        cell = to_xml(ui.qualification_cell(name, cls))
        assert cell.count("<button") == 1 and "<span" not in cell
        assert f">{label}</button>" in cell
    assert f'hx-get="/strategy/{name}/verification"' in cell
    assert 'class="q-btn q-btn--sm q-btn--ghost"' in cell and "underline" not in cell
    for status in ("RELEASE_QUALIFIED", "QUALIFIED", "UNRESOLVED"):
        verdict = replace(verdict, status=status)
        rendered = to_xml(ui.qualification_cell(name, cls))
        assert "<button" not in rendered and "hx-get" not in rendered
        assert f'data-status="{status}"' in rendered
    verdict = replace(verdict, status="STALE")
    req = Request({"type": "http", "method": "GET", "path": "/verification", "query_string": b""})
    modal = to_xml(ui.verification_dialog(req, name))
    assert "没有符合验证范围的已完成回测" in modal and "/gate/check" not in modal
    assert "运行回测" not in modal and "/backtest/modal" not in modal


def test_verification_dialog_separates_default_and_custom_runs(monkeypatch):
    from types import SimpleNamespace

    import polars as pl
    from fasthtml.common import to_xml
    from starlette.requests import Request

    from quantide.data.sqlite import db
    from quantide.service.discovery import strategy_loader
    from quantide.service.strategy_qualification import QualificationVerdict
    from quantide.service.strategy_runtime import strategy_runtime_manager
    from quantide.web.pages import qualification_ui as ui

    name = "Example"
    default = QualificationVerdict(name, "STALE", False, "report", "default")
    custom = QualificationVerdict(name, "FAIL", False, "report", "custom", external_factors=("x",))
    runs = {
        pid: SimpleNamespace(
            strategy_name=name, portfolio_id=pid, start_date="2025", end_date="2026",
            interval="1d", status="finished", config={"features": ["x"]} if pid == "b" else {},
        )
        for pid in ("a", "b")
    }
    history = pl.DataFrame({"portfolio_id": list(runs), "kind": ["bt", "bt"], "start": [1, 2]})
    monkeypatch.setattr(db, "get_portfolios_by_strategy", lambda _: history)
    monkeypatch.setattr(strategy_runtime_manager, "get_backtest_run_or_resolve", runs.get)
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {name: SimpleNamespace()})
    monkeypatch.setattr(ui, "_qualification_for_class", lambda _, cfg: custom if cfg else default)
    scope = {"type": "http", "method": "GET", "path": "/verification"}
    modal = to_xml(ui.verification_dialog(Request(dict(scope, query_string=b"")), name))
    assert "/a/gate/check" in modal and "/b/gate/check" not in modal
    req = Request(dict(scope, query_string=b"verify=Example&verify_run=b"))
    modal = to_xml(ui.verification_dialog(req, name))
    assert "/b/gate/check" in modal and "/a/gate/check" not in modal
    assert "自定义因子：x" in modal and "/backtest/modal" not in modal


def test_official_factor_badge_is_not_a_local_report_or_a_gate_override(monkeypatch):
    from dataclasses import replace

    from quantide.service import factor_audit
    from quantide.web.pages.wind_tunnel_ui import wind_tunnel_badge, wind_tunnel_card

    monkeypatch.setattr(factor_audit, "_load_records", lambda: {})
    for name in ("bias_5", "m30_limit_distance"):
        view = factor_audit.factor_wind_tunnel_badge(name)
        assert view.badge_status == "UNVERIFIED" and view.run_id is None
        assert "风洞 · 官方已验证" in str(Div(wind_tunnel_badge(view)))
        card = str(Div(wind_tunnel_card(view, run_url="/run", export_url="/export")))
        assert "固定样本" in card and "/export" not in card and "/run" not in card
        for state in ("FAIL", "STALE", "INCONCLUSIVE", "PASS"):
            local = replace(view, badge_status=state, run_id="local")
            badge = str(Div(wind_tunnel_badge(local, compact=False)))
            assert "本地风洞" in badge and "官方已验证" not in badge
        for custom in (replace(view, source_hash="other"), replace(view, target_id="custom")):
            assert "本地风洞 · 未检验" in str(Div(wind_tunnel_badge(custom, compact=False)))
