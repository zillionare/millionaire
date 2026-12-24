"""Workshop acceptance regressions: old histories, phase updates and long diagnostics."""

from unittest.mock import Mock

import lxml.html
from fasthtml.common import to_xml

from quantide.service.ai_progress import MODEL_BUDGET_STOP
from quantide.service.ai_studio_store import (
    append_message,
    create_session,
    get_session,
    update_session,
)
from quantide.web.pages.studio_cards import card
from tests.e2e.support.system_settings_session import system_settings_e2e_session
from tests.unit.quantide.web.test_ai_pages import FORM


def test_long_smoke_error_is_plain_text_with_collapsed_details():
    message = "RuntimeError: DatasetRequest_fields=['dataset','markets'] ;; SCHEMAS[bars:1d]_type=DatasetSchema ;; helpers_err=<i>bad suffix</i>"
    item = {
        "stage": "generate",
        "status": "done",
        "smoke_check": {"passed": False, "stage": "ImportError", "message": message},
    }
    tree = lxml.html.fromstring(to_xml(card(item, "session", "", 7)))
    assert "请移除调试代码" in tree.text_content() and "done" not in tree.text_content()
    (detail,) = tree.xpath('.//details[@id="smoke-details-7"]')
    assert "open" not in detail.attrib and not detail.xpath(".//i")
    assert detail.xpath(".//pre")[0].text_content() == message.replace(" ;; ", "\n")


def test_sidebar_poll_tracks_background_session_without_replacing_rename_form(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        session_id = create_session("后台")["session_id"]
        current = create_session("前台")["session_id"]
        phase = {session_id: "思考中"}
        monkeypatch.setattr(
            "quantide.web.pages.studio_status.session_phase", lambda key: phase.get(key, "")
        )
        page = lxml.html.fromstring(client.get("/factors/studio/?session_id=" + current).text)
        target = "studio-status-" + session_id
        status = page.get_element_by_id(target)
        assert status.get("data-busy") == "true" and "思考中" in status.text_content()
        versions = []
        for step in ["风洞校验中", "计算 IC 中", ""]:
            phase[session_id] = step
            if not step:
                update_session(session_id, status="completed")
            result = client.get(
                f"/factors/studio/sessions/{current}/panel", headers={"HX-Request": "true"}
            )
            tree = lxml.html.fromstring(result.text)
            item = tree.get_element_by_id(target)
            assert item.get("hx-swap-oob") == "outerHTML" and not tree.xpath(
                './/input[@name="title"]'
            )
            assert (step or "已完成") in item.text_content()
            assert item.get("data-busy") == ("true" if step else "false")
            versions.append(tree.xpath("//*[@data-version]/@data-version")[0])
        assert len(set(versions)) == 3


def test_budget_recovery_only_rechecks_the_bound_factor(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session("旧会话")["session_id"]
        url = f"/factors/studio/sessions/{key}"
        wind = {
            "stage": "wind_tunnel",
            "factor_id": "vol_shrink",
            "status": "failed",
            "budget_limited": True,
        }
        append_message(key, "assistant", "预算不足", step_cards=[wind])
        append_message(key, "assistant", "解释", step_cards=[{"stage": "understand"}])
        update_session(key, status="completed")
        panel = client.get(url + "/panel").text
        assert "重新运行风洞" in panel and "继续自动修复" not in panel
        start = Mock()
        monkeypatch.setattr("quantide.web.pages.factors_studio.start_agent_round", start)
        client.post(url + "/messages", data={"retry_wind": "other"}, follow_redirects=False)
        start.assert_not_called()
        client.post(url + "/messages", data={"retry_wind": "vol_shrink"}, follow_redirects=False)
        assert start.call_count == 1 and start.call_args.kwargs == {"retry_wind": True}
        append_message(
            key,
            "assistant",
            MODEL_BUDGET_STOP,
            step_cards=[
                {**wind, "status": "passed", "status_text": "PASS", "budget_limited": False},
                {
                    "stage": "study",
                    "factor_id": "vol_shrink",
                    "status": "done",
                    "results": [{"holding_days": 1}],
                },
                {"stage": "error", "message": MODEL_BUDGET_STOP},
            ],
        )
        update_session(key, status="failed")
        panel = client.get(url + "/panel").text
        assert "研究已完成" in panel and "无需修复因子" in panel
        assert "继续自动修复" not in panel and "重新运行风洞" not in panel
        assert get_session(key)["status"] == "failed"


def test_provider_repairs_use_the_right_artifact_and_realtime_history_is_redirected():
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        for kind, name in [("data_provider", "历史数据源"), ("strategy", "策略")]:
            key = create_session(artifact_kind=kind, active_factor_id="test_item")["session_id"]
            update_session(key, status="failed")
            url = f"/factors/studio/sessions/{key}/panel"
            panel = client.get(url).text
            assert f"继续修复当前{name}" in panel and "继续修复当前因子" not in panel
            if kind == "data_provider":
                append_message(key, "user", "请接替腾讯 30 天试用")
                append_message(key, "user", "继续修复当前因子")
                panel = client.get(url).text
                assert "新建实时行情源会话" in panel and "继续自动修复" not in panel


def test_user_right_and_one_phase_for_thread_sidebar_and_repairs(monkeypatch):
    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="strategy")["session_id"]
        url = f"/factors/studio/sessions/{key}/panel"
        append_message(
            key,
            "assistant",
            "旧轮次",
            step_cards=[{"stage": "error", "status": "failed", "title": "本轮停止"}],
        )
        append_message(key, "user", "继续检查")
        status = Mock(return_value="思考中")
        monkeypatch.setattr("quantide.web.pages.studio_status.session_phase", status)
        for step in range(3):
            status.reset_mock()
            if step:
                append_message(
                    key,
                    "assistant",
                    "",
                    step_cards=[
                        {"stage": "repair", "title": f"自动修复第 {i} 轮", "status": "running"}
                        for i in range(1, step + 1)
                    ],
                )
            page = lxml.html.fromstring(client.get(url, headers={"HX-Request": "true"}).text)
            status.assert_called_once_with(key)
            assert page.xpath("//div[text()='你' and contains(@style,'text-align:right')]")
            cell = page.get_element_by_id("studio-current-step")
            assert "思考中" in cell.text_content()
            assert "思考中" in page.get_element_by_id("studio-status-" + key).text_content()
            assert "状态：思考中" in page.text_content()
            assert "本轮停止" not in page.text_content() and "running" not in page.text_content()
            if step:
                assert f"第 {step + 1} 轮" in cell.text_content()
                assert "open" not in page.get_element_by_id("studio-completed-steps").attrib
        update_session(key, status="failed")
        status.return_value = ""
        html = client.get(url).text
        assert "studio-current-step" not in html and "状态：失败" in html
        assert "running" not in html and "第 2 轮校验" in html


def test_quote_ui_no_code_review_or_cli_and_no_activation_without_day(monkeypatch):
    from quantide.config.realtime_source import realtime_source
    from quantide.providers.quote_plan import binding
    from quantide.service import ai_quote_tools as tools
    from quantide.service import quote_observation as obs
    from tests.unit.quantide.service.test_quote_workshop import (
        ENDPOINT,
        SOURCE,
        _references,
        _replay,
    )

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="quote_provider")["session_id"]
        url = f"/factors/studio/sessions/{key}"
        args = {"provider_id": "quote_" + key, "plan": SOURCE}
        before = realtime_source()
        import json

        invalid = json.dumps({**json.loads(SOURCE), "volume": "shares"})
        refused = tools.execute_tool("write_quote_plan", {**args, "plan": invalid})
        assert not refused["smoke_check"]["passed"]
        assert "安排一日观察" not in client.get(url + "/panel").text
        assert tools.execute_tool("write_quote_plan", args)["smoke_check"]["passed"]
        assert "安排一日观察" in client.get(url + "/panel").text
        checked = tools.execute_tool("check_quote_schema", args)
        digest = checked["fingerprint"]
        html = client.get(url + "/panel").text
        assert "安排一日观察" in html and "审查" not in html and "quote-provider" not in html
        defaults = lxml.html.fromstring(html).xpath('//textarea[@name="symbols"]')[0].text
        assert defaults.count(".SH") == defaults.count(".SZ") == 6
        assert len(obs._symbols(defaults)) == 12 and "发送给 AI 分析" not in html
        data = {"fingerprint": digest, "action": "activate", "run_id": "abc"}
        client.post(url + "/observation", data=data)
        assert realtime_source() == before
        path = tools.draft_path(args["provider_id"])
        state = _replay()
        state.update(
            fingerprint=digest,
            status="WAITING",
            message="等日线",
            run_id="abc",
            identity=binding(path.read_text(), ENDPOINT),
            endpoint=ENDPOINT,
        )
        obs._save(path, state)
        assert "日线同步完成后自动对照" in client.get(url + "/panel").text
        assert "发送给 AI 分析" not in client.get(url + "/panel").text
        monkeypatch.setattr(obs, "history", lambda d, s: _references())
        client.post(url + "/observation", data={**data, "action": "compare"})
        assert "下次启动使用此行情源" in client.get(url + "/panel").text
        assert "发送给 AI 分析" not in client.get(url + "/panel").text
        assert realtime_source() == before
        client.post(url + "/observation", data=data)
        assert realtime_source() == "workshop"
        assert "已选用" in client.get(url + "/panel").text


def test_manual_comparison_allows_retry_in_same_session_for_unit_error(monkeypatch):
    import json
    import threading

    import httpx

    from quantide.config.realtime_source import realtime_source
    from quantide.providers.quote_plan import binding
    from quantide.service import ai_agent
    from quantide.service import ai_quote_tools as tools
    from quantide.service import quote_observation as obs
    from tests.unit.quantide.service.test_ai_workbench import _text_response
    from tests.unit.quantide.service.test_quote_workshop import (
        ENDPOINT,
        SOURCE,
        _references,
        _replay,
    )

    received = threading.Event()
    release = threading.Event()
    requests = []

    def model(request):
        requests.append(json.loads(request.content))
        received.set()
        release.wait(10)
        return _text_response("已分析两市的差异，请核对供应商的成交量单位。")

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        before = realtime_source()
        key = create_session(artifact_kind="quote_provider")["session_id"]
        provider = "quote_" + key
        update_session(key, active_factor_id=provider)
        monkeypatch.setitem(ai_agent._TRANSPORTS, key, httpx.MockTransport(model))
        url = f"/factors/studio/sessions/{key}"
        route = url + "/observation"
        args = {"provider_id": provider, "plan": SOURCE}
        digest = tools.execute_tool("write_quote_plan", args)["source_hash"]
        path = tools.draft_path(provider)
        state = dict(
            _replay(),
            fingerprint=digest,
            status="FAIL",
            message="快照错误",
            run_id="batch1",
            identity=binding(path.read_text(), ENDPOINT),
            endpoint=ENDPOINT,
        )
        obs._save(path, state)
        send = dict(action="analyze", fingerprint=digest, run_id="batch1", message="fake_data")
        assert "发送给 AI 分析" not in client.get(url + "/panel").text
        client.post(route, data=send)
        state["status"] = "WAITING"
        obs._save(path, state)
        refs = _references()
        refs["000001.SZ"]["volume"] = 43500
        refs["600000.SH"]["close"] = 10.12
        refs["600009.SH"]["amount"] = None
        monkeypatch.setattr(obs, "history", lambda d, s: refs)
        client.post(route, data={**send, "action": "compare"})
        html = client.get(url + "/panel").text
        assert "重试 AI 修复" in html and "下次启动使用此行情源" not in html
        assert "确认接入并保留风险提示" not in html
        assert "成交量（手） 435.0/43500" in html and "收盘价 10.1/10.12" in html
        assert "1 只尚无法核实" in html
        client.post(route, data={**send, "run_id": "old"})
        client.post(route, data={**send, "fingerprint": "old"})
        assert not requests
        try:
            assert client.post(route, data=send, follow_redirects=False).status_code == 303
            assert received.wait(5)
            worker = ai_agent._ROUND_THREADS[key]
            prompt = requests[0]["messages"][-1]["content"]
            assert "2026-06-01" in prompt and "2 只与历史日线不一致" in prompt
            assert "600000.SH：close 10.1/10.12" in prompt
            assert "000001.SZ：volume 435.0/43500" in prompt
            assert "容差" in prompt and "当前方案" in requests[0]["messages"][0]["content"]
            assert all(x not in str(requests) for x in (ENDPOINT, FORM["api_key"], "fake_data"))
            assert "重试 AI 修复" not in client.get(url + "/panel").text
            client.post(route, data=send)
            assert ai_agent._ROUND_THREADS[key] is worker and ai_agent.is_session_running(key)
        finally:
            release.set()
            if thread := ai_agent._ROUND_THREADS.get(key):
                thread.join(5)
        assert len(requests) == 1 and get_session(key)["status"] == "completed"
        assert "已分析两市的差异" in client.get(url + "/panel").text
        assert obs.report(path, path.read_text())["status"] == "FAIL"
        assert realtime_source() == before


def test_wire_sync_automatically_repairs_replays_and_schedules_observation(monkeypatch):
    import json
    import threading

    import httpx

    from quantide.providers import quote_transport
    from quantide.service import ai_agent, ai_quote_tools
    from quantide.service import quote_observation as obs
    from quantide.web.pages import studio_quotes
    from tests.unit.quantide.service.test_ai_workbench import _tool_response
    from tests.unit.quantide.service.test_quote_replay import UNIT_PATCH
    from tests.unit.quantide.service.test_source_harness import simulate_day, write_wire

    received, release = threading.Event(), threading.Event()

    def model(request):
        received.set()
        release.wait(5)
        return _tool_response([("write_quote_plan", {"plan": json.dumps(UNIT_PATCH)})])

    def buttons(html):
        return {b.text_content().strip() for b in lxml.html.fromstring(html).xpath("//button")}

    with system_settings_e2e_session() as fixture:
        client = fixture.client
        client.post("/system/ai/save", data=FORM)
        key = create_session(artifact_kind="quote_provider")["session_id"]
        provider = "quote_" + key
        update_session(key, active_factor_id=provider)
        url = f"/factors/studio/sessions/{key}"
        monkeypatch.setitem(ai_agent._TRANSPORTS, key, httpx.MockTransport(model))
        monkeypatch.setattr(obs, "observation", obs.Observation())
        monkeypatch.setattr(studio_quotes, "observation", obs.observation)
        monkeypatch.setattr(obs.observation, "_start", lambda p, src, state: obs._save(p, state))
        digest = write_wire(monkeypatch, provider)
        manager = obs.Observation()
        simulate_day(monkeypatch, manager, provider, digest, mismatch="units", feedback=True)
        path = ai_quote_tools.draft_path(provider)
        state = obs.report(path, path.read_text())
        network = Mock(side_effect=AssertionError("unexpected quote request"))
        monkeypatch.setattr(quote_transport, "_get", network)
        try:
            assert received.wait(5) and state["auto_feedback_sent"]
            panel = client.get(url + "/panel").text
            assert "首次接收 09:25:00" in panel and f"已留存 {state['frames']} 批" in panel
            assert "private-marker" not in panel and "重试 AI 修复" not in buttons(panel)
            assert "安排一日观察" not in buttons(panel)
        finally:
            release.set()
            if thread := ai_agent._ROUND_THREADS.get(key):
                thread.join(5)
        panel = client.get(url + "/panel").text
        assert "与原交易日未复权日线一致" in panel and "安排一日观察" not in buttons(panel)
        repaired = obs.report(path, path.read_text())
        assert repaired["status"] == "SCHEDULED" and repaired["run_id"] != state["run_id"]
        assert "下次启动使用此行情源" not in buttons(panel) and not network.called
        assert "恢复本次观察" in buttons(panel)
        start = Mock()
        monkeypatch.setattr(obs.observation, "_start", start)
        form = dict(action="resume", fingerprint=repaired["fingerprint"])
        client.post(url + "/observation", data={**form, "run_id": state["run_id"]})
        start.assert_not_called()
        client.post(url + "/observation", data={**form, "run_id": repaired["run_id"]})
        start.assert_called_once_with(path, path.read_text(), repaired)
