"""Offline provider contract, live-candidate lifecycle and full-day forward replay."""

import datetime as dt
import json
import threading
from unittest.mock import Mock

import httpx
import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.config.realtime_source import realtime_source
from quantide.providers import quote_plan as plans
from quantide.providers import quote_transport as http
from quantide.providers import workshop
from quantide.service import (
    ai_agent,
)
from quantide.service import (
    ai_quote_tools as tools,
)
from quantide.service import (
    quote_day as day,
)
from quantide.service import (
    quote_observation as obs,
)
from quantide.service.ai_studio_store import create_session, get_session
from quantide.service.ai_workbench import PROFILES
from tests.unit.quantide.service.test_ai_workbench import _config, _text_response, _tool_response

DATE = dt.date(2026, 6, 1)
SYMBOLS = [f"{i:06}.SZ" for i in (1, 2, 63, 333, 338)] + [
    f"{i}.SH" for i in (600000, 600009, 600016, 600028, 600030)
]
ID = "quote_test"
SAMPLE = {
    "asset": SYMBOLS[0],
    "ts": "2026-06-01T09:25:00",
    "price": 10,
    "open": 10,
    "high": 10,
    "low": 10,
    "volume": 100,
    "amount": 100,
    "prev_close": 10,
    "up_limit": 11,
    "down_limit": 9,
}
ENDPOINT = "https://quotes.example.org/market"
PLAN = {
    "source": "json",
    "rows_key": "data",
    "symbols_key": "symbols",
    "symbol_style": "suffix",
    "fields": {key: key for key in SAMPLE},
    "sample": SAMPLE,
    "volume": "lots",
    "amount": "thousand",
}
SOURCE = json.dumps(PLAN)


@pytest.fixture
def profile(tmp_path):
    previous = set_app_config_dir_override(tmp_path / "config")
    try:
        yield tmp_path / "config"
    finally:
        set_app_config_dir_override(previous)


def _time(hour, minute):
    return dt.datetime.combine(DATE, dt.time(hour, minute))


def _sample(stamp, symbol=SYMBOLS[0]):
    units = 100 + (stamp - _time(9, 25)).seconds // 60
    return dict(
        SAMPLE,
        asset=symbol,
        ts=stamp.isoformat(),
        volume=units,
        amount=units,
        high=10.3 if stamp >= _time(10, 0) else 10,
        low=9.9 if stamp >= _time(14, 0) else 10,
        price=10.1 if stamp == _time(15, 0) else 10,
    )


def _references():
    # Independent EOD numbers, not derived by reading the accumulated state.
    return {
        s: dict(
            date=DATE,
            asset=s,
            open=10,
            high=10.3,
            low=9.9,
            close=10.1,
            volume=435,
            amount=435,
            up_limit=11,
            down_limit=9,
        )
        for s in SYMBOLS
    }


def _replay(*, skip=lambda stamp: False):
    state = {"day": str(DATE), "symbols": SYMBOLS, "assets": {}, "misses": 0}
    for minute in range(336):
        stamp = _time(9, 25) + dt.timedelta(minutes=minute)
        if skip(stamp) or not workshop.polling_time(stamp) or stamp == _time(11, 31):
            continue
        source_time = _time(9, 25) if stamp < _time(9, 30) else stamp
        for symbol in SYMBOLS:
            day.accumulate(state, _sample(source_time, symbol), stamp)
    return state


def _draft():
    result = tools.execute_tool("write_quote_plan", {"plan": SOURCE, "provider_id": ID})
    assert result["smoke_check"]["passed"], result
    result = tools.execute_tool("check_quote_schema", {"provider_id": ID})
    assert result["status"] == "PASS", result
    return tools.draft_path(ID), result["fingerprint"]


@pytest.mark.parametrize(
    "symbols",
    [
        SYMBOLS[:-1],
        SYMBOLS[:-1] + [SYMBOLS[0].lower()],
        SYMBOLS[:-1] + ["920001.BJ"],
        [f"{600000 + i}.SH" for i in range(10)],
        [f"{i + 1:06}.SZ" for i in range(10)] + ["920001.BJ"],
        SYMBOLS + ["600666"],
        SYMBOLS + [f"{601000 + i}.SH" for i in range(91)],
    ],
)
def test_sampling_requires_ten_distinct_sh_sz_with_both_markets(symbols):
    with pytest.raises(ValueError):
        obs._symbols("，".join(symbols))
    state = {"symbols": symbols, "assets": {}, "differences": {"stale": 1}}
    assert day.reconcile(state, {})[0] == "INCONCLUSIVE"
    assert not state["differences"]


def test_observation_accepts_ten_or_more_with_optional_bj():
    assert obs._symbols("\n".join(SYMBOLS).lower()) == SYMBOLS
    extra = SYMBOLS + ["920001.BJ"]
    assert obs._symbols(",".join(extra + SYMBOLS)) == extra
    assert obs._symbols(",".join(day.DEFAULT_SYMBOLS)) == sorted(day.DEFAULT_SYMBOLS)


def test_legacy_small_sample_cannot_resume_or_activate(profile):
    path, digest = _draft()
    source = path.read_text()
    legacy = dict(
        fingerprint=digest,
        symbols=["000001.SZ", "600000.SH"],
        day=str(DATE),
        run_id="legacy",
        endpoint=ENDPOINT,
        identity=plans.binding(source, ENDPOINT),
    )
    controller = obs.Observation()
    for status, action in [("OBSERVING", "resume"), ("PASS", "activate")]:
        obs._save(path, dict(legacy, status=status))
        assert obs.report(path, source)["status"] == "INCONCLUSIVE"
        with pytest.raises(ValueError):
            controller.request(ID, digest, action, run_id="legacy")
    assert not realtime_source()


@pytest.mark.parametrize(
    "patch",
    [
        {"asset": "600000"},
        {"asset": "123456.NY"},
        {"price": float("inf")},
        {"price": False},
        {"prev_close": 0},
        {"low": 10.1},
        {"ts": "09:25:00"},
        {"ts": "2026-06-01T11:31:00"},
        {"ts": "2026-06-01T12:00:00"},
        {"ts": "2026-06-01T15:01:00"},
        {"volume": -1},
        {"amount": 100000},
        {"high": float("nan")},
    ],
)
def test_bad_schema_rejected(patch):
    with pytest.raises(workshop.QuoteError):
        workshop.snapshot({**SAMPLE, **patch})


def test_realtime_age_and_shanghai_timestamp():
    assert workshop.snapshot(dict(SAMPLE, ts="2026-06-01T01:25:00+00:00"), _time(9, 25)) == SAMPLE
    assert workshop.snapshot(SAMPLE, _time(9, 28)) == SAMPLE
    for now in [_time(9, 24), _time(9, 25) + dt.timedelta(days=1)]:
        with pytest.raises(workshop.QuoteError):
            workshop.snapshot(SAMPLE, now)


def test_realtime_source_does_not_need_daily_limit_fields():
    row = {key: value for key, value in SAMPLE.items() if key not in {"up_limit", "down_limit"}}
    assert workshop.snapshot(row, _time(9, 25))["price"] == 10.0


@pytest.mark.parametrize(("hour", "minute", "slot"), [(11, 30, 4), (15, 0, 8)])
def test_closing_minute_preserves_feed_time_without_creating_a_new_slot(hour, minute, slot):
    close = _time(hour, minute)
    state = _replay(skip=lambda stamp: stamp >= close)
    symbol = SYMBOLS[0]
    stamp = close.replace(second=59)
    row = dict(_sample(close), ts=stamp.isoformat())
    day.accumulate(state, row, close + dt.timedelta(minutes=1))
    evidence = state["assets"][symbol]
    assert evidence["last"]["ts"] == stamp.isoformat()
    assert evidence["slots"] == list(range(1, slot + 1))
    assert evidence["gap"] == 60
    if slot == 8:
        assert day.coverage_issue(evidence) == ""
    with pytest.raises(workshop.QuoteError, match="超前"):
        workshop.snapshot(row, close)
    with pytest.raises(workshop.QuoteError, match="延迟"):
        workshop.snapshot(row, stamp + dt.timedelta(seconds=151))


def test_auction_first_cumulative_endpoints_and_intraday_extremes():
    state = _replay()
    for evidence in state["assets"].values():
        assert evidence["count"] == 243
        assert evidence["gap"] == 60
        assert evidence["slots"] == list(range(1, 9))
        assert evidence["bar"] == dict(
            open=10, high=10.3, low=9.9, close=10.1, volume=435, amount=435
        )
    assert day.reconcile(state, _references())[0] == "PASS"
    assert day.reconcile(state, {})[0] == "WAITING"
    missing = _references()
    missing[SYMBOLS[0]]["up_limit"] = None
    assert day.reconcile(state, missing)[0] == "PASS"
    missing[SYMBOLS[0]]["price_status"] = "suspended"
    assert day.reconcile(state, missing)[0] == "INCONCLUSIVE"
    refs = _references()
    refs[SYMBOLS[0]]["amount"] = None
    assert day.reconcile(state, refs)[0] == "WAITING"
    for key in ("close", "volume", "amount", "high", "low", "open"):
        refs = _references()
        refs[SYMBOLS[1]][key] += 0.02
        status, message = day.reconcile(state, refs)
        assert status == "PASS" and "达到多数匹配" in message
        assert state["differences"] == {
            SYMBOLS[1]: {key: [_references()[SYMBOLS[1]][key], refs[SYMBOLS[1]][key]]}
        }
        assert SYMBOLS[1] in day.feedback_text(state) and key in day.feedback_text(state)
    assert day.reconcile(state, _references())[0] == "PASS"
    assert not state["differences"]


@pytest.mark.parametrize(
    "skip",
    [
        lambda t: t < _time(9, 30),
        lambda t: t == _time(15, 0),
        lambda t: _time(10, 20) < t < _time(10, 24),
    ],
)
def test_partial_day_cannot_pass_even_if_numbers_match(skip):
    assert day.reconcile(_replay(skip=skip), _references())[0] == "INCONCLUSIVE"


def test_missing_symbol_or_suspension_inconclusive():
    state = _replay()
    state["assets"].pop(SYMBOLS[1])
    assert day.reconcile(state, _references())[0] == "INCONCLUSIVE"


def test_extra_sample_cannot_be_silently_dropped_after_ten_match():
    state = _replay()
    state["symbols"] = [*SYMBOLS, "600036.SH"]
    assert day.reconcile(state, _references())[0] == "INCONCLUSIVE"
    assert set(state["unverified"]) == {"600036.SH"}
    refs = _references()
    refs["000001.SZ"]["amount"] += 0.0101
    assert day.reconcile(state, refs)[0] == "REVIEW"
    assert "1 只尚无法核实" in day.feedback_text(state)
    assert "600036.SH" not in day.feedback_text(state)


def test_monotonic_and_subscription_constraints():
    row = _sample(_time(9, 32))
    assert not workshop.advances(row, row)
    for other in [
        dict(row, amount=3),
        _sample(_time(9, 31)),
        dict(_sample(_time(9, 33)), volume=10),
        dict(_sample(_time(9, 33)), prev_close=9),
    ]:
        with pytest.raises(workshop.QuoteError):
            workshop.advances(row, other)
    for rows in [[row, row], [dict(row, asset="920001.BJ")]]:
        with pytest.raises(workshop.QuoteError):
            workshop.read_batch(lambda symbols, batch=rows: batch, lambda r: r, SYMBOLS)


def test_schema_never_invokes_fetch_and_rejects_invalid_mapping(profile):
    assert not tools.execute_tool("write_quote_plan", {"provider_id": "../escape", "plan": SOURCE})[
        "ok"
    ]
    for bad in [
        dict(PLAN, code="raise Exception()"),
        dict(PLAN, url=ENDPOINT),
        dict(PLAN, fields={**PLAN["fields"], "price": "open"}),
        dict(PLAN, volume="guess"),
    ]:
        result = tools.execute_tool(
            "write_quote_plan", {"provider_id": ID, "plan": json.dumps(bad)}
        )
        assert not result["ok"]
    assert not tools.execute_tool("enable_provider", {})["ok"]
    assert not tools.execute_tool("write_quote_plugin", {"code": "print('x')"})["ok"]
    assert not (profile / "extensions").exists()
    assert not list(profile.rglob("*.py"))
    tools.execute_tool(
        "write_quote_plan", {"provider_id": ID, "plan": json.dumps(dict(PLAN, volume="shares"))}
    )
    assert tools.execute_tool("check_quote_schema", {"provider_id": ID})["status"] == "FAIL"


def test_adapter_uses_mapped_units_and_subscriptions(monkeypatch):
    sample = dict(SAMPLE, asset="sz000001", ts="20260601092500", volume=10000, amount=100000)
    plan = dict(PLAN, sample=sample, symbol_style="prefix", volume="shares", amount="yuan")
    plans.verify(plan)
    get = Mock(return_value=json.dumps({"data": [sample]}).encode())
    monkeypatch.setattr(http, "_get", get)
    assert plans.Feed(plan, ENDPOINT).batch([SYMBOLS[0]]) == [SAMPLE]
    get.assert_called_once_with("quotes.example.org", "/market?symbols=sz000001")
    for url in ["http://example.org/", ENDPOINT + "?token=xx", "https://a@b/", "https://a:92/q"]:
        with pytest.raises(workshop.QuoteError):
            plans.Feed(plan, url)
    monkeypatch.setattr(
        http.socket, "getaddrinfo", lambda *a, **kw: [(None, None, None, None, ("127.0.0.1", 443))]
    )
    with pytest.raises(workshop.QuoteError):
        http._public_ip("example.org")


def test_opt_in_rechecks_observation_and_freezes_plan(profile, monkeypatch):
    path, digest = _draft()
    source = path.read_text()
    controller = obs.Observation()
    state = _replay()
    state.update(
        fingerprint=digest,
        status="OBSERVING",
        endpoint=ENDPOINT,
        run_id="abc",
        identity=plans.binding(source, ENDPOINT),
    )
    obs._save(path, state)
    with pytest.raises(ValueError):
        controller.request(ID, digest, "activate", run_id="abc")
    state.update(status="PASS")
    obs._save(path, state)
    monkeypatch.setattr(obs, "history", lambda d, s: {})
    with pytest.raises(ValueError):
        controller.request(ID, digest, "activate", run_id="abc")
    monkeypatch.setattr(obs, "history", lambda d, s: _references())
    with pytest.raises(ValueError):
        controller.request(ID, digest, "activate", run_id="other")
    assert realtime_source() == ""
    controller.request(ID, digest, "compare")
    controller.request(ID, digest, "activate", run_id="abc")
    assert realtime_source() == "workshop"
    path.write_text(source + " ", encoding="utf-8")
    with pytest.raises(ValueError):
        controller.request(ID, digest, "activate", run_id="abc")
    assert plans.selected_feed().endpoint == ENDPOINT
    assert plans.selected_feed().plan == PLAN
    assert obs.report(path, path.read_text()) == {}
    assert not (profile / "extensions").exists()
    assert isinstance(plans.selected_publisher(), workshop.WorkshopPublisher)


def test_publisher_respects_sessions_and_dynamic_subscriptions(monkeypatch):
    from quantide.data.models.calendar import calendar
    from quantide.service.market_data_hub import parse_snapshot
    from quantide.service.paper_open import confirmed_open

    job = Mock()
    monkeypatch.setattr(workshop, "scheduler", job)
    monkeypatch.setattr(calendar, "is_trade_day", lambda t: True)
    now = _time(9, 24)
    monkeypatch.setattr(workshop, "market_now", lambda: now)
    subs = []
    events = []
    feed = workshop.WorkshopPublisher(
        lambda symbols: [_sample(now, s) for s in symbols],
        lambda r: r,
        lambda q, limits: events.append((q, limits)),
        lambda: subs,
    )
    feed.start()
    feed.start()
    assert job.add_job.call_count == 1
    feed.poll()
    now = _time(9, 25)
    feed.poll()
    subs.append(SYMBOLS[0])
    feed.poll()
    feed.poll()
    assert len(events) == 1
    q, limits = events[0]
    assert confirmed_open(parse_snapshot(subs[0], q[subs[0]]), now).open == 10
    assert limits[subs[0]] == {"up_limit": 11, "down_limit": 9}
    subs[:] = [SYMBOLS[1]]
    now = _time(12, 10)
    feed.poll()
    assert len(events) == 1
    now = _time(13, 1)
    feed.poll()
    assert list(events[-1][0]) == [SYMBOLS[1]]
    feed.stop()
    now = _time(13, 2)
    feed.poll()
    assert len(events) == 2


def test_observer_replay_wait_resume_and_no_live_poll_after_close(profile, monkeypatch):
    from quantide.data.models.calendar import calendar
    from quantide.data.models.daily_bars import daily_bars

    monkeypatch.setattr(calendar, "is_trade_day", lambda d: d == DATE)
    assert obs._next_day(_time(10, 0) - dt.timedelta(days=2)) == DATE
    assert obs._next_day(_time(9, 24)) == DATE
    with pytest.raises(ValueError):
        obs._next_day(_time(9, 26))
    with pytest.raises(ValueError):
        obs._symbols("600000.SH,600000.SH")
    path, digest = _draft()
    source = path.read_text()
    controller = obs.Observation()
    now = _time(9, 24)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    fetch = Mock(return_value=[SAMPLE])
    monkeypatch.setattr(plans.Feed, "batch", fetch)
    feed = plans.Feed(PLAN, ENDPOINT)
    controller.request(ID, digest, "start", ",".join(SYMBOLS), ENDPOINT)
    assert controller.running(path, digest)
    with pytest.raises(ValueError):
        controller.request(ID, digest, "start", ",".join(SYMBOLS), ENDPOINT)
    controller.request(ID, digest, "stop")
    controller.shutdown()
    state = obs.report(path, source)
    assert state["status"] == "SCHEDULED" and not fetch.called
    now = _time(9, 25)
    obs._tick(state, feed, threading.Event(), now)
    assert state["assets"][SYMBOLS[0]]["auction"]
    assert fetch.call_count == 1
    state.update(_replay())
    frame = Mock(return_value=pl.DataFrame())
    monkeypatch.setattr(daily_bars, "get_bars_in_range", frame)
    now = _time(15, 30)
    obs._tick(state, feed, threading.Event(), now)
    assert state["status"] == "WAITING"
    obs._save(path, state)
    frame.return_value = pl.DataFrame(list(_references().values()))
    controller.request(ID, digest, "compare")
    assert frame.call_args.kwargs["adjust"] is None and fetch.call_count == 1
    assert obs.report(path, source)["status"] == "PASS"
    assert "PASS" in obs.observation_context(ID)


def test_realtime_session_end_to_end_with_isolated_schema(db, profile):
    sid = create_session(artifact_kind="quote_provider")["session_id"]
    responses = [
        _tool_response(
            [
                ("write_quote_plan", {"plan": SOURCE, "provider_id": "unrelated"}),
                ("check_quote_schema", {}),
            ]
        ),
        _text_response("离线样例通过"),
    ]
    ai_agent.register_transport(sid, httpx.MockTransport(lambda req: responses.pop(0)))
    try:
        result = ai_agent.run_agent_round(sid, "编写我的实时行情源", _config())
    finally:
        ai_agent._TRANSPORTS.pop(sid, None)
    assert result["status"] == "completed" and result["cards"][-1]["status_text"] == "PASS"
    assert get_session(sid)["active_factor_id"] == "quote_" + sid
    path = tools.draft_path("quote_" + sid)
    assert path.is_file()
    assert not tools.draft_path("unrelated").exists()
    assert set(PROFILES["quote_provider"].handlers) == {
        "write_quote_plan",
        "check_quote_schema",
        "read_user_source_url",
    }
    assert not (profile / "extensions").exists()


def test_forward_job_polls_real_mapping_including_close_then_reconciles(profile, monkeypatch):
    path, digest = _draft()
    source = path.read_text()
    now = _time(9, 24)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    monkeypatch.setattr(obs, "_next_day", lambda t: DATE)
    state = obs._new_state(digest, ",".join(SYMBOLS), ENDPOINT)
    state.update(identity=plans.binding(source, ENDPOINT))
    calls = []

    def fetch(host, target):
        assert host == "quotes.example.org"
        assert target == "/market?symbols=" + ",".join(SYMBOLS)
        calls.append(now)
        stamp = min(now, _time(15, 0))
        if stamp < _time(9, 30):
            stamp = _time(9, 25)
        if stamp == _time(11, 31):
            stamp = _time(11, 30)
        return json.dumps({"data": [_sample(stamp, s) for s in SYMBOLS]}).encode()

    def wait(seconds):
        nonlocal now
        now += dt.timedelta(seconds=seconds)
        assert now <= _time(15, 35)

    def ref(day, symbols):
        assert now >= _time(15, 30) and day == DATE
        return _references() if now >= _time(15, 7) else {}

    monkeypatch.setattr(http, "_get", fetch)
    monkeypatch.setattr(obs, "history", ref)
    manager = obs.Observation()
    monkeypatch.setattr(manager._stop, "wait", wait)
    manager._observe(path, source, state)
    assert obs.report(path, source)["status"] == "WAITING", state
    manager._on_sync_completed({"completed": True})
    assert obs.report(path, source)["status"] == "PASS", state
    assert calls[0] == _time(9, 25) and calls[-1] == _time(15, 1)
    assert all(not (_time(11, 31) < tm < _time(13, 0)) for tm in calls)
    assert not realtime_source()


def test_sync_completion_leaves_soft_mismatch_for_user_review(profile, monkeypatch):
    path, digest = _draft()
    source = path.read_text()
    state = _replay()
    state.update(
        fingerprint=digest,
        status="FAIL",
        message="样本不一致",
        run_id="run-1",
        endpoint=ENDPOINT,
        identity=plans.binding(source, ENDPOINT),
        differences={SYMBOLS[0]: {"close": [10.0, 10.1]}},
    )
    obs._save(path, state)
    controller = obs.Observation()
    called = Mock()
    monkeypatch.setattr(obs, "market_now", lambda: _time(18, 45))
    refs = _references()
    for symbol in SYMBOLS[:3]:
        refs[symbol]["close"] = 10.2
    monkeypatch.setattr(obs, "history", lambda *_: refs)
    monkeypatch.setattr(obs, "quote_sessions", lambda: {ID: "session-1"})
    monkeypatch.setattr(controller, "analyze", called)
    waiting = dict(state, status="WAITING", message="等待日线")
    obs._save(path, waiting)
    controller._on_sync_completed({"completed": True})
    assert not called.called
    assert obs.report(path, source)["status"] == "REVIEW"


@pytest.mark.parametrize("vendor", ["tencent", "tushare"])
def test_builtin_adapters_do_not_authorize_or_renew_themselves(profile, monkeypatch, vendor):
    from types import SimpleNamespace

    plan = plans.parse_plan(json.dumps({"source": vendor}))
    feed = plans.Feed(plan, "")
    monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "")
    monkeypatch.setattr(
        "quantide.config.tencent_trial.trial_status", lambda: SimpleNamespace(enabled=False)
    )
    with pytest.raises(workshop.QuoteError):
        obs._check_access(feed)
    assert not realtime_source()
    feed.client = Mock()
    feed.client.fetch_quote_snapshot.return_value = {SYMBOLS[0]: dict(SAMPLE, ts=_time(9, 25))}
    assert feed.batch([SYMBOLS[0]]) == [SAMPLE]


def test_user_strategy_replay_rejects_changed_source(tmp_path):
    from quantide.service.strategy_sources import (
        StrategySourceError,
        load_strategy_source,
        replay_source,
        restore_replay_source,
    )

    source = tmp_path / "verified_stem.py"
    source.write_text(
        "from quantide.core.strategy import BaseStrategy\nclass Verified(BaseStrategy): pass\n"
    )
    cls = load_strategy_source(source, source.stem)
    original = replay_source(cls)
    source.write_text(source.read_text().replace("pass", "x=10"))
    with pytest.raises(StrategySourceError, match="变化"):
        restore_replay_source(cls.__module__ + "." + cls.__name__, original)


@pytest.mark.parametrize("endpoint", ["", "https://quotes.example.org/q="])
def test_user_text_feed_offline_example_and_full_day_across_markets(profile, monkeypatch, endpoint):
    from quantide.config.tencent_trial import trial_status
    from quantide.providers import qt_text
    from tests.unit.quantide.data.fetchers.test_tencent import _quote_line

    previous = trial_status()
    # Existing pre-harness drafts remain readable, but cannot be minted by a new tool call.
    tools.draft_path(ID).write_text('{"source":"qt_text"}')
    check = tools.execute_tool("check_quote_schema", {"provider_id": ID})
    result = {"source_hash": check["fingerprint"]}
    assert check["ok"] and qt_text.example()["amount"] == 100.51
    source = tools.draft_path(ID).read_text()
    controller = obs.Observation()
    with pytest.raises(workshop.QuoteError, match="确认有权"):
        controller.request(ID, result["source_hash"], "start", ",".join(SYMBOLS), endpoint)
    monkeypatch.setattr(obs, "_next_day", lambda now: DATE)
    now = _time(9, 24)
    monkeypatch.setattr(qt_text, "market_now", lambda: now)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    calls = []

    def get(host, path):
        assert host == ("quotes.example.org" if endpoint else "qt.gtimg.cn")
        assert path == "/q=" + ",".join(s[-2:].lower() + s[:6] for s in SYMBOLS)
        calls.append(now)
        stamp = min(now, _time(15, 0))
        if stamp < _time(9, 30):
            stamp = _time(9, 25)
        if stamp == _time(11, 31):
            stamp = _time(11, 30)
        row = _sample(stamp)
        lines = []
        for s in SYMBOLS:
            line = _quote_line(
                s[-2:].lower() + s[:6],
                str(row["price"]),
                "10",
                "10",
                str(row["volume"]),
                str(row["high"]),
                str(row["low"]),
                str(row["amount"] / 10),
            )
            lines.append(line.replace("20241022150000", stamp.strftime("%Y%m%d%H%M%S")))
        return "".join(lines).encode("gbk")

    def wait(seconds):
        nonlocal now
        now += dt.timedelta(seconds=seconds)
        assert now <= _time(15, 35)

    monkeypatch.setattr(http, "_get", get)
    monkeypatch.setattr(obs, "history", lambda *_: _references())
    monkeypatch.setattr(
        controller, "_start", lambda path, src, state: controller._observe(path, src, state)
    )
    monkeypatch.setattr(controller._stop, "wait", wait)
    controller.request(
        ID, result["source_hash"], "start", ",".join(SYMBOLS), endpoint, authorized=True
    )
    controller._on_sync_completed({"completed": True})
    saved = obs.report(tools.draft_path(ID), source)
    assert saved["status"] == "PASS", saved["message"]
    assert calls[0] == _time(9, 25) and calls[-1] == _time(15, 1) and len(calls) == len(set(calls))
    assert trial_status() == previous and not realtime_source()
    controller.request(ID, result["source_hash"], "activate", run_id=saved["run_id"])
    assert plans.selected_feed().endpoint == (endpoint or qt_text.DEFAULT_ENDPOINT)
    assert trial_status() == previous


def test_text_feed_rejects_invalid_data_and_does_not_retry_on_refusal(monkeypatch):
    from quantide.providers import qt_text
    from tests.unit.quantide.data.fetchers.test_tencent import _quote_line

    plan = {"source": "qt_text"}
    for bad in (
        "",
        ENDPOINT,
        "http://quotes.example.org/q=",
        "https://quotes.example.org/q=?token=x",
    ):
        with pytest.raises(workshop.QuoteError):
            plans.Feed(plan, bad)
    with pytest.raises(workshop.QuoteError):
        plans.contract({**plan, "endpoint": ENDPOINT})
    for bad in [
        "<html>not quotes</html>",
        'v_sh600000="1~";',
        _quote_line(up=""),
        _quote_line(down=""),
        _quote_line().replace("v_sh600519", "v_sz000001"),
    ]:
        with pytest.raises(workshop.QuoteError):
            qt_text.parse(bad.encode("gbk"))
    feed = plans.Feed(plan, "https://quotes.example.org/q=")
    get = Mock(return_value=_quote_line("sz000001", amount_wan="100").encode("gbk"))
    monkeypatch.setattr(http, "_get", get)
    now = _time(9, 25)
    monkeypatch.setattr(qt_text, "market_now", lambda: now)
    assert feed.batch([SYMBOLS[0]])[0]["volume"] == 1000
    assert not feed.batch([SYMBOLS[0]]) and get.call_count == 1
    now = _time(9, 26)
    get.side_effect = workshop.QuoteError("已限流")
    with pytest.raises(workshop.QuoteError):
        feed.batch([SYMBOLS[0]])
    now = _time(9, 27)
    assert not feed.batch([SYMBOLS[0]]) and get.call_count == 2


@pytest.mark.parametrize(
    ("snapshot", "bands", "age", "token", "expected"),
    [
        ("ok", "ok", 0, "mock-credential", "近期检查通过"),
        ("ok", "denied", 0, "mock-credential", "未确认"),
        ("denied", "ok", 0, "mock-credential", "未确认"),
        ("ok", "ok", 901, "mock-credential", "未确认"),
        ("ok", "ok", 0, "different-token", "未确认"),
    ],
)
def test_auto_replacement_uses_local_evidence_not_the_trial(
    db, profile, monkeypatch, snapshot, bands, age, token, expected
):
    from quantide.config import settings
    from quantide.config.realtime_source import configure_realtime_source
    from quantide.config.tencent_trial import trial_status
    from quantide.core.atomic_files import write_json
    from quantide.service.data_source_access import token_fingerprint

    configure_realtime_source("tencent")
    before = trial_status()
    monkeypatch.setattr(settings, "get_tushare_token", lambda: token)
    write_json(
        profile / "data-source-check.json",
        {
            "source": "tushare",
            "token_fingerprint": token_fingerprint("mock-credential"),
            "checked_at": (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age)).isoformat(),
            "checks": [
                {"endpoint": "rt_k", "status": snapshot, "message": "private-probe-detail"},
                {"endpoint": "stk_limit", "status": bands},
            ],
        },
    )
    key = create_session(artifact_kind="quote_provider")["session_id"]
    responses = [_text_response("请提供网址。"), _text_response("已完成。")]
    payloads = []

    def send(request):
        payloads.append(request.content.decode())
        return responses.pop(0)

    ai_agent.register_transport(key, httpx.MockTransport(send))
    try:
        result = ai_agent.run_agent_round(key, "30天后实时行情要到期，帮我写个替代品", _config())
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "failed" and "服务器" not in result["content"]
    prompt = json.loads(payloads[0])["messages"][0]["content"]
    assert "当前配置：腾讯财经演示" in prompt and "read_user_source_url" in prompt
    assert "快照及涨跌停权限：" + expected in prompt
    assert "系统检查" in payloads[-1]
    for private in [token, "private-probe-detail", token_fingerprint("mock-credential")]:
        assert all(private not in body for body in payloads)
    path = tools.draft_path("quote_" + key)
    assert not path.exists()
    assert realtime_source() == "tencent" and trial_status() == before


def test_replacement_respects_user_exclusions_and_refuses_demo_or_untrusted_options(db, profile):
    from quantide.config.realtime_source import configure_realtime_source
    from quantide.service.ai_quote_selection import replacement_request, request_limits

    configure_realtime_source("tencent")
    assert replacement_request("演示到期后我还想继续跑仿真")
    assert not replacement_request("帮我换一个历史数据源，支持分钟线回测")
    assert not replacement_request("继续修复实时行情因子")
    limits = request_limits([{"role": "user", "content": "演示到期了，实时行情请换一家供应商"}])
    for raw in [
        {"source": "auto"},
        {"source": "qt_text"},
        {"source": "tencent"},
        {"source": "auto", "endpoint": ENDPOINT},
        {"source": "auto", "exclude": "qt_text"},
    ]:
        result = tools.execute_tool(
            "write_quote_plan",
            {
                "provider_id": ID,
                "plan": json.dumps(raw),
                "limits": limits,
            },
        )
        assert not result["ok"] and not tools.draft_path(ID).exists()
    with pytest.raises(workshop.QuoteError):
        plans.parse_plan('{"source":"auto"}')


def test_file_limit_does_not_finalise_a_scheduled_observation(profile, monkeypatch):
    import errno

    monkeypatch.setattr(obs, "_next_day", lambda now: DATE)
    controller = obs.Observation()
    path, digest = _draft()
    source = path.read_text()
    state = obs._new_state(digest, ",".join(SYMBOLS), ENDPOINT)
    obs._save(path, state)
    monkeypatch.setattr(controller, "_loop", Mock(side_effect=OSError(errno.EMFILE, "full")))
    controller._observe(path, source, state)
    saved = obs.report(path, source)
    assert saved["status"] == "SCHEDULED"
    assert saved["run_id"] == state["run_id"]


def test_observation_watchdog_recovers_dead_worker_and_honors_pause(profile, monkeypatch):
    monkeypatch.setitem(globals(), "ID", "quote_0123456789abcdef")
    monkeypatch.setattr(obs, "scheduler", Mock())
    monkeypatch.setattr(obs, "msg_hub", Mock())
    monkeypatch.setattr(obs, "market_now", lambda: _time(9, 24))
    monkeypatch.setattr(obs, "_next_day", lambda now: DATE)
    path, digest = _draft()
    source = path.read_text()
    controller = obs.Observation()
    controller.start()
    watchdog = obs.scheduler.add_job.call_args
    assert watchdog.kwargs["seconds"] == 30
    check = watchdog.args[0]
    try:
        writer = obs.Observation()
        writer.request(ID, digest, "start", ",".join(SYMBOLS), ENDPOINT)
        writer.shutdown()
        run = obs.report(path, source)["run_id"]
        check()
        assert controller.running(path, digest)
        worker = controller._thread
        check()
        assert controller._thread is worker
        controller.request(ID, digest, "stop")
        worker.join(2)
        assert obs.report(path, source)["paused"]
        check()
        assert not controller.running(path, digest)
        controller.shutdown()
        controller.start()
        assert not controller.running(path, digest)
        controller.request(ID, digest, "resume", run_id=run)
        assert controller.running(path, digest)
        assert not obs.report(path, source).get("paused")
        controller.shutdown()
        check()
        assert not controller.running(path, digest)
        controller.start()
        assert controller.running(path, digest)
        assert obs.report(path, source)["run_id"] == run
    finally:
        controller.shutdown()
    obs.scheduler.remove_job.assert_called_with(watchdog.kwargs["id"])


def test_overnight_comparison_honors_pause_and_hands_off_to_sampler(profile, monkeypatch):
    path, digest = _draft()
    source = path.read_text()
    state = dict(_replay(), fingerprint=digest, status="WAITING", run_id="run-a", paused=True)
    manager = obs.Observation()
    monkeypatch.setattr(obs, "history", lambda *_: _references())
    monkeypatch.setattr(obs, "market_now", lambda: _time(2, 0) + dt.timedelta(days=1))
    obs._save(path, state)
    manager._on_sync_completed({"completed": True})
    assert obs.report(path, source)["status"] == "WAITING"
    state.pop("paused")
    obs._save(path, state)
    manager._thread = Mock()
    manager._path, manager._digest = path, digest
    manager._on_sync_completed({"completed": True})
    assert obs.report(path, source)["status"] == "WAITING"
    monkeypatch.setattr(manager, "_loop", lambda *_: None)
    manager._observe(path, source, state)
    assert obs.report(path, source)["status"] == "PASS"


def test_pause_survives_file_limit(profile, monkeypatch):
    import errno

    monkeypatch.setattr(obs, "_next_day", lambda now: DATE)
    path, digest = _draft()
    source = path.read_text()
    manager = obs.Observation()
    state = obs._new_state(digest, ",".join(SYMBOLS), ENDPOINT)
    manager._pause_requested = True
    monkeypatch.setattr(manager, "_loop", Mock(side_effect=OSError(errno.EMFILE, "full")))
    manager._observe(path, source, state)
    assert obs.report(path, source)["paused"] is True
