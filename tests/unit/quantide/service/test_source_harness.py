"""CE research and authoring journey with simulated docs, model, quotes and time."""

import datetime as dt
import json
from unittest.mock import Mock

import httpx
import pytest

from quantide.config.realtime_source import configure_realtime_source, realtime_source
from quantide.providers import quote_plan, quote_transport, quote_wire
from quantide.providers.workshop import QuoteError
from quantide.service import ai_agent
from quantide.service import ai_quote_tools as tools
from quantide.service import quote_observation as obs
from quantide.service.ai_studio_store import append_message, create_session, list_messages
from quantide.service.source_references import ReferenceDesk
from tests.unit.quantide.service.test_ai_workbench import _config, _text_response, _tool_response
from tests.unit.quantide.service.test_quote_workshop import (
    DATE,
    SAMPLE,
    SYMBOLS,
    _references,
    _sample,
    _time,
    profile,
)

ID = "quote_harness"
INDEX = """<a href="quotes.html">实时快照</a><a href="https://evil.example/x.html">快照</a>
<a href="/AxData/interfaces/other.html?key=secret">快照</a><a href="//127.0.0.1/a.html">快照</a>
<a href="../sdk/code.py">快照</a><a href="bad.html#secret">快照</a>"""
PAGE = "<h1>腾讯财经实时快照</h1><pre>install-external-package</pre><script>bad()</script>" + (
    "<p>fixture-only:开盘价、涨停价、跌停价、成交量与累计成交额，仅供参考，不是原始报文。</p>" * 4
)
ENDPOINT = "https://qt.gtimg.cn/q="
# This intentionally artificial layout cannot be parsed by a built-in vendor adapter.
PLAN = {
    "source": "wire",
    "encoding": "gb18030",
    "endpoint": ENDPOINT,
    "symbol_style": "prefix",
    "separator": "|",
    "prefix": "row_",
    "rows_key": "",
    "volume": "lots",
    "amount": "yuan",
    "fields": {
        "asset": "@",
        "ts": "0",
        "price": "1",
        "open": "2",
        "prev_close": "3",
        "high": "4",
        "low": "5",
        "volume": "6",
        "amount": "7/1",
        "up_limit": "8",
        "down_limit": "9",
    },
    "sample": 'row_sz000001="20260601100000|10.2|10|10|10.3|9.9|100|0/101000|11|9";',
}


def test_quote_prompt_keeps_technical_details_internal():
    """普通用户只描述目标，AI 不应把接入工作转嫁给用户。"""
    prompt = "".join(tools.PROMPT.split())

    assert "用户只说业务目标，不必懂技术" in prompt
    assert "自行查阅资料" in prompt
    assert "不要求中转、地址、代码、报文、字段清单或证券列表" in prompt

    # 防止旧版“请用户准备接口资料”的话术回归。
    for forbidden in (
        "请提供服务器地址",
        "请提供字段映射",
        "请粘贴脱敏样例",
    ):
        assert forbidden not in prompt


def _docs(host, path):
    assert host == "electkismet.github.io"
    assert path in ("/AxData/interfaces/index.html", "/AxData/interfaces/quotes.html")
    return (INDEX if path.endswith("index.html") else PAGE).encode()


def research(monkeypatch):
    fetch = Mock(side_effect=_docs)
    monkeypatch.setattr(quote_transport, "_get", fetch)
    desk = ReferenceDesk()
    found = desk.run("search_source_docs", {"project": "axdata", "keyword": "快照"})
    (key,) = found["documents"]
    assert not ReferenceDesk().run("read_source_doc", {"document": key})["ok"]
    detail = desk.run("read_source_doc", {"document": key})
    assert "fixture-only" in detail["untrusted_text"] and "bad()" not in str(detail)
    assert "install-external-package" not in str(detail)
    assert desk.run("read_source_doc", {"document": key}) == detail and fetch.call_count == 2
    return desk, key


def write_wire(monkeypatch, provider=ID):
    desk, key = research(monkeypatch)
    result = tools.execute_tool(
        "write_quote_plan",
        {"provider_id": provider, "desk": desk, "plan": json.dumps(dict(PLAN, document=key))},
    )
    assert result["smoke_check"]["passed"], result
    return result["source_hash"]


@pytest.mark.parametrize(
    ("steps", "extra", "expected"),
    [(2, False, "failed"), (3, False, "completed"), (3, True, "completed"), (4, True, "completed")],
)
def test_quote_last_step_requires_current_checked_draft(
    db, profile, monkeypatch, steps, extra, expected
):
    monkeypatch.setattr(quote_transport, "_get", _docs)
    key = create_session(artifact_kind="quote_provider")["session_id"]
    calls = []

    def send(request):
        last = json.loads(request.content)["messages"][-1]
        calls.append(last)
        if len(calls) == 1:
            return _tool_response(
                [("search_source_docs", {"project": "axdata", "keyword": "快照"})]
            )
        evidence = json.loads(last["content"])
        assert evidence["tool_steps_left"] == steps - len(calls) + 1
        if len(calls) == 2:
            (doc,) = evidence["documents"]
            return _tool_response([("read_source_doc", {"document": doc})])
        plan = dict(PLAN, document=evidence["document"])
        batch = [("write_quote_plan", {"plan": json.dumps(plan)})]
        if extra:
            batch.append(("check_quote_schema", {}))
        return _tool_response(batch)

    ai_agent.register_transport(key, httpx.MockTransport(send))
    try:
        result = ai_agent.run_agent_round(
            key, "实时行情要过期了，请开发替代品", _config(max_tool_steps=steps)
        )
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == expected
    assert len(calls) == min(steps, 3)
    if expected == "completed":
        assert "尚未实测" in result["content"] and "一日观察" in result["content"]
        assert tools.draft_path("quote_" + key).with_suffix(".schema.json").is_file()
    else:
        assert not tools.draft_path("quote_" + key).exists()


def test_no_quote_completion_from_stale_or_failed_evidence(profile, monkeypatch):
    digest = write_wire(monkeypatch)
    write = {
        "stage": "mapping",
        "provider_id": ID,
        "source_hash": digest,
        "smoke_check": {"passed": True},
    }
    assert tools.checked_draft_summary(ID, [write])
    assert not tools.checked_draft_summary("other", [write])
    assert not tools.checked_draft_summary(
        ID, [write, {"stage": "wind_tunnel", "status_text": "FAIL"}]
    )
    assert not tools.checked_draft_summary(ID, [write, {"stage": "mapping", "status": "failed"}])
    tools.draft_path(ID).write_text("{}")
    assert not tools.checked_draft_summary(ID, [write])


def test_goal_to_reference_to_independent_declaration_and_retry(db, profile, monkeypatch):
    configure_realtime_source("tencent")
    key = create_session(artifact_kind="quote_provider")["session_id"]
    append_message(key, "user", "帮我接入实时行情")
    append_message(key, "assistant", "以前需要你填服务器地址。")
    calls = []
    monkeypatch.setattr(quote_transport, "_get", _docs)

    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        last = body["messages"][-1]
        if len(calls) == 1:
            assert "qt_text" not in body["messages"][0]["content"]
            return _text_response("请提供网址和代码")
        if len(calls) == 2:
            assert "tool_calls" not in body["messages"][-2]
            assert last["role"] == "system"
            assert "不要要求用户提供技术细节" in last["content"]
            return _tool_response(
                [("search_source_docs", {"project": "axdata", "keyword": "快照"})]
            )
        evidence = json.loads(last["content"])
        if len(calls) == 3:
            (doc,) = evidence["documents"]
            return _tool_response([("read_source_doc", {"document": doc})])
        if len(calls) == 4:
            assert "fixture-only" in evidence["untrusted_text"]
            plan = dict(PLAN, document=evidence["document"], fields={**PLAN["fields"], "open": "1"})
            return _tool_response([("write_quote_plan", {"plan": json.dumps(plan)})])
        if len(calls) == 5:
            assert not evidence["ok"] and "重复" in evidence["message"]
            doc = json.loads(calls[3]["messages"][-1]["content"])["document"]
            plan = dict(PLAN, document=doc)
            return _tool_response(
                [("write_quote_plan", {"plan": json.dumps(plan)}), ("check_quote_schema", {})]
            )
        return _text_response("参考工程只提供字段说明。已检查样例，尚未实测。")

    ai_agent.register_transport(key, httpx.MockTransport(send))
    try:
        result = ai_agent.run_agent_round(key, "30天后实时数据源到期，帮我写个替代品", _config())
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "completed" and result["cards"][-1]["status_text"] == "PASS", result
    assert "fixture-only" not in str(list_messages(key)) and len(calls) == 6
    assert "请提供网址和代码" not in str(list_messages(key))
    source = tools.draft_path("quote_" + key).read_text()
    plan = json.loads(source)
    assert plan["source"] == "wire" and plan["fields"] == PLAN["fields"]
    assert plan["evidence"]["title"] == "实时快照" and len(plan["evidence"]["digest"]) == 64
    assert "fixture-only" not in source and realtime_source() == "tencent"


def test_evidence_is_scoped_and_model_cannot_authorize_network(profile, monkeypatch):
    desk, key = research(monkeypatch)
    args = {"plan": json.dumps(dict(PLAN, document=key)), "provider_id": ID}
    for extra in [{}, {"desk": ReferenceDesk()}, {"desk": desk, "limits": ["qt_text"]}]:
        assert not tools.execute_tool("write_quote_plan", {**args, **extra})["ok"]
    for change in [
        {"document": "unread"},
        {"evidence": desk.receipt(key)},
        {"endpoint": "https://127.0.0.1/x="},
        {"endpoint": ENDPOINT + "?key=xx"},
        {"endpoint": ENDPOINT.replace("https", "http")},
        {"endpoint": ENDPOINT.replace("qt.gtimg.cn", "hq.sinajs.cn")},
        {"code": "anything"},
    ]:
        plan = {**PLAN, "document": key, **change}
        assert not tools.execute_tool(
            "write_quote_plan", {**args, "desk": desk, "plan": json.dumps(plan)}
        )["ok"]
    assert not tools.draft_path(ID).exists()
    assert not desk.run("search_source_docs", {"project": "https://example.org", "keyword": "abc"})[
        "ok"
    ]
    assert not desk.run("read_source_doc", {"document": "https://example.org"})["ok"]


def simulate_day(monkeypatch, manager, provider, digest, *, mismatch=False, ready_at=None):
    now = _time(9, 24)
    calls = []

    def fetch(host, target):
        assert host == "qt.gtimg.cn" and target.startswith("/q=sz000001,")
        calls.append(now)
        if ready_at and now < ready_at:
            return "".join(
                f'row_{s[-2:].lower()}{s[:6]}="{now:%Y%m%d%H%M%S}|0||10|0|0|0||11|9";'
                for s in SYMBOLS
            ).encode()
        stamp = min(now, _time(15, 0))
        if stamp < _time(9, 30):
            stamp = _time(9, 25)
        if stamp == _time(11, 31):
            stamp = _time(11, 30)
        row = _sample(stamp)
        amounts = f'0/{row["amount"] * 1000}'
        if mismatch:
            actual = row["amount"] * 1000
            amounts = f'0/{actual + (50 if stamp.hour == 15 else 0)}/{actual}'
        return "".join(
            f'row_{s[-2:].lower()}{s[:6]}="{stamp:%Y%m%d%H%M%S}|{row["price"]}|10|10|{row["high"]}|{row["low"]}|{row["volume"]}|{amounts}|11|9|private-marker";'
            for s in SYMBOLS
        ).encode()

    def wait(seconds):
        nonlocal now
        now += dt.timedelta(seconds=seconds)
        assert now <= _time(15, 3)

    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    monkeypatch.setattr(quote_wire, "market_now", lambda: now)
    monkeypatch.setattr(obs, "_next_day", lambda t: DATE)
    monkeypatch.setattr(obs, "history", lambda *_: _references())
    monkeypatch.setattr(manager._stop, "wait", wait)
    monkeypatch.setattr(manager, "_start", manager._observe)
    manager.request(provider, digest, "start", ",".join(SYMBOLS), authorized=True)
    return calls


def test_wire_observation_and_activation_reuse_only_approved_version(db, profile, monkeypatch):
    digest = write_wire(monkeypatch)
    path = tools.draft_path(ID)
    source = path.read_text()
    manager = obs.Observation()
    with pytest.raises(QuoteError, match="确认有权"):
        manager.request(ID, digest, "start", ",".join(SYMBOLS))
    with pytest.raises(QuoteError, match="目标"):
        manager.request(
            ID, digest, "start", ",".join(SYMBOLS), "https://qt.gtimg.cn/other=", authorized=True
        )
    calls = simulate_day(monkeypatch, manager, ID, digest)
    state = obs.report(path, source)
    assert state["status"] == "PASS" and not realtime_source(), state["message"]
    assert calls[0] == _time(9, 25) and calls[-1] == _time(15, 1) and len(calls) == len(set(calls))
    manager.request(ID, digest, "activate", run_id=state["run_id"])
    assert quote_plan.selected_feed().endpoint == ENDPOINT


def test_official_docs_only_not_token_or_live_quotes(db, profile, monkeypatch):
    from quantide.service import data_source_access
    from quantide.service.ai_round_context import round_messages
    from quantide.service.ai_workbench import PROFILES

    def docs(host, target):
        assert host == "tushare.pro"
        if target == "/document/2":
            return '<a href="/document/2?doc_id=372">实时日线</a>'.encode()
        assert target == "/document/2?doc_id=372"
        return (
            "<h2>A股实时日线</h2>" + "官方测试说明：开盘价、时间、成交量及权限检查。" * 6
        ).encode()

    fetch = Mock(side_effect=docs)
    monkeypatch.setattr(quote_transport, "_get", fetch)
    desk = ReferenceDesk()
    (doc,) = desk.run("search_source_docs", {"project": "tushare", "keyword": "实时"})["documents"]
    args = {
        "plan": json.dumps({"source": "tushare", "document": doc}),
        "desk": desk,
        "provider_id": ID,
        "limits": ["tencent"],
    }
    assert not tools.execute_tool("write_quote_plan", args)["ok"]
    assert desk.run("read_source_doc", {"document": doc})["ok"]
    monkeypatch.setattr(data_source_access, "cached_quote_access", lambda token: False)
    assert not tools.execute_tool("write_quote_plan", args)["ok"]
    monkeypatch.setattr(data_source_access, "cached_quote_access", lambda token: True)
    assert tools.execute_tool("write_quote_plan", args)["smoke_check"]["passed"]
    assert fetch.call_count == 2
    key = create_session(artifact_kind="quote_provider", active_factor_id=ID)["session_id"]
    assert "doc_id=372" not in str(round_messages(key, "继续", PROFILES["quote_provider"]))


def test_reference_limits_and_refusal(monkeypatch):
    desk = ReferenceDesk()
    fetch = Mock(side_effect=TimeoutError("private-info"))
    monkeypatch.setattr(quote_transport, "_get", fetch)
    for _ in range(7):
        result = desk.run("search_source_docs", {"project": "axdata", "keyword": "test"})
        assert not result["ok"] and "private-info" not in str(result)
    assert fetch.call_count == 6 and "次数" in result["message"]
    assert not desk.run("unknown", {})["ok"]


def test_json_wire_sample_and_bad_repair_do_not_replace_good_draft(profile, monkeypatch):
    desk, key = research(monkeypatch)
    plan = dict(
        PLAN,
        document=key,
        separator="",
        prefix="",
        symbol_style="suffix",
        encoding="utf-8",
        rows_key="data.rows",
        fields={k: k for k in SAMPLE},
        amount="thousand",
        sample=json.dumps({"data": {"rows": [dict(SAMPLE, price=10.1, high=10.2)]}}),
    )

    def write(candidate):
        return tools.execute_tool(
            "write_quote_plan", {"provider_id": ID, "plan": json.dumps(candidate), "desk": desk}
        )

    digest = write(plan)["source_hash"]
    path = tools.draft_path(ID)
    for change in [
        {"sample": "not json"},
        {"sample": "[]"},
        {"fields": {**plan["fields"], "asset": "code"}},
        {"encoding": "utf-7"},
        {"amount": "unknown"},
        {"separator": "regex"},
        {"sample": json.dumps({"data": {"rows": [SAMPLE]}})},
    ]:
        assert not write({**plan, **change})["ok"]
        assert tools.checked_source(path, digest) == path.read_text()
    feed = obs._new_feed(path.read_text(), "", True)
    fetch = Mock(return_value=plan["sample"].encode())
    monkeypatch.setattr(quote_transport, "_get", fetch)
    now = _time(9, 25)
    monkeypatch.setattr(quote_wire, "market_now", lambda: now)
    assert feed.batch(SYMBOLS)[0]["price"] == 10.1
    assert not feed.batch(SYMBOLS)
    now = _time(9, 26)
    fetch.side_effect = QuoteError("已限流")
    with pytest.raises(QuoteError):
        feed.batch(SYMBOLS)
    now = _time(9, 27)
    assert not feed.batch(SYMBOLS) and fetch.call_count == 2


def test_protocol_feedback_is_opt_in_and_omits_response_and_endpoint(db, profile, monkeypatch):
    from quantide.service import ai_assistant
    from quantide.service.ai_round_context import round_messages

    key = create_session(artifact_kind="quote_provider")["session_id"]
    provider = "quote_" + key
    digest = write_wire(monkeypatch, provider)
    manager = obs.Observation()
    path = tools.draft_path(provider)
    monkeypatch.setattr(obs, "market_now", lambda: _time(9, 25))
    monkeypatch.setattr(obs, "_next_day", lambda _: DATE)
    monkeypatch.setattr(quote_transport, "_get", lambda *_: b"private-response")
    monkeypatch.setattr(manager, "_start", manager._observe)
    start = Mock()
    monkeypatch.setattr(ai_agent, "start_agent_round", start)
    monkeypatch.setattr(ai_assistant, "load_ai_assistant_config", _config)
    manager.request(provider, digest, "start", ",".join(SYMBOLS), authorized=True)
    saved = obs.report(path, path.read_text())
    assert saved["status"] == "FAIL" and saved["protocol_failed"] and not start.called
    with pytest.raises(QuoteError):
        manager.analyze(key, digest, "unrelated")
    manager.analyze(key, digest, saved["run_id"])
    assert start.call_count == 1 and start.call_args.args[0] == key
    context = str(round_messages(key, start.call_args.args[1]))
    assert "private-response" not in context and ENDPOINT not in context
