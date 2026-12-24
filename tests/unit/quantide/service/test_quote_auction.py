"""Opening placeholders, bounded recovery, and preservation of observation evidence."""

import datetime as dt
from unittest.mock import Mock

import pytest
from fasthtml.common import to_xml

from quantide.providers import quote_plan, quote_transport, quote_wire, workshop
from quantide.service import ai_quote_tools, quote_day, quote_replay
from quantide.service import quote_observation as obs
from quantide.web.pages.studio_quotes import _progress
from tests.unit.quantide.service.test_quote_workshop import (
    DATE,
    SAMPLE,
    SYMBOLS,
    _references,
    _time,
)
from tests.unit.quantide.service.test_quote_workshop import profile as profile
from tests.unit.quantide.service.test_source_harness import (
    ENDPOINT,
    ID,
    PLAN,
    simulate_day,
    write_wire,
)

pytestmark = pytest.mark.usefixtures("profile")
OPEN = _time(9, 25)


def _packet(symbols, pending=()):
    lines = []
    for asset in symbols:
        label = asset[-2:].lower() + asset[:6]
        fields = "0.00|0|10|0|0|0|" if asset in pending else "10|10|10|10|10|100|0/100000"
        lines.append(f'row_{label}="20260601092500|{fields}|11|9";')
    return "".join(lines).encode()


@pytest.mark.parametrize("delay", [0, 15, 40, 60])
def test_auction_only_retries_pending_symbols_and_never_backdates(monkeypatch, delay):
    digest = write_wire(monkeypatch)
    path = ai_quote_tools.draft_path(ID)
    source = path.read_text()
    manager = obs.Observation()
    now = OPEN
    requests = []

    def get(host, target):
        keys = [v[2:] + "." + v[:2].upper() for v in target.split("=")[1].split(",")]
        elapsed = (now - OPEN).seconds
        requests.append((elapsed, keys))
        return _packet(keys, SYMBOLS[:1] if elapsed < delay else ())

    def wait(seconds):
        nonlocal now
        now += dt.timedelta(seconds=seconds)
        if now > _time(9, 26):
            manager._stop.set()

    monkeypatch.setattr(quote_transport, "_get", get)
    monkeypatch.setattr(quote_wire, "market_now", lambda: now)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    monkeypatch.setattr(obs, "_next_day", lambda _: DATE)
    monkeypatch.setattr(manager._stop, "wait", wait)
    monkeypatch.setattr(manager, "_start", manager._observe)
    manager.request(ID, digest, "start", ",".join(SYMBOLS), authorized=True)
    state = obs.report(path, source)
    assert state["status"] == "OBSERVING" and not state.get("protocol_failed")
    retries = [(second, SYMBOLS[:1]) for second in (15, 40) if delay >= second]
    assert requests == [(0, SYMBOLS), *retries, (60, SYMBOLS)]
    assert state["frames"] == len(requests)
    assert state["assets"][SYMBOLS[1]]["first_received"] == OPEN.isoformat()
    first = state["assets"][SYMBOLS[0]]
    assert first["first_received"] == (OPEN + dt.timedelta(seconds=delay)).isoformat()
    assert first["auction"] == (delay < 60)
    if delay == 60:
        assert "09:25" in quote_day.coverage_issue(first)
    frames = list(quote_replay._frames(path, state))
    copy = quote_replay._rebuild(PLAN, state, frames, None)
    assert copy["assets"] == state["assets"]


@pytest.mark.parametrize(("delay", "expected"), [(40, "PASS"), (60, "INCONCLUSIVE")])
def test_whole_day_after_empty_opening_batches(monkeypatch, delay, expected):
    digest = write_wire(monkeypatch)
    path = ai_quote_tools.draft_path(ID)
    ready = OPEN + dt.timedelta(seconds=delay)
    calls = simulate_day(monkeypatch, obs.Observation(), ID, digest, ready_at=ready)
    assert calls[:4] == [OPEN, OPEN.replace(second=15), OPEN.replace(second=40), _time(9, 26)]
    state = obs.report(path, path.read_text())
    assert state["status"] == expected and state["frames"] == len(calls)
    frames = list(quote_replay._frames(path, state))
    rebuilt = quote_replay._rebuild(PLAN, state, frames, None)
    assert quote_day.reconcile(rebuilt, _references())[0] == expected
    assert rebuilt["assets"] == state["assets"]


def test_zero_open_does_not_hide_invalid_protocol_or_allow_foreign_asset(monkeypatch):
    feed = quote_plan.Feed(PLAN, ENDPOINT)
    raw = _packet(SYMBOLS, SYMBOLS)
    with pytest.raises(workshop.QuoteError):
        quote_wire.decode(PLAN, raw.decode())
    rows = quote_wire.decode_bytes(PLAN, raw)
    assert not workshop.read_batch(lambda _: rows, feed.normalize, SYMBOLS, live=True)
    with pytest.raises(workshop.QuoteError, match="未订阅"):
        workshop.read_batch(lambda _: rows, feed.normalize, SYMBOLS[:-1], live=True)
    with pytest.raises(workshop.QuoteError, match="重复"):
        workshop.read_batch(lambda _: rows * 2, feed.normalize, SYMBOLS, live=True)
    with pytest.raises(workshop.QuoteError, match="open"):
        workshop.snapshot(dict(SAMPLE, open=0))
    with pytest.raises(workshop.QuoteError, match="open"):
        workshop.read_batch(lambda _: [dict(SAMPLE, open=-1)], lambda r: r, SYMBOLS, live=True)
    monkeypatch.setattr(quote_wire, "market_now", lambda: OPEN)
    get = Mock(side_effect=workshop.QuoteError("已限流"))
    monkeypatch.setattr(quote_transport, "_get", get)
    with pytest.raises(workshop.QuoteError, match="已限流"):
        feed.batch(SYMBOLS)
    monkeypatch.setattr(quote_wire, "market_now", lambda: OPEN.replace(second=15))
    assert not feed.batch(SYMBOLS) and get.call_count == 1


def test_publisher_does_not_publish_a_placeholder_or_repeat_confirmed_open(monkeypatch):
    from quantide.data.models.calendar import calendar

    monkeypatch.setattr(workshop, "scheduler", Mock())
    monkeypatch.setattr(calendar, "is_trade_day", lambda _: True)
    monkeypatch.setattr(workshop, "market_now", lambda: now)
    monkeypatch.setattr(quote_wire, "market_now", lambda: now)
    get = Mock(side_effect=[_packet(SYMBOLS, SYMBOLS[:1]), _packet(SYMBOLS[:1])])
    monkeypatch.setattr(quote_transport, "_get", get)
    feed = quote_plan.Feed(PLAN, ENDPOINT)
    emit = Mock()
    publisher = workshop.WorkshopPublisher(
        feed.fetch, feed.normalize, emit, lambda: SYMBOLS, retry_open=True
    )
    publisher.start()
    for stamp in [
        OPEN,
        OPEN.replace(second=15),
        OPEN.replace(second=40),
        _time(10, 1).replace(second=15),
    ]:
        now = stamp
        publisher.poll()
    publisher.stop()
    assert get.call_count == 2 and get.call_args.args[1] == "/q=sz000001"
    assert [set(c.args[0]) for c in emit.call_args_list] == [set(SYMBOLS[1:]), set(SYMBOLS[:1])]


def test_reschedule_preserves_last_result_and_rotates_only_on_next_response(db, monkeypatch):
    digest = write_wire(monkeypatch)
    path = ai_quote_tools.draft_path(ID)
    source = path.read_text()
    manager = obs.Observation()
    monkeypatch.setattr(obs, "market_now", lambda: OPEN)
    monkeypatch.setattr(obs, "_next_day", lambda _: DATE)
    monkeypatch.setattr(manager, "_start", manager._observe)
    monkeypatch.setattr(quote_transport, "_get", lambda *_: b"unreadable-response")
    manager.request(ID, digest, "start", ",".join(SYMBOLS), authorized=True)
    failed = obs.report(path, source)
    assert failed["status"] == "FAIL" and failed["frames"] == 1
    old = path.with_suffix(".frames").read_bytes()
    monkeypatch.setattr(obs, "_next_day", lambda _: DATE + dt.timedelta(days=1))
    monkeypatch.setattr(manager, "_start", lambda p, src, state: obs._save(p, state))
    manager.request(ID, digest, "start", ",".join(SYMBOLS), authorized=True)
    current = obs.report(path, source)
    assert current["status"] == "SCHEDULED" and current["previous"]["status"] == "FAIL"
    assert current["run_id"] != failed["run_id"] and not current.get("frames")
    assert path.with_suffix(".frames").read_bytes() == old
    assert "上次观察" in to_xml(_progress(current, True))
    quote_replay.record(path, current, _packet(SYMBOLS), OPEN + dt.timedelta(days=1))
    assert path.with_suffix(".previous.frames").read_bytes() == old
    with pytest.raises(workshop.QuoteError):
        quote_replay.Repair.open(path, source, failed)
    with pytest.raises(workshop.QuoteError, match="不能启用"):
        manager.request(ID, digest, "activate", run_id=failed["run_id"])


def test_upgrade_recovers_only_the_matching_backup_without_changing_the_job(monkeypatch):
    digest = write_wire(monkeypatch)
    path = ai_quote_tools.draft_path(ID)
    source = path.read_text()
    monkeypatch.setattr(obs, "market_now", lambda: OPEN)
    failed = dict(
        day=str(DATE),
        assets={},
        symbols=SYMBOLS,
        fingerprint=digest,
        run_id="old",
        frames=1,
        status="FAIL",
        message="open 必须是有限正数；无成交请跳过，不填零。",
    )
    obs._save(path, failed)
    scheduled = dict(
        day=str(DATE + dt.timedelta(days=1)),
        assets={},
        symbols=SYMBOLS,
        fingerprint=digest,
        run_id="new",
        status="SCHEDULED",
        message="等待交易日 09:25。",
    )
    obs._save(path, scheduled)
    target = obs._report_path(path, digest)
    original = target.read_bytes()
    html = to_xml(_progress(obs.report(path, source), True))
    assert "上次观察：2026-06-01 09:25:00" in html and "2026-06-02 · 待开盘" in html
    assert "未取得有效开盘价" in html and "0/10" in html
    assert target.read_bytes() == original


def test_interruption_before_observation_day_keeps_actual_timestamp():
    previous = dict(
        day="2026-12-25",
        updated="2026-12-24T18:46:01",
        status="INCONCLUSIVE",
        message="观察中断。",
        frames=0,
        confirmed=0,
        total=12,
    )
    state = dict(day="2026-12-25", status="SCHEDULED", message="等待开盘。", previous=previous)
    html = to_xml(_progress(state, True))
    assert "2026-12-24 18:46:01（目标交易日 2026-12-25）" in html
    assert "2026-12-25 18:46:01" not in html
