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
)
from tests.unit.quantide.service.test_quote_workshop import (
    profile as profile,
)

ID = "quote_harness"
PAGE_URL = "https://docs.example.org/guide.html"
PAGE = (
    "<!doctype html><html><h1>腾讯财经实时快照</h1><pre>install-external-package</pre><script>bad()</script>"
    + (
        "<p>fixture-only:开盘价、涨停价、跌停价、成交量与累计成交额，仅供参考，不是原始报文。</p>"
        * 4
    )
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
    assert host == "docs.example.org"
    assert path in ("/guide.html", "/AxData/interfaces/quotes.html")
    return PAGE.encode()


def _public_resolver(host, port):
    return ("93.184.216.34",)


def read_user_page(monkeypatch, url=PAGE_URL):
    fetch = Mock(side_effect=_docs)
    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(
        "quantide.service.source_references.validate_public_url",
        lambda target: "93.184.216.34",
    )
    desk = ReferenceDesk(approved_urls=(url,))
    detail = desk.run("read_user_source_url", {"url": url})
    assert detail["ok"] and "fixture-only" in detail["untrusted_text"]
    # Script blocks are stripped; <pre> code blocks from repository docs are
    # retained as untrusted reference so the model can read upstream examples.
    assert "bad()" not in str(detail) and "install-external-package" in detail["untrusted_text"]
    assert fetch.call_count == 1
    return desk, detail["document"]


def write_wire(monkeypatch, provider=ID):
    result = tools.execute_tool(
        "write_quote_plan",
        {"provider_id": provider, "plan": json.dumps(PLAN)},
    )
    assert result["smoke_check"]["passed"], result
    return result["source_hash"]


@pytest.mark.parametrize(("steps", "extra"), [(1, False), (2, False), (2, True), (3, True)])
def test_quote_last_step_requires_current_checked_draft(db, profile, monkeypatch, steps, extra):
    monkeypatch.setattr(quote_transport, "_get", _docs)
    key = create_session(artifact_kind="quote_provider")["session_id"]
    calls = []

    def send(request):
        last = json.loads(request.content)["messages"][-1]
        calls.append(last)
        if len(calls) == 1:
            return _tool_response([("write_quote_plan", {"plan": json.dumps(PLAN)})])
        evidence = json.loads(last["content"])
        assert evidence["tool_steps_left"] == steps - len(calls) + 1
        batch = [("check_quote_schema", {})]
        if extra and len(calls) == 2:
            batch.insert(0, ("write_quote_plan", {"plan": json.dumps(PLAN)}))
        return _tool_response(batch)

    ai_agent.register_transport(key, httpx.MockTransport(send))
    try:
        result = ai_agent.run_agent_round(
            key, "实时行情要过期了，请开发替代品", _config(max_tool_steps=steps)
        )
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "failed"
    assert len(calls) <= steps
    if tools.draft_path("quote_" + key).exists():
        assert not tools.checked_draft_summary("quote_" + key, [])


def test_quote_check_pass_at_last_step_allows_one_summary_turn(db, profile):
    key = create_session(artifact_kind="quote_provider")["session_id"]
    calls = []

    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return _tool_response([("write_quote_plan", {"plan": json.dumps(PLAN)})])
        if len(calls) == 2:
            return _tool_response([("check_quote_schema", {})])
        last = body["messages"][-1]
        assert last["role"] == "tool" and last["name"] == "check_quote_schema"
        assert json.loads(last["content"])["status"] == "PASS"
        return _text_response("离线通过，请安排一日观察。")

    ai_agent.register_transport(key, httpx.MockTransport(send))
    try:
        result = ai_agent.run_agent_round(
            key, "实时行情要过期了，请开发替代品", _config(max_tool_steps=2)
        )
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "completed", result
    assert result["content"] == "离线通过，请安排一日观察。"
    assert len(calls) == 3


def test_no_quote_completion_from_stale_or_failed_evidence(profile, monkeypatch):
    digest = write_wire(monkeypatch)
    write = {
        "stage": "mapping",
        "provider_id": ID,
        "source_hash": digest,
        "smoke_check": {"passed": True},
    }
    assert not tools.checked_draft_summary(ID, [write])
    assert not tools.checked_draft_summary("other", [write])
    assert not tools.checked_draft_summary(
        ID, [write, {"stage": "wind_tunnel", "status_text": "FAIL"}]
    )
    assert not tools.checked_draft_summary(ID, [write, {"stage": "mapping", "status": "failed"}])
    tools.draft_path(ID).write_text("{}")
    assert not tools.checked_draft_summary(ID, [write])


def test_goal_to_independent_declaration_and_retry(db, profile, monkeypatch):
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
            bad = dict(PLAN, fields={**PLAN["fields"], "open": "1"})
            return _tool_response([("write_quote_plan", {"plan": json.dumps(bad)})])
        result = json.loads(last["content"])
        if len(calls) == 3:
            assert not result["ok"] and "重复" in result["message"]
            return _tool_response(
                [("write_quote_plan", {"plan": json.dumps(PLAN)}), ("check_quote_schema", {})]
            )
        assert result["status"] == "PASS"
        return _text_response("尚未实测，请安排一日观察。")

    ai_agent.register_transport(key, httpx.MockTransport(send))
    try:
        result = ai_agent.run_agent_round(key, "30天后实时数据源到期，帮我写个替代品", _config())
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "completed" and len(calls) == 4, result
    assert "请提供网址和代码" not in str(list_messages(key))
    source = tools.draft_path("quote_" + key).read_text()
    plan = json.loads(source)
    assert plan["source"] == "wire" and plan["fields"] == PLAN["fields"]
    assert "evidence" not in plan and realtime_source() == "tencent"


def test_declaration_is_not_a_verdict_and_model_cannot_authorize_network(profile, monkeypatch):
    monkeypatch.setattr(quote_transport, "_get", _docs)
    desk, key = read_user_page(monkeypatch)
    args = {"plan": json.dumps(PLAN), "provider_id": ID}
    for change in [
        {"evidence": desk.receipt(key)},
        {"document": key},
        {"endpoint": "https://127.0.0.1/x="},
        {"endpoint": ENDPOINT + "?key=xx"},
        {"endpoint": ENDPOINT.replace("https", "http")},
        {"endpoint": ENDPOINT.replace("qt.gtimg.cn", "evil.example")},
        {"code": "anything"},
    ]:
        plan = {**PLAN, **change}
        assert not tools.execute_tool("write_quote_plan", {**args, "plan": json.dumps(plan)})["ok"]
    assert not tools.draft_path(ID).exists()
    assert not ReferenceDesk(approved_urls=(PAGE_URL,)).run("unknown", {})["ok"]
    assert not ReferenceDesk().run("read_user_source_url", {"url": PAGE_URL})["ok"]
    # Reading a page is not evidence: an offline PASS cannot complete without observation.
    assert tools.execute_tool("write_quote_plan", args)["smoke_check"]["passed"]
    assert not tools.checked_draft_summary(
        ID,
        [
            {
                "stage": "mapping",
                "provider_id": ID,
                "source_hash": write_wire(monkeypatch),
                "smoke_check": {"passed": True},
            }
        ],
    )


def simulate_day(
    monkeypatch, manager, provider, digest, *, mismatch=False, ready_at=None, feedback=False
):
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
        volume = row["volume"]
        amounts = f"0/{row['amount'] * 1000}"
        if mismatch == "units":
            # Both totals scaled together keep VWAP valid. Only the independent
            # daily reference exposes the wrong columns in this declaration.
            actual = row["amount"] * 1000
            amounts = f"{volume}/{actual * 100}/{actual}"
            volume *= 100
        elif mismatch:
            actual = row["amount"] * 1000
            amounts = f"0/{actual + (50 if stamp.hour == 15 else 0)}/{actual}"
        return "".join(
            f'row_{s[-2:].lower()}{s[:6]}="{stamp:%Y%m%d%H%M%S}|{row["price"]}|10|10|{row["high"]}|{row["low"]}|{volume}|{amounts}|11|9|private-marker";'
            for s in SYMBOLS
        ).encode()

    def wait(seconds):
        nonlocal now
        now += dt.timedelta(seconds=seconds)
        assert now <= _time(15, 35)

    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    monkeypatch.setattr(quote_wire, "market_now", lambda: now)
    monkeypatch.setattr(obs, "_next_day", lambda t: DATE)
    monkeypatch.setattr(obs, "history", lambda *_: _references())
    monkeypatch.setattr(manager._stop, "wait", wait)
    monkeypatch.setattr(manager, "_start", manager._observe)
    if not feedback:
        monkeypatch.setattr(manager, "_auto_feedback", lambda path, state: None)
    manager.request(provider, digest, "start", ",".join(SYMBOLS), authorized=True)
    manager._on_sync_completed({"completed": True})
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


def test_tushare_requires_local_permission_not_document_evidence(db, profile, monkeypatch):
    from quantide.service import data_source_access
    from quantide.service.ai_round_context import round_messages
    from quantide.service.ai_workbench import PROFILES

    fetch = Mock(side_effect=AssertionError("no document fetch"))
    monkeypatch.setattr(quote_transport, "_get", fetch)
    args = {
        "plan": json.dumps({"source": "tushare"}),
        "provider_id": ID,
        "limits": ["tencent"],
    }
    monkeypatch.setattr(data_source_access, "cached_quote_access", lambda token: False)
    assert not tools.execute_tool("write_quote_plan", args)["ok"]
    monkeypatch.setattr(data_source_access, "cached_quote_access", lambda token: True)
    assert tools.execute_tool("write_quote_plan", args)["smoke_check"]["passed"]
    assert not fetch.called
    key = create_session(artifact_kind="quote_provider", active_factor_id=ID)["session_id"]
    context = str(round_messages(key, "继续", PROFILES["quote_provider"]))
    assert "read_user_source_url" in context and "search_source_docs" not in context


def test_reference_limits_and_refusal(monkeypatch):
    fetch = Mock(side_effect=TimeoutError("private-info"))
    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(
        "quantide.service.source_references.validate_public_url", lambda u: "93.184.216.34"
    )
    desk = ReferenceDesk(approved_urls=(PAGE_URL,))
    for _ in range(11):
        result = desk.run("read_user_source_url", {"url": PAGE_URL})
        assert not result["ok"] and "private-info" not in str(result)
    assert fetch.call_count == 10 and "次数" in result["message"]
    assert not desk.run("unknown", {})["ok"]


def test_reference_desk_allows_same_repository_documents_and_sources(monkeypatch):
    body = ("# Reference implementation\n" + "protocol fields documented here " * 8).encode()
    fetch = Mock(return_value=body)
    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(
        "quantide.service.source_references.validate_public_url",
        lambda target: "93.184.216.34",
    )
    desk = ReferenceDesk(approved_urls=("https://github.com/org/repo",))
    for url in (
        "https://github.com/org/repo",
        "https://github.com/org/repo/tree/main/src",
        "https://raw.githubusercontent.com/org/repo/main/README.md",
        "https://api.github.com/repos/org/repo/contents/src",
    ):
        result = desk.run("read_user_source_url", {"url": url})
        assert result["ok"], (url, result)
        assert "Reference implementation" in result["untrusted_text"]
        assert "protocol fields documented here" in result["untrusted_text"]
    for url in (
        "https://github.com/org/other",
        "https://raw.githubusercontent.com/other/repo/main/a.py",
        "https://api.github.com/repos/org/other/contents/",
        "https://evil.example/a",
        "https://github.com/org/repo/../other",
        "https://raw.githubusercontent.com/org/repo/main/../other/a.py",
        "https://api.github.com/repos/org/repo/contents/../../other",
    ):
        result = desk.run("read_user_source_url", {"url": url})
        assert not result["ok"], (url, result)
        assert "确认" in result["message"] or "资料" in result["message"]
    assert fetch.call_count == 4


def test_reference_desk_allows_same_host_directory_only(monkeypatch):
    body = ('{"columns": "documented reference fields", "note": "' + "x" * 120 + '"}').encode()
    fetch = Mock(return_value=body)
    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(
        "quantide.service.source_references.validate_public_url",
        lambda target: "93.184.216.34",
    )
    desk = ReferenceDesk(approved_urls=("https://docs.example.com/api/index.html",))
    allowed = desk.run("read_user_source_url", {"url": "https://docs.example.com/api/bars.html"})
    assert allowed["ok"] and "documented reference fields" in allowed["untrusted_text"]
    for url in (
        "https://docs.example.com/admin/secret",
        "https://evil.example/api/bars.html",
        "https://docs.example.org/api/bars.html",
        "https://docs.example.com/api/../admin/secret",
    ):
        assert not desk.run("read_user_source_url", {"url": url})["ok"], url
    assert fetch.call_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        b"import json\n\nUPSTREAM_URL = 'https://api.example.com/quotes'\n"
        + b"# field notes\n" * 8,
        b'{"name": "contents", "entries": [{"name": "quotes.py", "type": "file"}], '
        b'"path": "src/quotes.py", "note": "upstream snapshot field protocol reference"}\n',
    ],
)
def test_reference_desk_reads_non_html_payloads_without_heading_markup(monkeypatch, payload):
    fetch = Mock(return_value=payload)
    monkeypatch.setattr(quote_transport, "_get", fetch)
    monkeypatch.setattr(
        "quantide.service.source_references.validate_public_url",
        lambda target: "93.184.216.34",
    )
    url = "https://raw.githubusercontent.com/org/repo/main/src/quotes.py"
    desk = ReferenceDesk(approved_urls=("https://github.com/org/repo",))
    result = desk.run("read_user_source_url", {"url": url})
    assert result["ok"], result
    expected = " ".join(payload.decode("utf-8", errors="replace").split())[:12000]
    assert result["untrusted_text"] == expected
    assert fetch.call_count == 1


def test_json_wire_sample_and_bad_repair_do_not_replace_good_draft(profile, monkeypatch):
    plan = dict(
        PLAN,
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
            "write_quote_plan", {"provider_id": ID, "plan": json.dumps(candidate)}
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


def test_protocol_feedback_is_automatic_and_omits_response_and_endpoint(db, profile, monkeypatch):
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
    assert saved["status"] == "FAIL" and saved["protocol_failed"] and saved["auto_feedback_sent"]
    with pytest.raises(QuoteError):
        manager.analyze(key, digest, "unrelated")
    manager._auto_feedback(path, saved)
    assert start.call_count == 1 and start.call_args.args[0] == key
    context = str(round_messages(key, start.call_args.args[1]))
    assert "private-response" not in context and ENDPOINT not in context
