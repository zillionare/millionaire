"""Replay retained observation bytes, never a model-authored replacement for the evidence."""

import datetime as dt
import json
import threading
from unittest.mock import Mock

import httpx
import pytest

from quantide.config.realtime_source import realtime_source
from quantide.providers import quote_plan, quote_transport, workshop
from quantide.providers.workshop import QuoteError
from quantide.service import ai_agent, ai_assistant, ai_quote_tools, quote_day
from quantide.service import quote_observation as obs
from quantide.service import quote_replay as replay
from quantide.service.ai_studio_store import create_session, list_messages
from tests.unit.quantide.service.test_ai_workbench import _config, _text_response, _tool_response
from tests.unit.quantide.service.test_quote_workshop import (
    DATE,
    SAMPLE,
    SYMBOLS,
    _time,
)
from tests.unit.quantide.service.test_quote_workshop import (
    profile as profile,
)
from tests.unit.quantide.service.test_source_harness import (
    ENDPOINT,
    ID,
    PLAN,
    simulate_day,
    write_wire,
)

pytestmark = pytest.mark.usefixtures("profile")

PATCH = {
    "fields": {"amount": "7/2"},
    "sample": PLAN["sample"].replace("0/101000", "0/101050/101000"),
}
UNIT_PATCH = {
    "fields": {"volume": "7/0", "amount": "7/2"},
    "sample": PLAN["sample"].replace("0/101000", "100/10100000/101000"),
}


def test_rounded_amount_remains_visible_without_blocking_or_auto_repair(monkeypatch):
    digest = write_wire(monkeypatch)
    manager = obs.Observation()
    feedback = Mock()
    monkeypatch.setattr(manager, "_auto_feedback", feedback)
    simulate_day(monkeypatch, manager, ID, digest, mismatch=True, feedback=True)
    path = ai_quote_tools.draft_path(ID)
    state = obs.report(path, path.read_text())
    assert state["status"] == "PASS" and state["match_stats"]["sample_ratio"] == 1
    assert state["differences"][SYMBOLS[0]] == {"amount": [435.05, 435]}
    assert "PASS" in obs.observation_context(ID)
    feedback.assert_not_called()
    assert not realtime_source()


@pytest.mark.parametrize("success", [True, False])
def test_explicit_day_feedback_pins_all_samples_and_never_activates(db, monkeypatch, success):
    key = create_session(artifact_kind="quote_provider")["session_id"]
    provider = "quote_" + key
    digest = write_wire(monkeypatch, provider)
    path = ai_quote_tools.draft_path(provider)
    source = path.read_text()
    manager = obs.Observation()
    calls = simulate_day(monkeypatch, manager, provider, digest, mismatch="units")
    state = obs.report(path, source)
    assert state["status"] == "FAIL" and state["frames"] == len(calls)
    assert set(state["reference_rows"]) == set(state["differences"]) == set(SYMBOLS)
    assert state["differences"][SYMBOLS[0]] == {"amount": [43500, 435], "volume": [43500, 435]}
    assert not list_messages(key) and "private-marker" not in str(state)
    no_network = Mock(side_effect=AssertionError("must replay the captured response"))
    monkeypatch.setattr(quote_transport, "_get", no_network)
    monkeypatch.setattr(obs, "history", no_network)
    monkeypatch.setattr(ai_assistant, "load_ai_assistant_config", _config)
    requests = []
    answers = []

    def send(request):
        requests.append(json.loads(request.content))
        # Changing only the encoding still reads totals from the wrong columns.
        patch = UNIT_PATCH if success and len(requests) == 2 else {"encoding": "utf-8"}
        args = {"plan": json.dumps(patch), "replay": None, "provider_id": "other"}
        return _tool_response([("write_quote_plan", args)])

    def start(session, text, config, *, require_idle, replay):
        assert require_idle and session == key and replay.path == path
        answers.append(ai_agent.run_agent_round(session, text, config, replay=replay))

    monkeypatch.setattr(ai_agent, "start_agent_round", start)
    monkeypatch.setattr(obs, "observation", obs.Observation())
    monkeypatch.setattr(obs.observation, "_start", lambda p, src, state: obs._save(p, state))
    monkeypatch.setitem(ai_agent._TRANSPORTS, key, httpx.MockTransport(send))
    manager.session_request(key, digest, "analyze", "", "", state["run_id"])
    (answer,) = answers
    assert len(requests) == (2 if success else 3), answer
    assert "回放仍不一致" in str(requests[1])
    assert "7 列有 3 个数值分量" in str(requests[0])
    assert "private-marker" not in str(requests) and ENDPOINT not in str(requests)
    assert "private-marker" not in str(list_messages(key)) and not no_network.called
    assert not realtime_source() and not ai_quote_tools.draft_path("other").exists()
    if success:
        assert answer["status"] == "completed" and "自动安排一日观察" in answer["content"]
        updated = path.read_text()
        assert json.loads(updated)["fields"]["amount"] == "7/2"
        # The repaired draft may still expose the previous day's report while
        # the new fingerprint has not completed a fresh observation. It must
        # never be treated as a passing report for the new draft.
        assert obs.report(path, updated)["status"] == "SCHEDULED"
        with pytest.raises(QuoteError, match="不能启用"):
            manager.request(
                provider, quote_plan.digest(updated), "activate", run_id=state["run_id"]
            )
    else:
        assert answer["status"] == "failed" and "保留原方案" in answer["content"]
        assert ai_quote_tools.checked_source(path, digest) == source


@pytest.fixture
def recorded(monkeypatch):
    digest = write_wire(monkeypatch)
    path = ai_quote_tools.draft_path(ID)
    source = path.read_text()
    state = dict(
        fingerprint=digest,
        status="FAIL",
        protocol_failed=True,
        identity=quote_plan.binding(source, ENDPOINT),
        day=str(DATE),
        run_id="one",
        symbols=SYMBOLS,
    )
    raw = "".join(
        f'row_{s[-2:].lower()}{s[:6]}="20260601092500|10|10|10|10|10|100|0/bad/100000|11|9";'
        for s in SYMBOLS
    ).encode()
    replay.record(path, state, raw, _time(9, 25))
    return path, source, state


def test_partial_protocol_replay_cannot_claim_daily_match_or_change_destination(recorded):
    path, source, state = recorded
    repair = replay.Repair.open(*recorded)
    plan = repair.candidate(PATCH)
    assert "仅验证了解析和时序" in repair.check(path, plan, None)
    for patch in ({"endpoint": ENDPOINT}, {"sample": PATCH["sample"]}, {"symbols": SYMBOLS[1:]}):
        with pytest.raises(QuoteError):
            repair.candidate(patch)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(QuoteError, match="停止"):
        repair.check(path, plan, cancel)
    with pytest.raises(QuoteError):
        repair.check(path.with_name("other.json"), plan, None)
    with pytest.raises(QuoteError):
        replay.Repair.open(path, source, dict(state, differences={SYMBOLS[0]: {"open": [1, 2]}}))
    path.write_text("{}")
    with pytest.raises(QuoteError):
        repair.check(path, plan, None)


def test_corruption_missing_capture_and_mixed_runs_fail_closed(recorded, monkeypatch):
    path, source, state = recorded
    target = path.with_suffix(".frames")
    for change in ({"run_id": "two"}, {"symbols": SYMBOLS[::-1]}, {"frames": 321}):
        with pytest.raises(QuoteError):
            replay.Repair.open(path, source, dict(state, **change))
    monkeypatch.setattr(replay, "_MAX_BYTES", target.stat().st_size)
    with pytest.raises(QuoteError, match="容量"):
        replay.record(path, state, b"extra", _time(9, 26))
    original = target.read_bytes()
    for damaged in (original[:-1], original[:-1] + b"!", original + b"!"):
        target.write_bytes(damaged)
        with pytest.raises(QuoteError):
            replay.Repair.open(path, source, state)
    replay.reset(path)
    with pytest.raises(QuoteError):
        replay.Repair.open(path, source, state)


def test_unverified_model_text_and_busy_session_cannot_replace_evidence(db, recorded, monkeypatch):
    path, source, state = recorded
    key = create_session(artifact_kind="quote_provider", active_factor_id=ID)["session_id"]
    monkeypatch.setitem(
        ai_agent._TRANSPORTS, key, httpx.MockTransport(lambda _: _text_response("已通过"))
    )
    result = ai_agent.run_agent_round(key, "分析", _config(), replay=replay.Repair.open(*recorded))
    assert result["status"] == "failed" and "原方案不变" in result["content"]
    monkeypatch.setattr(ai_agent, "is_session_running", lambda _: True)
    with pytest.raises(QuoteError, match="AI"):
        obs.Observation().session_request(key, state["fingerprint"], "start", "", "", "")
    assert path.read_text() == source and replay.Repair.open(*recorded)


@pytest.mark.parametrize(
    "offset,advances,accepted", [(2, True, True), (3, False, False), (4, True, False)]
)
def test_clock_skew_never_rewrites_or_accepts_future_ticks(monkeypatch, offset, advances, accepted):
    now = _time(9, 25)
    stamp = now + dt.timedelta(seconds=offset)
    rows = [dict(SAMPLE, ts=stamp.isoformat())]
    clock = Mock(side_effect=[now, stamp if advances else now])
    sleep = Mock()
    monkeypatch.setattr(workshop.time, "sleep", sleep)
    received = workshop.await_quote_time(rows, clock)
    assert sleep.call_count == int(offset <= 3)
    if accepted:
        assert workshop.snapshot(rows[0], received)["ts"] == stamp.isoformat()
    else:
        with pytest.raises(QuoteError, match="超前"):
            workshop.snapshot(rows[0], received)


def test_opening_evidence_requires_confirmation_in_first_minute():
    state = {"day": str(DATE), "symbols": SYMBOLS, "assets": {}}
    quote_day.accumulate(state, SAMPLE, _time(9, 26))
    assert "09:25" in quote_day.coverage_issue(state["assets"][SAMPLE["asset"]])
