"""Deleting a conversation never deletes or reauthorizes a developed artifact."""

import sqlite3
import threading
from pathlib import Path
from unittest.mock import Mock

import lxml.html
import pytest

from quantide.config.realtime_source import workshop_choice
from quantide.config.settings import get_factor_dir, get_strategy_dir
from quantide.data.datasets.registry import provider_dir
from quantide.service import ai_agent, ai_quote_tools, quote_observation
from quantide.service.ai_studio_store import (
    append_message,
    create_session,
    delete_session,
    get_session,
    list_messages,
    list_sessions,
)
from tests.e2e.support.system_settings_session import system_settings_e2e_session
from tests.unit.quantide.service.test_quote_workshop import ENDPOINT, SOURCE, _references, _replay
from tests.unit.quantide.web.test_ai_pages import FORM

STUDIO = "/factors/studio/"


def test_delete_only_confirmed_session_preserving_files_and_other_conversations(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        keep = create_session("当前会话")["session_id"]
        append_message(keep, "user", "保留此消息")
        for kind, folder in [
            ("factor", get_factor_dir()),
            ("strategy", get_strategy_dir()),
            ("data_provider", provider_dir()),
        ]:
            target = Path(folder) / "kept_artifact.py"
            assert target.resolve().is_relative_to(fixture.app_config_dir.parent.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# existing plugin")
            sid = create_session("删除我", artifact_kind=kind, active_factor_id=target.stem)[
                "session_id"
            ]
            append_message(sid, "assistant", "只删除本会话", step_cards=[{"stage": "generate"}])
            action = f"{STUDIO}sessions/{sid}/delete"
            html = client.get(f"{STUDIO}?session_id={keep}").text
            (form,) = lxml.html.fromstring(html).xpath(f"//form[@action='{action}']")
            assert "window.confirm" in form.get("onsubmit") and "会保留" in form.get("onsubmit")
            assert form.xpath(".//button[@name='confirm']/@value") == [sid]
            assert form.xpath(".//input[@name='active_id']/@value") == [keep]
            client.post(action, data={"confirm": keep})
            assert get_session(sid) and list_messages(sid)
            result = client.post(
                action, data={"confirm": sid, "active_id": keep}, follow_redirects=False
            )
            assert (
                result.status_code == 303
                and result.headers["location"] == f"{STUDIO}?session_id={keep}"
            )
            assert get_session(sid) is None and list_messages(sid) == []
            assert target.read_text() == "# existing plugin"
            assert list_messages(keep)[0]["content"] == "保留此消息"
            assert client.post(action, data={"confirm": sid}).status_code == 200
            assert "会话不存在" in client.get(f"{STUDIO}sessions/{sid}/panel").text
            with pytest.raises(KeyError):
                append_message(sid, "assistant", "过期回复")
            assert not list_messages(sid)
        response = client.post(f"{STUDIO}sessions/{keep}/delete", data={"confirm": keep})
        assert "暂无会话" in response.text and not list_sessions()
        assert not lxml.html.fromstring(response.text).xpath("//*[@id='studio-thread']/@hx-get")
        assert client.get(f"{STUDIO}?session_id={keep}").status_code == 200 and not list_sessions()
        start = Mock()
        monkeypatch.setattr("quantide.web.pages.factors_studio.start_agent_round", start)
        client.post(STUDIO + "sessions", data={"message": "从空白页开始"})
        (first,) = list_sessions()
        start.assert_called_once_with(first["session_id"], "从空白页开始")


def test_delete_rolls_back_both_tables_on_failure(db):
    key = create_session()["session_id"]
    append_message(key, "user", "保留")
    db.execute(
        "CREATE TEMP TRIGGER no_delete BEFORE DELETE ON ai_studio_sessions "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    try:
        with pytest.raises(sqlite3.IntegrityError, match="refused"):
            delete_session(key)
        assert get_session(key) and list_messages(key)[0]["content"] == "保留"
    finally:
        db.execute("DROP TRIGGER no_delete")


def test_running_or_cancelling_agent_and_live_sampler_cannot_be_deleted(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="quote_provider")["session_id"]
        url = f"{STUDIO}sessions/{key}/delete"
        event = threading.Event()
        with monkeypatch.context() as patch:
            patch.setitem(ai_agent._ACTIVE, key, event)
            for _ in range(2):
                assert "请先停止 AI" in client.post(url, data={"confirm": key}).text
                assert get_session(key)
                event.set()
        with monkeypatch.context() as patch:
            job = quote_observation.observation
            patch.setattr(job, "_path", ai_quote_tools.draft_path("quote_" + key))
            patch.setattr(job, "_thread", threading.current_thread())
            assert "暂停一日观察" in client.post(url, data={"confirm": key}).text
            assert get_session(key)
            other = create_session()["session_id"]
            client.post(f"{STUDIO}sessions/{other}/delete", data={"confirm": other})
            assert not get_session(other)


def test_deleted_quote_chat_can_reuse_verified_mapping_without_restoring_messages(monkeypatch):
    from quantide.providers.quote_plan import binding
    from quantide.service import quote_observation as obs

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="quote_provider")["session_id"]
        append_message(key, "user", "只在旧会话中")
        provider = "quote_" + key
        result = ai_quote_tools.execute_tool(
            "write_quote_plan", {"provider_id": provider, "plan": SOURCE}
        )
        path = ai_quote_tools.draft_path(provider)
        state = dict(
            _replay(),
            fingerprint=result["source_hash"],
            run_id="original",
            endpoint=ENDPOINT,
            identity=binding(path.read_text(), ENDPOINT),
        )
        monkeypatch.setattr(obs, "history", lambda *_: _references())
        obs._compare(state)
        obs._save(path, state)
        url = f"{STUDIO}sessions/{key}"
        data = {"fingerprint": state["fingerprint"], "action": "activate", "run_id": "original"}
        client.post(url + "/observation", data=data)
        selected = workshop_choice()
        assert selected["identity"] == state["identity"] and not obs.saved_plans()
        response = client.post(url + "/delete", data={"confirm": key})
        assert "保留的行情方案" in response.text and provider in obs.saved_plans()
        assert not get_session(key) and not list_messages(key)
        assert (
            workshop_choice() == selected and obs.report(path, path.read_text())["status"] == "PASS"
        )
        route = STUDIO + "quotes/reopen"
        client.post(route, data={"provider_id": "../not_a_plan"})
        assert not list_sessions()
        for _ in range(2):
            page = client.post(route, data={"provider_id": provider})
            assert "已选用" in page.text and "只在旧会话中" not in page.text
            (new,) = list_sessions()
            assert new["session_id"] != key and new["active_factor_id"] == provider
            assert not list_messages(new["session_id"]) and not obs.saved_plans()
        request = Mock()
        monkeypatch.setattr(obs.observation, "request", request)
        client.post(url + "/observation", data=data)
        request.assert_not_called()
        client.post(f"{STUDIO}sessions/{new['session_id']}/observation", data=data)
        assert request.call_args.args[0] == provider


def test_step_snapshots_follow_the_respective_request_before_ai_answer():
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="quote_provider")["session_id"]
        for i in (1, 2):
            text = f"第{i}条输入"
            append_message(key, "user", text)
            cards = [
                {"stage": "understand", "title": "理解需求", "request": text, "status": "done"}
            ]
            append_message(key, "assistant", "", step_cards=cards)
            cards.append({"stage": "mapping", "title": f"第{i}步生成行情方案", "status": "done"})
            append_message(key, "assistant", f"第{i}次回答", step_cards=cards)
        append_message(key, "assistant", "追加说明")
        for url in (f"{STUDIO}?session_id={key}", f"{STUDIO}sessions/{key}/panel"):
            page = lxml.html.fromstring(client.get(url).text)
            text = page.text_content()
            assert len(page.xpath('//*[@data-step="understand"]')) == 2
            assert text.count("第1条输入") == text.count("第2条输入") == 1
            assert text.index("第1条输入") < text.index("理解需求") < text.index("第1次回答")
            assert (
                text.index("第2条输入")
                < text.rindex("理解需求")
                < text.index("第2步生成行情方案")
                < text.index("第2次回答")
                < text.index("追加说明")
            )
            assert "理解需求" not in text[text.index("追加说明") :]


def test_old_tencent_request_can_prepare_text_mapping_without_a_model_or_network(monkeypatch):
    from quantide.providers import quote_transport
    from quantide.config.tencent_trial import trial_status

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="quote_provider")["session_id"]
        url = f"{STUDIO}sessions/{key}"
        append_message(key, "user", "我们需要自行开发基于腾讯财经爬虫的实时数据。")
        append_message(key, "assistant", "请提供中转服务")
        append_message(key, "user", "确认有授权，可以爬取")
        before = trial_status()
        http = Mock(side_effect=AssertionError("offline only"))
        monkeypatch.setattr(quote_transport, "_get", http)
        assert "自动生成替代方案" in client.get(url + "/panel").text
        page = client.post(url + "/observation", data={"action": "prepare_text"})
        assert "自动生成替代方案" not in page.text and "安排一日观察" in page.text
        assert "qt.gtimg.cn" not in page.text and 'name="authorized"' in page.text
        assert "qt_text" in ai_quote_tools.draft_path("quote_" + key).read_text()
        digest = lxml.html.fromstring(page.text).xpath('//input[@name="fingerprint"]/@value')[0]
        page = client.post(
            url + "/observation",
            data={
                "action": "start",
                "fingerprint": digest,
                "endpoint": "https://quotes.example.org/q=",
            },
        )
        assert "请先确认有权" in page.text
        assert trial_status() == before and not http.called


def test_unnamed_replacement_from_default_composer_and_existing_session(monkeypatch):
    from quantide.providers.quote_plan import binding
    from quantide.service.quote_day import DEFAULT_SYMBOLS
    from tests.unit.quantide.service.test_quote_workshop import DATE

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        text = "millionaire 给的实时数据源 30 天后要过期，请帮我写一个替代品"
        start = Mock()
        monkeypatch.setattr("quantide.web.pages.factors_studio.start_agent_round", start)
        original = create_session(active_factor_id="keep_me")["session_id"]
        for route in ("sessions", f"sessions/{original}/messages"):
            page = client.post(STUDIO + route, data={"message": text})
            key, message = start.call_args.args
            assert message == text and key != original and key in str(page.url)
            assert get_session(key)["artifact_kind"] == "quote_provider"
        assert get_session(original)["active_factor_id"] == "keep_me"
        assert not list_messages(original)
        append_message(key, "user", text)
        append_message(key, "assistant", "请告诉我供应商")
        route = f"{STUDIO}sessions/{key}/observation"
        page = client.post(route, data={"action": "prepare_auto"})
        dom = lxml.html.fromstring(page.text)
        assert "安排一日观察" in page.text and "沪深各 6 只" in page.text
        assert not dom.xpath('//input[@name="endpoint" and @required]')
        assert not dom.xpath('//details[@id="quote-settings" and @open]')
        assert "qt.gtimg.cn" not in page.text
        form = {
            "fingerprint": dom.xpath('//input[@name="fingerprint"]/@value')[0],
            "action": "start",
            "symbols": dom.xpath('//textarea[@name="symbols"]')[0].text,
        }
        schedule = Mock()
        monkeypatch.setattr(quote_observation.observation, "_start", schedule)
        monkeypatch.setattr(quote_observation, "_next_day", lambda _: DATE)
        assert "请先确认有权" in client.post(route, data=form).text
        schedule.assert_not_called()
        client.post(route, data={**form, "authorized": "yes"})
        path, source, state = schedule.call_args.args
        assert path == ai_quote_tools.draft_path("quote_" + key)
        assert state["symbols"] == sorted(DEFAULT_SYMBOLS)
        assert state["endpoint"] == "https://qt.gtimg.cn/q="
        assert state["identity"] == binding(source, state["endpoint"])
        assert not workshop_choice()
