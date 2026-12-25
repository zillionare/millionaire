"""Regressions from the closing-session acceptance run."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from quantide.providers import workshop
from quantide.service import maintenance
from quantide.service.ai_assistant import AIAssistantConfig
from quantide.service.ai_chat_client import AIChatClient, AIClientError
from quantide.service.data_backfill import BackfillWindow
from quantide.service.paper_support import affordable_lot
from quantide.service.shadow_daily import DailyReplay
from quantide.service.strategy_tracking import TrackingStore
from tests.unit.quantide.service.test_quote_workshop import SAMPLE, SYMBOLS, _time


def test_reopen_mixed_batch_keeps_fresh_symbols_only():
    fresh = dict(SAMPLE, ts=_time(13, 0).isoformat())
    late = dict(fresh, asset=SYMBOLS[1], ts=_time(12, 59).replace(second=52).isoformat())

    def read(now, live=True):
        return workshop.read_batch(
            lambda _: [fresh, late], dict, SYMBOLS[:2], live=live, received=now
        )

    assert [r["asset"] for r in read(_time(13, 0))] == [SYMBOLS[0]]
    with pytest.raises(workshop.QuoteError, match="交易时段"):
        read(_time(13, 1))
    with pytest.raises(workshop.QuoteError, match="交易时段"):
        read(_time(13, 0), live=False)
    late["ts"] = _time(12, 55).isoformat()
    with pytest.raises(workshop.QuoteError, match="交易时段"):
        read(_time(13, 0))


def test_only_connection_establishment_retries(monkeypatch):
    client = AIChatClient(AIAssistantConfig(base_url="https://model.invalid"))
    post = Mock(side_effect=[httpx.ConnectError("down"), httpx.ConnectTimeout("late"), "ok"])
    monkeypatch.setattr(client, "_post", post)
    stop = Mock(is_set=lambda: False)
    stop.wait.return_value = False
    assert client._connect("url", {}, {}, stop) == "ok"
    assert post.call_count == 3
    assert [c.args[0] for c in stop.wait.call_args_list] == [1, 4]
    post.side_effect = httpx.ReadTimeout("accepted")
    with pytest.raises(httpx.ReadTimeout):
        client._connect("url", {}, {}, stop)
    assert post.call_count == 4
    post.side_effect = httpx.ConnectError("down")
    stop.wait.return_value = True
    with pytest.raises(AIClientError, match="取消"):
        client._connect("url", {}, {}, stop)
    assert post.call_count == 5


def test_minute_gets_a_turn_while_daily_history_is_long(monkeypatch):
    from quantide.service import data_backfill

    day = dt.date(2026, 12, 24)

    def window(phase):
        return BackfillWindow(
            day, day, phase, ("minute_bars" if phase == "minute" else "daily_bars",)
        )

    monkeypatch.setattr(maintenance, "trading_sessions", lambda *_: [day])
    monkeypatch.setattr(maintenance, "_current_dataset_dates", lambda: {})
    monkeypatch.setattr(maintenance, "_field_upgrade_windows", lambda *_: ())
    monkeypatch.setattr(maintenance, "_asset_gap_windows", lambda *_: (window("gap_retry"),))
    monkeypatch.setattr(maintenance, "_minute_stage_windows", lambda *_: (window("minute"),))
    backlog = (window("tail"),) + (window("historical"),) * 80
    monkeypatch.setattr(data_backfill, "plan_backfill", lambda *_, **kw: backlog)
    plan = maintenance._backfill_windows(day, day)
    seen = []
    monkeypatch.setattr(maintenance, "_run_backfill_window", lambda w: seen.append(w.phase) or "ok")
    maintenance._run_backfill_windows(list(plan))
    assert seen[0] == "tail"
    assert seen.count("minute") == 1
    assert "historical" in seen
    assert len(seen) == maintenance.MAX_BACKFILL_WINDOWS_PER_RUN


def test_open_basis_survives_restart_and_cannot_be_overwritten(tmp_path):
    store = TrackingStore(tmp_path / "shadow.db")
    day = dt.date(2026, 12, 25)
    state = dict(cash=1000000, positions=[])
    store.save_open_basis("r", day, state)
    store.save_open_basis("r", day, dict(cash=12000, positions=[]))
    other = TrackingStore(store.path)
    assert other.open_basis("r", day) == state
    assert other.open_basis("r", day + dt.timedelta(days=1)) is None
    assert DailyReplay(SimpleNamespace(runtime_id="r"), day, other).opening_state() == state
    assert affordable_lot(1000, 10, lambda _: 5) == 0
    assert affordable_lot(1005, 10, lambda _: 5) == 100


def test_historical_minute_backfill_yields_to_evening_sync(monkeypatch):
    from quantide.data.models.calendar import calendar
    from quantide.service.minute_backfill import _daily_cutoff

    monkeypatch.setattr(calendar, "is_trade_day", lambda day: True)
    history = SimpleNamespace(origin="minute30_maintenance")
    before = _time(17, 12)
    assert _daily_cutoff(history, before) == _time(17, 30)
    assert _daily_cutoff(history, _time(17, 35)) is None
    assert _daily_cutoff(SimpleNamespace(origin=""), before) is None


@pytest.mark.parametrize("recovered", [False, True])
def test_baostock_network_login_retry_preserves_budget(tmp_path, monkeypatch, recovered):
    import baostock

    from quantide.data.fetchers import baostock_minute as source

    monkeypatch.setattr(source, "get_app_config_dir", lambda: tmp_path)
    fetcher = source.BaostockMinuteFetcher()
    failure = SimpleNamespace(error_code="10002007", error_msg="网络接收错误。")
    success = SimpleNamespace(error_code="0", error_msg="")
    login = Mock(side_effect=[failure, failure, success if recovered else failure])
    monkeypatch.setattr(baostock, "login", login)
    monkeypatch.setattr(source, "time", SimpleNamespace(sleep=Mock()))
    if recovered:
        fetcher._ensure_login()
        assert fetcher._logged_in
    else:
        with pytest.raises(source.BaostockThrottledError, match="10002007"):
            fetcher._ensure_login()
    assert login.call_count == 3
    assert fetcher.requests_today == 0


def test_baostock_blacklist_never_retries(tmp_path, monkeypatch):
    import baostock

    from quantide.data.fetchers import baostock_minute as source

    monkeypatch.setattr(source, "get_app_config_dir", lambda: tmp_path)
    fetcher = source.BaostockMinuteFetcher()
    login = Mock(return_value=SimpleNamespace(error_code="10001011", error_msg="黑名单"))
    monkeypatch.setattr(baostock, "login", login)
    with pytest.raises(source.BaostockThrottledError, match="冻结"):
        fetcher._ensure_login()
    assert login.call_count == 1
    assert fetcher._budget.status()["blocked_until"]


def test_offline_minute_source_does_not_block_daily_history(monkeypatch):
    day = dt.date(2026, 12, 24)
    minute = BackfillWindow(day, day, "minute", ("minute_bars",))
    daily = BackfillWindow(day, day, "historical", ("daily_bars",))
    failure = "transient: BaoStock 登录失败"
    run = Mock(side_effect=[failure, "ok"])
    monkeypatch.setattr(maintenance, "_run_backfill_window", run)
    assert maintenance._run_backfill_windows([minute, daily, minute]) == (1, 0, failure)
    assert run.call_count == 2
    monkeypatch.setattr(maintenance, "market_now", lambda: _time(17, 30))
    result = maintenance._run_backfill_windows([daily], deadline=_time(17, 25))
    assert result[0] == 0 and result[-1].startswith("daily_due")
    assert run.call_count == 2
