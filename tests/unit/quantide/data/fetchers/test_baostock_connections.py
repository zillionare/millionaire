"""Offline evidence for single-socket use and quota accounting across BaoStock routes."""

import datetime as dt
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import baostock as bs
import baostock.common.context as sdk
import pytest

from quantide.data.datasets.builtin import BAOSTOCK_PROVIDER
from quantide.data.datasets.errors import RateLimitedError
from quantide.data.datasets.ports import DatasetRequest
from quantide.data.fetchers import baostock_budget as budget
from quantide.data.fetchers import baostock_minute as source
from quantide.data.fetchers.baostock_session import baostock_batch
from quantide.service.baostock_usage import read_local_usage

DAY = dt.date(2026, 12, 25)
SH = "600000.SH"
SZ = "000001.SZ"


class _Clock:
    now = dt.datetime.combine(DAY, dt.time(10))

    def sleep(self, delay):
        self.now += dt.timedelta(seconds=delay)


def _response(code="0", message=""):
    return SimpleNamespace(error_code=code, error_msg=message, next=lambda: False)


@pytest.fixture
def vendor(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(budget, "market_now", lambda: clock.now)
    monkeypatch.setattr(budget, "time", clock)
    monkeypatch.setattr(source, "time", clock)
    monkeypatch.setattr(source, "get_app_config_dir", lambda: tmp_path)
    monkeypatch.setattr(sdk, "default_socket", None, raising=False)
    opens, closes, queries = [], [], []

    def login():
        assert sdk.default_socket is None
        opens.append(clock.now)
        sdk.default_socket = Mock()
        return _response()

    def logout():
        closes.append(clock.now)
        # Simulate the SDK returning on a receive error before socket.close().
        return _response("10002007")

    def query(*args, **kwargs):
        queries.append(clock.now)
        return _response()

    monkeypatch.setattr(bs, "login", login)
    monkeypatch.setattr(bs, "logout", logout)
    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    return SimpleNamespace(
        clock=clock,
        opens=opens,
        closes=closes,
        queries=queries,
        path=tmp_path / "baostock-budget.json",
    )


def test_minute_batches_reuse_and_pace_both_sessions_and_queries(vendor):
    fetcher = source.BaostockMinuteFetcher()
    fetcher.fetch_many([SH, SZ] * 17, DAY, DAY)
    assert len(vendor.opens) == len(vendor.closes) == 2
    assert vendor.opens[1] - vendor.closes[0] >= dt.timedelta(seconds=2)
    assert len(vendor.queries) == 34
    for start, end in zip(vendor.queries, vendor.queries[1:]):
        assert end - start >= dt.timedelta(milliseconds=250)
    assert sdk.default_socket is None
    assert read_local_usage(vendor.path, now=vendor.clock.now).used_today == 38
    source.BaostockMinuteFetcher().fetch_minute_bars(SZ, DAY, DAY)
    assert vendor.opens[2] - vendor.closes[1] >= dt.timedelta(seconds=2)


def test_failed_login_closes_socket_before_retry_and_blacklist_stops_batch(vendor, monkeypatch):
    socket = Mock()
    attempts = []

    def login():
        assert sdk.default_socket is None
        sdk.default_socket = socket
        attempts.append(vendor.clock.now)
        if len(attempts) == 1:
            return _response("10002007", "recv error")
        return _response("10001011", "access denied")

    monkeypatch.setattr(bs, "login", login)
    with pytest.raises(source.BaostockThrottledError, match="10001011"):
        source.BaostockMinuteFetcher().fetch_many([SH, SZ], DAY, DAY)
    assert socket.close.call_count == 2
    assert attempts[1] - attempts[0] >= dt.timedelta(seconds=2)
    with pytest.raises(RateLimitedError):
        BAOSTOCK_PROVIDER.read_bars_30m(DatasetRequest(dataset="bars:30m", assets=(SH,)))
    assert len(attempts) == 2 and not vendor.queries


def test_dataset_and_sync_share_total_cap_including_handshakes(vendor, monkeypatch):
    monkeypatch.setattr(budget, "DAILY_CAP", 4)
    fields = "date time code open high low close volume amount".split()

    def query(code, *args, **kwargs):
        row = [str(DAY), "20261225100000000", code, "6", "7", "5", "6", "100", "600"]
        return SimpleNamespace(
            error_code="0",
            fields=fields,
            next=iter([True, False]).__next__,
            get_row_data=lambda: row,
        )

    monkeypatch.setattr(bs, "query_history_k_data_plus", query)
    request = DatasetRequest(dataset="bars:30m", assets=(SH, SZ), start=str(DAY), end=str(DAY))
    frame = BAOSTOCK_PROVIDER.read_bars_30m(request)
    assert frame["asset"].to_list() == [SH, SZ]
    assert frame["volume"].to_list() == [1, 1]
    assert frame["amount"].to_list() == pytest.approx([0.6, 0.6])
    with pytest.raises(source.BaostockThrottledError, match="预算"):
        source.BaostockMinuteFetcher().fetch_minute_bars(SH, DAY, DAY)
    assert len(vendor.opens) == 1


def test_next_page_blacklist_is_not_treated_as_a_complete_result(vendor, monkeypatch):
    from baostock.common import contants

    result = _response()
    result.data = [["x"]] * contants.BAOSTOCK_PER_PAGE_COUNT
    result.cur_row_num = len(result.data)

    def next_page():
        result.error_code = "10001011"
        return False

    result.next = next_page
    monkeypatch.setattr(bs, "query_history_k_data_plus", lambda *args, **kwargs: result)
    with pytest.raises(source.BaostockThrottledError, match="黑名单"):
        source.BaostockMinuteFetcher().fetch_minute_bars(SH, DAY, DAY)
    assert json.loads(vendor.path.read_text())["used"] == 2
    assert sdk.default_socket is None


def test_cancelled_batch_releases_lock_for_waiting_fetcher(vendor):
    waiting = threading.Event()

    def other():
        waiting.set()
        source.BaostockMinuteFetcher().fetch_minute_bars(SZ, DAY, DAY)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(RuntimeError, match="cancel"):
            with baostock_batch():
                source.BaostockMinuteFetcher().fetch_minute_bars(SH, DAY, DAY)
                future = pool.submit(other)
                assert waiting.wait(3)
                assert len(vendor.opens) == 1
                raise RuntimeError("cancel")
        future.result(timeout=5)
    assert len(vendor.opens) == len(vendor.closes) == 2
    assert sdk.default_socket is None


def test_daily_batch_yields_and_closes_even_on_early_logout(vendor, monkeypatch):
    from quantide.data.fetchers.baostock_daily import BaostockDailyFetcher

    monkeypatch.setattr(bs, "query_daily_adjust_factor", lambda **kwargs: _response())
    days = [DAY - dt.timedelta(days=i) for i in range(33)]
    frame, errors = BaostockDailyFetcher().fetch_adjust_factor(days)
    assert frame.empty and not errors
    assert len(vendor.opens) == len(vendor.closes) == 2
    assert vendor.opens[1] - vendor.closes[0] >= dt.timedelta(seconds=2)
    assert sdk.default_socket is None


def test_second_profile_cannot_take_user_lock_in_a_different_process(vendor, tmp_path, monkeypatch):
    import subprocess
    import sys
    from quantide.data.fetchers import baostock_session

    first = source.BaostockMinuteFetcher()
    monkeypatch.setattr(source, "get_app_config_dir", lambda: tmp_path / "other-profile")
    second = source.BaostockMinuteFetcher()
    assert first._budget.path != second._budget.path
    child = """
import sys
from filelock import FileLock, Timeout
try:
    with FileLock(sys.argv[1], timeout=0):
        print('available')
except Timeout:
    print('held')
"""

    def probe():
        return subprocess.check_output(
            [sys.executable, "-B", "-c", child, baostock_session.user_socket_lock().lock_file],
            text=True,
            timeout=15,
        ).strip()

    for fetcher in (first, second):
        with fetcher._session():
            assert probe() == "held"
        assert probe() == "available"


def test_sdk_page_failure_stops_at_actual_page_boundary(vendor, monkeypatch):
    from baostock.common import contants
    from baostock.data.resultset import ResultData
    from baostock.util import socketutil

    result = ResultData()
    result.error_code = "0"
    result.data = [["row"]] * contants.BAOSTOCK_PER_PAGE_COUNT
    result.cur_page_num = "1"
    result.msg_type = contants.MESSAGE_TYPE_LOGIN_REQUEST
    result.msg_body = contants.MESSAGE_SPLIT.join(["query", "anonymous", "1", "2000"])
    send = Mock(return_value="")
    monkeypatch.setattr(socketutil, "send_msg", send)
    fetcher = source.BaostockMinuteFetcher()
    with pytest.raises(ConnectionError, match="翻页"):
        fetcher._read_rows(result)
    send.assert_called_once()
    assert fetcher.requests_today == 1


def test_explicit_ban_survives_year_change_and_stale_forms_cannot_reconnect(vendor, monkeypatch):
    login = Mock(return_value=_response("10001011", "blocked"))
    monkeypatch.setattr(bs, "login", login)
    with pytest.raises(source.BaostockThrottledError, match="10001011"):
        source.BaostockMinuteFetcher().fetch_minute_bars(SH, DAY, DAY)
    vendor.clock.now += dt.timedelta(days=30)
    fetcher = source.BaostockMinuteFetcher()
    blocked = read_local_usage(vendor.path, now=vendor.clock.now)
    assert blocked.blacklist_id and not blocked.blocked_until
    with pytest.raises(source.BaostockThrottledError, match="暂停"):
        fetcher.fetch_minute_bars(SZ, DAY, DAY)
    assert login.call_count == 1

    login.return_value = _response("10002007", "network")
    with pytest.raises(source.BaostockThrottledError, match="网络"):
        fetcher.verify_release(blocked.blacklist_id)
    assert login.call_count == 2
    with pytest.raises(source.BaostockThrottledError, match="失效"):
        fetcher.verify_release(blocked.blacklist_id)
    assert login.call_count == 2
    current = read_local_usage(vendor.path, now=vendor.clock.now)
    assert current.blacklist_id
    login.return_value = _response()
    fetcher.verify_release(current.blacklist_id)
    assert not read_local_usage(vendor.path, now=vendor.clock.now).blacklist_id
    assert not vendor.queries
    with pytest.raises(source.BaostockThrottledError, match="失效"):
        fetcher.verify_release(current.blacklist_id)
    assert login.call_count == 3
    fetcher.fetch_minute_bars(SZ, DAY, DAY)
    assert len(vendor.queries) == 1


def test_legacy_ban_does_not_auto_login_after_deadline(vendor):
    vendor.path.write_text(
        json.dumps(
            {
                "day": "2026-12-24",
                "year": 2026,
                "used": 6,
                "freezes": 3,
                "blocked_until": "2026-12-25T09:00:00",
            }
        )
    )
    with pytest.raises(source.BaostockThrottledError, match="黑名单"):
        source.BaostockMinuteFetcher().fetch_minute_bars(SH, DAY, DAY)
    assert not vendor.opens
    assert read_local_usage(vendor.path, now=vendor.clock.now).blacklist_id


def test_logout_ban_keeps_verification_locked(vendor, monkeypatch):
    fetcher = source.BaostockMinuteFetcher()
    fetcher._budget.freeze(blacklisted=True)
    monkeypatch.setattr(bs, "logout", lambda: _response("10001011"))
    key = fetcher._budget.status()["blacklist_id"]
    with pytest.raises(source.BaostockThrottledError, match="10001011"):
        fetcher.verify_release(key)
    assert sdk.default_socket is None
    assert fetcher._budget.status()["blacklist_id"] != key
    with pytest.raises(source.BaostockThrottledError, match="暂停"):
        fetcher.fetch_minute_bars(SZ, DAY, DAY)
    assert len(vendor.opens) == 1
