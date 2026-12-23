"""实时行情页面渲染测试。"""

from __future__ import annotations

import datetime

from fasthtml.common import to_xml

from quantide.web.pages.system import realtime


class _FakeQuotes:
    def __init__(self, rows=None, last=None) -> None:
        self._rows = rows or []
        self._last = last

    def status(self):
        return {
            "started": True,
            "symbols": len(self._rows),
            "messages": 3,
            "updates": len(self._rows),
            "last_received_at": self._last,
            "last_batch_at": self._last,
            "last_batch_size": len(self._rows),
        }

    def snapshot(self, query="", limit=50):
        return self._rows[:limit]


def test_realtime_content_renders_quotes(monkeypatch):
    now = datetime.datetime(2024, 1, 3, 10, 0)
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    monkeypatch.setattr(
        realtime,
        "quote_monitor",
        _FakeQuotes(
            rows=[
                {
                    "symbol": "600519.SH",
                    "name": "贵州茅台",
                    "price": 1334.0,
                    "prev_close": 1335.0,
                    "volume": 100.0,
                    "amount": 2000.0,
                    "quote_ts": now,
                    "received_at": now,
                }
            ],
            last=now,
        ),
    )
    html = to_xml(realtime._render_content(now, ""))
    assert "实时行情" in html
    assert "hx-trigger" in html
    assert "every 3s" in html
    assert "600519.SH" in html
    assert "贵州茅台" in html
    assert "实时" in html
    assert "MessageHub" not in html
    assert "查看风险事件" not in html


def test_realtime_content_empty_state(monkeypatch):
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    monkeypatch.setattr(realtime, "quote_monitor", _FakeQuotes(rows=[], last=None))
    monkeypatch.setattr(realtime, "_source_notice", lambda: "")
    html = to_xml(realtime._render_content(datetime.datetime(2024, 1, 3, 10, 0), ""))
    assert "尚未收到行情" in html and "every 3s" in html
    assert "QUANTIDE_QUOTE_PUBLISHER" not in html
    assert "查看风险事件" not in html


def test_disabled_source_explains_missing_quotes_without_polling(monkeypatch):
    monkeypatch.setattr(realtime, "realtime_source", lambda: "none")
    monkeypatch.setattr(realtime, "quote_monitor", _FakeQuotes())
    for session in (True, False):
        monkeypatch.setattr(realtime, "_is_session", lambda current, active=session: active)
        monkeypatch.setattr(realtime, "_latest_snapshot_rows", lambda query: ([], None))
        html = to_xml(realtime._render_content(datetime.datetime(2024, 1, 3, 10), ""))
        assert "未启用实时行情" in html and "历史行情查询不受影响" in html
        assert "每分钟" not in html and "every 3s" not in html
        assert "请稍后刷新" not in html and "中断" not in html


def test_realtime_filter_survives_polling(monkeypatch):
    """轮询时必须携带筛选输入，避免下一次刷新覆盖用户输入。"""
    now = datetime.datetime(2024, 1, 3, 10, 0)
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    monkeypatch.setattr(
        realtime,
        "quote_monitor",
        _FakeQuotes(
            rows=[
                {
                    "symbol": "600519.SH",
                    "name": "贵州茅台",
                    "price": 1334.0,
                    "prev_close": 1335.0,
                    "volume": 100.0,
                    "amount": 2000.0,
                    "quote_ts": now,
                    "received_at": now,
                }
            ],
            last=now,
        ),
    )
    html = to_xml(realtime._render_content(now, "600519"))
    assert 'value="600519"' in html
    assert 'id="realtime-filter"' in html
    assert 'hx-include="#realtime-filter"' in html


def test_realtime_breadcrumb_is_left_aligned():
    from fasthtml.common import to_xml

    html = to_xml(realtime._breadcrumb())
    assert "justify-start" in html
    assert "w-fit" in html


def test_realtime_limit_badge_uses_clear_text(monkeypatch):
    now = datetime.datetime(2024, 1, 3, 10, 0)
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    monkeypatch.setattr(realtime, "quote_monitor", _FakeQuotes(rows=[], last=None))

    class _Limits:
        def limits_map(self, _dt):
            return {"600519.SH": (100.0, 120.0), "000001.SZ": (10.0, 12.0)}

    class _Stocks:
        size = 4

    monkeypatch.setattr("quantide.data.get_limit_price_store", lambda: _Limits())
    monkeypatch.setattr(realtime, "stock_list", _Stocks())
    html = to_xml(realtime._render_content(now, ""))
    assert "涨跌停价缓存：2/4（证券列表参考 50%）" in html
    assert "停牌、尚未进入交易期" in html


def test_realtime_post_market_uses_latest_persisted_snapshot(monkeypatch, tmp_path):
    """休市时忽略实时缓存，展示冻结的最近持久化快照且停止轮询。"""
    now = datetime.datetime(2024, 1, 3, 16, 0)
    monkeypatch.setattr(realtime, "_is_session", lambda current: False)
    live = {
        "symbol": "000001.SZ",
        "name": "平安银行",
        "price": 11.0,
        "prev_close": 10.0,
        "volume": 1.0,
        "amount": 1.0,
        "quote_ts": now,
        "received_at": now,
    }
    monkeypatch.setattr(realtime, "quote_monitor", _FakeQuotes(rows=[live], last=now))
    snapshots = tmp_path / "market-snapshots"
    snapshots.mkdir()
    (snapshots / "2024-01-03.json").write_text(
        """{
  "captured_at": "2024-01-03T15:00:30+08:00",
  "quotes": [
    {
      "symbol": "600519.SH",
      "name": "贵州茅台",
      "price": 1334.0,
      "prev_close": 1335.0,
      "volume": 100.0,
      "amount": 2000.0,
      "quote_ts": "2024-01-03T14:59:00+08:00",
      "received_at": "2024-01-03T15:00:00+08:00"
    }
  ]
}""",
        encoding="utf-8",
    )
    monkeypatch.setattr(realtime, "get_app_config_dir", lambda: tmp_path)
    html = to_xml(realtime._render_content(now, ""))
    assert "600519.SH" in html
    assert "贵州茅台" in html
    assert "000001.SZ" not in html
    assert "休市" in html
    assert "15:00:30" in html
    assert "30.0s" in html
    assert "hx-trigger" not in html
    assert "尚未收到行情" not in html
    assert "暂无最近行情数据" not in html


def test_freshness_uses_longer_windows_for_demo_source(monkeypatch):
    """内置演示源每 30 秒一轮，正常节奏不应显示为延迟或中断。"""
    monkeypatch.setattr(realtime, "realtime_source", lambda: "tencent")
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    now = datetime.datetime(2024, 1, 3, 10, 0)
    for seconds, expected in ((30, "实时"), (45, "实时"), (46, "延迟"), (90, "延迟"), (91, "中断")):
        last = now - datetime.timedelta(seconds=seconds)
        freshness, _, _ = realtime._freshness(now, last)
        assert freshness == expected, (seconds, freshness)


def test_freshness_keeps_original_windows_for_other_sources(monkeypatch):
    monkeypatch.setattr(realtime, "realtime_source", lambda: "tushare")
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    now = datetime.datetime(2024, 1, 3, 10, 0)
    for seconds, expected in ((15, "实时"), (16, "延迟"), (60, "延迟"), (61, "中断")):
        last = now - datetime.timedelta(seconds=seconds)
        freshness, _, _ = realtime._freshness(now, last)
        assert freshness == expected, (seconds, freshness)


def test_realtime_freshness_window_follows_demo_refresh_constant(monkeypatch):
    from quantide.providers import tencent_publisher

    monkeypatch.setattr(realtime, "realtime_source", lambda: "tencent")
    monkeypatch.setattr(tencent_publisher, "DEMO_REFRESH_SECONDS", 10.0)
    live_window, delayed_window = realtime._freshness_windows()
    assert (live_window, delayed_window) == (15.0, 30.0)


def test_realtime_lists_first_50_rows_by_default_in_session(monkeypatch):
    now = datetime.datetime(2024, 1, 3, 10, 0)
    rows = [
        {
            "symbol": f"{600000 + index:06d}.SH",
            "name": f"股票{index}",
            "price": 10.0,
            "prev_close": 9.9,
            "volume": 100.0,
            "amount": 1000.0 - index,
            "quote_ts": now,
            "received_at": now,
        }
        for index in range(60)
    ]
    monkeypatch.setattr(realtime, "_is_session", lambda current: True)
    fake = _FakeQuotes(rows=rows, last=now)
    fake.snapshot = lambda query="", limit=50: realtime.select_snapshot_rows(  # type: ignore[method-assign]
        rows, query, limit
    )
    monkeypatch.setattr(realtime, "quote_monitor", fake)
    html = to_xml(realtime._render_content(now, ""))
    assert html.count("股票") == 50
    assert "600000.SH" in html
    assert "600050.SH" not in html
    filtered = to_xml(realtime._render_content(now, "600055"))
    assert "600055.SH" in filtered


def test_post_market_snapshot_also_caps_at_50_and_supports_search(monkeypatch, tmp_path):
    import json

    from quantide.providers.tencent_publisher import IMPORTANT_INDICES  # noqa: F401

    now = datetime.datetime(2024, 1, 3, 16, 0)
    quotes = [
        {
            "symbol": f"{600000 + index:06d}.SH",
            "name": f"股票{index}",
            "price": 10.0,
            "prev_close": 9.9,
            "volume": 100.0,
            "amount": 1000.0 - index,
            "quote_ts": "2024-01-03T15:00:00+08:00",
            "received_at": "2024-01-03T15:00:00+08:00",
        }
        for index in range(60)
    ]
    (tmp_path / "market-snapshots").mkdir()
    (tmp_path / "market-snapshots" / "2024-01-03.json").write_text(
        json.dumps({"captured_at": "2024-01-03T15:00:30+08:00", "quotes": quotes}),
        encoding="utf-8",
    )
    monkeypatch.setattr(realtime, "_is_session", lambda current: False)
    monkeypatch.setattr(realtime, "get_app_config_dir", lambda: tmp_path)
    html = to_xml(realtime._render_content(now, ""))
    assert html.count("股票") == 50
    assert "600050.SH" not in html
    searched = to_xml(realtime._render_content(now, "600055"))
    assert "600055.SH" in searched
