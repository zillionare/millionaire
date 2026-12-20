"""User URL confirmation gate, SSRF basics and copyable safety diagnostics."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import lxml.html
import pytest

from quantide.service import ai_agent, source_references, source_url_confirm as confirm
from quantide.service import ai_provider_tools, ai_quote_tools
from quantide.service.ai_tool_support import AIToolError
from quantide.service.ai_workbench import PROFILES
from quantide.service.source_url_safety import (
    diagnose_url,
    extract_urls,
    format_diagnostic,
    redact_url,
    validate_public_url,
)
from tests.e2e.support.system_settings_session import system_settings_e2e_session
from tests.unit.quantide.service.test_ai_workbench import _config, _session
from tests.unit.quantide.web.test_ai_pages import FORM


def PREF_PLACEHOLDER():
    return PROFILES["data_provider"]


@pytest.fixture(autouse=True)
def studio_db(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.sqlite import db
    from quantide.service.ai_studio_store import ensure_ai_studio_tables

    previous = set_app_config_dir_override(tmp_path)
    db._initialized = False
    db.init(tmp_path / "app.db")
    ensure_ai_studio_tables()
    yield tmp_path
    set_app_config_dir_override(previous)


def _resolver(*addresses):
    return lambda host, port: tuple(addresses)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/docs",
        "https://10.0.0.5/docs",
        "https://172.16.3.4/docs",
        "https://192.168.1.9/docs",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/docs",
        "https://[fe80::1]/docs",
        "https://localhost/docs",
        "https://localhost./docs",
        "http://example.org/docs",
        "https://user:pass@example.org/docs",
        "https://example.org:8443/docs",
        "file:///etc/passwd",
    ],
)
def test_public_url_rejects_non_https_and_internal_targets(url):
    with pytest.raises(ValueError):
        validate_public_url(url, resolver=_resolver("93.184.216.34"))


def test_domain_resolving_to_private_address_is_rejected():
    for address in ("127.0.0.1", "10.1.2.3", "169.254.1.1", "::1", "fc00::1"):
        with pytest.raises(ValueError, match="内网"):
            validate_public_url("https://docs.example.org/a", resolver=_resolver(address))
    with pytest.raises(ValueError, match="内网"):
        validate_public_url(
            "https://docs.example.org/a", resolver=_resolver("93.184.216.34", "10.0.0.1")
        )
    assert validate_public_url(
        "https://docs.example.org/a", resolver=_resolver("93.184.216.34")
    ) == "93.184.216.34"


def test_read_user_source_url_requires_recorded_approval_and_public_target(monkeypatch):
    fetch = __import__("unittest.mock").mock.Mock(return_value=b"x" * 200)
    monkeypatch.setattr(source_references.quote_transport, "_get", fetch)
    desk = source_references.ReferenceDesk()
    result = desk.run("read_user_source_url", {"url": "https://docs.example.org/a"})
    assert not result["ok"] and "确认" in result["message"] and not fetch.called
    import quantide.service.source_url_safety as safety

    monkeypatch.setattr(
        source_references,
        "validate_public_url",
        lambda url: safety.validate_public_url(url, resolver=_resolver("127.0.0.1")),
    )
    approved = source_references.ReferenceDesk(
        approved_urls=("https://docs.example.org/a", "https://127.0.0.1/x")
    )
    ok = approved.run("read_user_source_url", {"url": "https://docs.example.org/a"})
    internal = approved.run("read_user_source_url", {"url": "https://127.0.0.1/x"})
    assert not internal["ok"] and "内网" in internal["message"] and "not" not in ok


def test_certificate_pairs_flatten_nested_rdn_tuples():
    from quantide.service.source_url_safety import _pairs

    cert = {
        "subject": ((("commonName", "docs.example.org"),), (("organizationName", "Example Inc"),)),
        "issuer": ((("commonName", "Example CA"),), (("countryName", "CN"),)),
    }
    assert _pairs(cert["subject"]) == "commonName=docs.example.org, organizationName=Example Inc"
    assert _pairs(cert["issuer"]) == "commonName=Example CA, countryName=CN"
    assert _pairs((("commonName", "flat.example.org"),)) == "commonName=flat.example.org"
    assert _pairs(()) == ""


def test_certificate_probe_reports_real_getpeercert_shape(monkeypatch):
    from quantide.service import source_url_safety as safety

    class _FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def getpeercert(self):
            return {
                "subject": ((('commonName', "docs.example.org"),),),
                "issuer": ((('commonName', "Example CA"),),),
                "notAfter": "Dec 31 2027",
            }

    class _FakeContext:
        def wrap_socket(self, raw, server_hostname):
            return _FakeSocket()

    class _FakeConnection(_FakeSocket):
        pass

    monkeypatch.setattr(safety.socket, "create_connection", lambda *a, **k: _FakeConnection())
    monkeypatch.setattr(safety.ssl, "create_default_context", lambda: _FakeContext())
    result = safety._certificate_probe("docs.example.org", "93.184.216.34")
    assert result["valid"] is True
    assert result["subject"] == "commonName=docs.example.org"
    assert result["issuer"] == "commonName=Example CA"
    assert result["not_after"] == "Dec 31 2027"


def test_diagnose_url_lists_generic_risks_and_local_facts_without_fetching():
    seen = []

    def cert(host, address, port, timeout):
        seen.append((host, address))
        return {
            "checked": True,
            "valid": True,
            "subject": "CN=docs.example.org",
            "issuer": "CN=Example CA",
            "not_after": "Dec 2027",
            "message": "通过",
        }

    result = diagnose_url(
        "https://docs.example.org/guide?token=secret",
        resolver=_resolver("93.184.216.34"),
        cert_probe=cert,
    )
    text = format_diagnostic(result)
    assert seen == [("docs.example.org", "93.184.216.34")]
    assert "token=secret" not in text and "[已隐藏查询参数]" in text
    assert "TLS 证书：校验通过" in text and "CN=docs.example.org" in text
    assert "不确定" in text or "无法替你确认" in text
    assert "谁都可以" in text or "任何人" in text
    assert "注册" in text and "恶意代码" in text
    assert "可复制给其他 AI" in text and "可能的安全隐患" in text
    secret = diagnose_url(
        "https://127.0.0.1/admin", resolver=_resolver("127.0.0.1")
    )
    assert any("读取会被拒绝" in risk for risk in secret["risks"])
    assert "127.0.0.1" in secret["url"]


def test_extract_urls_and_redact_preserve_plain_text():
    assert extract_urls("请看 https://docs.example.org/a，和 https://x.example.org/b。") == (
        "https://docs.example.org/a",
        "https://x.example.org/b",
    )
    assert redact_url("https://u:p@x.org:443/a?q=1#f") == "https://x.org/a?[已隐藏查询参数]#[已隐藏片段]"


@pytest.mark.parametrize(
    "url", ["https://example.org:abc/x", "https://example.org:99999/x"]
)
def test_malformed_port_is_reported_without_raising(url):
    """Diagnostics must not 500 on a URL whose port fails urlsplit parsing."""
    assert redact_url(url)
    result = diagnose_url(url)
    assert result["valid"] is False
    assert any("端口" in risk for risk in result["risks"])
    assert "example.org" in result["url"]


def test_url_message_waits_for_page_confirmation_before_any_model_or_tool_call(monkeypatch):
    from quantide.service import ai_url_gate
    from quantide.service.ai_studio_store import get_session

    key = _session("data_provider")
    url = "https://docs.example.org/guide"
    assert ai_url_gate.queue_confirmation(key, "data_provider", f"接入 {url}")
    assert get_session(key)["status"] == "awaiting_confirmation"
    assert confirm.pending_confirmations(key)[0]["url"] == url
    # Running a round directly with an unapproved URL never reaches the model.
    transport = httpx.MockTransport(lambda _: pytest.fail("model must not be called"))
    ai_agent.register_transport(key, transport)
    try:
        gate = ai_url_gate.url_confirmation_gate(
            SimpleNamespace(
                profile=PREF_PLACEHOLDER(),
                replay=None,
                session_id=key,
                cards=[],
            ),
            f"接入 {url}",
        )
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert gate is not None and gate["status"] == "awaiting_confirmation"
    assert get_session(key)["status"] == "awaiting_confirmation"


def test_confirmation_state_machine_approves_once_and_rejects(monkeypatch):
    key = _session("quote_provider")
    url = "https://docs.example.org/guide"
    created = confirm.request_confirmation(key, f"用 {url} 接入")
    assert created and confirm.has_pending(key)
    assert confirm.approved_urls(key) == ()
    msg, approved = confirm.approve_pending(key)
    assert msg == f"用 {url} 接入" and approved == (url,)
    assert not confirm.has_pending(key) and confirm.pending_confirmations(key) == []
    # A repeated approval cannot re-trigger old work.
    assert confirm.approve_pending(key) == ("", (url,))
    assert confirm.request_confirmation(key, f"再看 {url}") == []
    other = _session("data_provider")
    confirm.request_confirmation(other, f"读 {url}")
    assert confirm.reject_pending(other) == [url]
    assert confirm.pending_confirmations(other) == []
    assert confirm.approved_urls(other) == ()


def test_diagnose_pending_is_optional_and_never_approves():
    key = _session("data_provider")
    url = "https://docs.example.org/guide"
    confirm.request_confirmation(key, f"读 {url}")
    text = confirm.diagnose_pending(
        key, probe=lambda target: f"诊断：{target}\n- 风险提示\n"
    )
    assert "诊断：https://docs.example.org/guide" in text and "风险提示" in text
    assert confirm.has_pending(key) and confirm.approved_urls(key) == ()
    assert confirm.diagnose_pending(key, probe=lambda target: "再次诊断") == "再次诊断"


def test_web_confirmation_panel_displays_warnings_and_only_continue_reads(monkeypatch):
    from quantide.web.pages.studio_url_confirm import url_confirmation_panel

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        started = []
        monkeypatch.setattr(
            "quantide.web.pages.factors_studio.start_agent_round",
            lambda sid, text, **kw: started.append((sid, text, kw)),
        )
        created = client.post(
            "/factors/studio/sessions",
            data={"kind": "data_provider"},
            follow_redirects=False,
        )
        sid = created.headers["location"].split("session_id=")[1]
        url = "https://docs.example.org/guide"
        posted = client.post(
            f"/factors/studio/sessions/{sid}/messages",
            data={"message": f"接入 {url}"},
        )
        assert posted.status_code == 200
        page = lxml.html.fromstring(posted.text)
        panel = page.get_element_by_id("studio-url-confirm")
        text = panel.text_content()
        for phrase in ("请确认", "可能是别人伪造", "恶意代码", "如果页面要求", "中止"):
            assert phrase in text
        assert url in text and "继续，读取此网址" in text and "生成安全检查诊断" in text
        assert "继续，读取此网址" in page.text_content()
        assert not started
        assert client.get(f"/factors/studio/sessions/{sid}/panel").text.count(
            "studio-url-confirm"
        ) >= 1
        from quantide.service import source_url_confirm as state

        assert state.has_pending(sid)
        client.post(
            f"/factors/studio/sessions/{sid}/url-confirm/diagnose",
            data={},
            follow_redirects=False,
        )
        diagnosed = client.get(f"/factors/studio/?session_id={sid}").text
        assert "网址安全检查诊断" in diagnosed and "可复制" in diagnosed
        assert state.has_pending(sid)
        monkeypatch.setattr("quantide.web.pages.factors_studio.is_session_running", lambda _: False)
        client.post(
            f"/factors/studio/sessions/{sid}/url-confirm/approve",
            data={},
            follow_redirects=False,
        )
        assert started == [
            (sid, f"接入 {url}", {"resume": True})
        ]
        assert state.approved_urls(sid) == (url,) and not state.has_pending(sid)
        assert "studio-url-confirm" not in client.get(f"/factors/studio/?session_id={sid}").text


def test_web_abort_never_starts_agent_and_clears_pending(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        started = []
        monkeypatch.setattr(
            "quantide.web.pages.factors_studio.start_agent_round",
            lambda *a, **k: started.append(a),
        )
        sid = client.post(
            "/factors/studio/sessions", data={"kind": "quote_provider"}, follow_redirects=False
        ).headers["location"].split("session_id=")[1]
        client.post(
            f"/factors/studio/sessions/{sid}/messages",
            data={"message": "看 https://docs.example.org/a"},
        )
        response = client.post(
            f"/factors/studio/sessions/{sid}/url-confirm/reject", follow_redirects=False
        )
        assert response.status_code == 303 and not started
        from quantide.service.ai_studio_store import get_session

        assert get_session(sid)["status"] == "cancelled"
        assert not confirm.has_pending(sid) and confirm.approved_urls(sid) == ()


def test_agent_receives_only_approved_urls_in_desk(monkeypatch):
    key = _session("quote_provider")
    url = "https://docs.example.org/guide"
    confirm.request_confirmation(key, f"读 {url}")
    confirm.approve_pending(key)
    seen = {}

    def handler(request):
        seen["messages"] = json.loads(request.content)["messages"]
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "完成"}}]}
        )

    ai_agent.register_transport(key, httpx.MockTransport(handler))
    try:
        result = ai_agent.run_agent_round(key, "继续", _config())
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "completed"
    names = {item["function"]["name"] for item in PROFILES["quote_provider"].schemas}
    assert names == {"write_quote_plan", "check_quote_schema", "read_user_source_url"}
    assert "继续" in seen["messages"][-1]["content"]


def test_queued_url_message_keeps_original_bubble_without_duplicate_on_approve():
    from quantide.service import ai_url_gate
    from quantide.service.ai_studio_store import list_messages

    key = _session("data_provider")
    url = "https://docs.example.org/guide"
    message = f"请用 {url} 接入历史数据源"
    assert ai_url_gate.queue_confirmation(key, "data_provider", message)
    messages = list_messages(key)
    assert [(m["role"], m["content"]) for m in messages] == [("user", message)]

    def handler(request):
        body = json.loads(request.content)["messages"]
        assert [m["content"] for m in body if m["role"] == "user"] == [message]
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "已开始处理"}}]}
        )

    confirm.approve_pending(key)
    ai_agent.register_transport(key, httpx.MockTransport(handler))
    try:
        result = ai_agent.run_agent_round(key, message, _config(), resume=True)
    finally:
        ai_agent._TRANSPORTS.pop(key, None)
    assert result["status"] == "completed"
    stored = list_messages(key)
    assert [m["role"] for m in stored].count("user") == 1
    assert stored[0]["content"] == message
    assert stored[-1]["content"] == "已开始处理"


def test_aborting_a_queued_url_keeps_the_original_user_message(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        monkeypatch.setattr(
            "quantide.web.pages.factors_studio.start_agent_round",
            lambda *a, **k: pytest.fail("abort must not start the model"),
        )
        sid = client.post(
            "/factors/studio/sessions", data={"kind": "data_provider"}, follow_redirects=False
        ).headers["location"].split("session_id=")[1]
        message = "请看 https://docs.example.org/a 的说明"
        page = client.post(f"/factors/studio/sessions/{sid}/messages", data={"message": message})
        assert page.text.count(message) >= 1 and "studio-url-confirm" in page.text
        client.post(
            f"/factors/studio/sessions/{sid}/url-confirm/reject", data={}, follow_redirects=False
        )
        from quantide.service.ai_studio_store import list_messages

        stored = list_messages(sid)
        assert stored[0]["role"] == "user" and stored[0]["content"] == message
        assert any("已中止" in row["content"] for row in stored if row["role"] == "assistant")
        after = client.get(f"/factors/studio/?session_id={sid}").text
        assert message in after and "已中止" in after
