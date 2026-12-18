"""Upgrade prompts must follow the actual deployment, not a newer unrelated run."""

from types import SimpleNamespace

from fasthtml.common import to_xml

from quantide.service.strategy_runtime import strategy_runtime_manager as manager
from quantide.web.pages import retest_notice


def test_paper_retest_follows_source_and_does_not_change_state(monkeypatch):
    def runtime(source, *, account="sim1", mode="paper", status="running"):
        return SimpleNamespace(
            portfolio_id=account,
            mode=mode,
            status=status,
            strategy_name="Example",
            source_backtest_portfolio_id=source,
        )

    rows = {
        "active": runtime("original"),
        "other": runtime("newer", account="sim2"),
        "live": runtime("live-source", mode="live"),
        "ended": runtime("stopped-source", status="stopped"),
    }
    monkeypatch.setattr(manager, "_strategy_runtimes", rows)
    seen = []
    monkeypatch.setattr(retest_notice, "_reason", lambda pid: seen.append(pid) or "撮合规则已更新")
    html = to_xml(retest_notice.paper_retest_notices("sim1"))
    assert seen == ["original"]
    assert "/strategy/backtest/original" in html and "撮合规则已更新" in html
    assert rows["active"].status == "running"
    monkeypatch.setattr(retest_notice, "_reason", lambda pid: "")
    assert retest_notice.paper_retest_notices("sim1") is None
