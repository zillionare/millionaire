"""Permission evidence must be specific, bounded, retryable and credential-safe."""

import datetime
import json
from types import SimpleNamespace

import pytest

from quantide.service import data_source_access as access
from tests.init_access_support import AccessClient


def test_required_history_checks_include_st_limits_and_pipeline_dependencies():
    client = AccessClient()
    report = access.check_tushare_access("secret", "2024-01-02", client=client)
    assert report["history_ready"]
    assert not report["realtime_ready"]
    assert {row["endpoint"] for row in report["checks"]} == access.REQUIRED | {
        "stk_mins",
        "rt_k",
        "rt_min",
    }
    assert len(client.calls) == 12
    assert "secret" not in json.dumps(report)
    assert all(
        params.get("ts_code", "000001.SZ") in {"000001.SZ", "000300.SH"}
        for _, params in client.calls
    )


@pytest.mark.parametrize("endpoint", ["stock_st", "stk_limit"])
def test_missing_critical_permission_is_identified_without_silently_omitting_data(endpoint):
    client = AccessClient(failures={endpoint: PermissionError("积分不足 token=do-not-echo")})
    report = access.check_tushare_access("do-not-echo", "2024-01-02", client=client)
    row = next(row for row in report["checks"] if row["endpoint"] == endpoint)
    assert row["status"] == "denied"
    assert "权限中心" in row["message"]
    assert not report["history_ready"]
    assert "do-not-echo" not in json.dumps(report)


@pytest.mark.parametrize(
    "failure,status",
    [
        (ConnectionError("network unavailable"), "unavailable"),
        (RuntimeError("每分钟访问频次受限"), "rate_limited"),
        (RuntimeError("抱歉，您每分钟最多访问该接口200次，权限详情请访问官网"), "rate_limited"),
        (RuntimeError("token无效"), "invalid_token"),
    ],
)
def test_retryable_and_auth_failures_are_not_mislabelled_as_paid_permission(failure, status):
    report = access.check_tushare_access(
        "secret", "2024-01-02", client=AccessClient(failures={"trade_cal": failure})
    )
    assert report["checks"][0]["status"] == status
    assert "提升积分" not in report["checks"][0]["message"]
    assert not report["history_ready"]


def test_empty_data_is_unconfirmed_and_realtime_field_gaps_cannot_skip_setup():
    client = AccessClient(realtime=True, empty={"stock_st"}, missing={"rt_k": {"trade_time"}})
    report = access.check_tushare_access("secret", "2024-01-02", client=client)
    rows = {row["endpoint"]: row for row in report["checks"]}
    assert rows["stock_st"]["status"] == "unconfirmed"
    assert rows["rt_k"]["status"] == "incompatible"
    assert not report["history_ready"]
    assert not report["realtime_ready"]


def test_cache_is_bound_to_token_range_source_and_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "ensure_app_config_dir", lambda: tmp_path)
    client = AccessClient(realtime=True)
    monkeypatch.setattr(access, "create_probe_client", lambda token: client)
    state = SimpleNamespace(
        tushare_token="secret", history_start_date=datetime.date(2024, 1, 2), data_source="tushare"
    )
    report = access.ensure_access_report(state)
    assert access.load_access_report(state) == report
    assert "secret" not in (tmp_path / "data-source-check.json").read_text(encoding="utf-8")
    state.tushare_token = "changed"
    assert access.load_access_report(state) is None
    state.tushare_token = "secret"
    report["checked_at"] = (
        datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)
    ).isoformat()
    (tmp_path / "data-source-check.json").write_text(json.dumps(report), encoding="utf-8")
    assert access.load_access_report(state) is None


def test_probe_does_not_persist_sdk_token(monkeypatch):
    created = []
    monkeypatch.setattr(access.ts, "pro_api", lambda **kw: created.append(kw) or AccessClient())
    monkeypatch.setattr(access.ts, "set_token", lambda *args: pytest.fail("SDK token write"))
    access.check_tushare_access("secret", "2024-01-02")
    assert created == [{"token": "secret", "timeout": 5}]


def test_force_recheck_observes_account_upgrade_with_same_token(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "ensure_app_config_dir", lambda: tmp_path)
    client = AccessClient(failures={"stock_st": PermissionError("权限不足")})
    monkeypatch.setattr(access, "create_probe_client", lambda token: client)
    state = SimpleNamespace(
        tushare_token="secret", history_start_date=datetime.date(2024, 1, 2), data_source="tushare"
    )
    assert not access.ensure_access_report(state)["history_ready"]
    client.failures.clear()
    assert not access.ensure_access_report(state)["history_ready"]
    assert access.ensure_access_report(state, force=True)["history_ready"]


class _BaoFetcher:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def fetch_calendar(self, _start):
        if self.fail:
            raise ConnectionError("offline")
        return [1]

    def fetch_stock_list(self):
        return [{"asset": "600001.SH"}]


def test_baostock_access_is_token_free_and_reports_history_only(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "ensure_app_config_dir", lambda: tmp_path)
    state = SimpleNamespace(
        tushare_token="must-not-be-used",
        history_start_date=datetime.date(2024, 1, 2),
        data_source="baostock",
    )
    report = access.ensure_access_report(state, force=True, fetcher=_BaoFetcher())
    assert report["source"] == "baostock"
    assert report["history_ready"] is True
    assert report["realtime_ready"] is False
    assert report["fingerprint"] == access.access_fingerprint("", state.history_start_date, "baostock")
    assert "must-not-be-used" not in json.dumps(report)


def test_baostock_access_failure_is_redacted(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "ensure_app_config_dir", lambda: tmp_path)
    state = SimpleNamespace(
        tushare_token="",
        history_start_date=datetime.date(2024, 1, 2),
        data_source="baostock",
    )
    report = access.ensure_access_report(state, force=True, fetcher=_BaoFetcher(fail=True))
    assert report["history_ready"] is False
    assert report["checks"][0]["status"] == "unavailable"


def test_stk_mins_probe_rejects_trial_account_after_two_free_calls():
    class _TrialClient(AccessClient):
        def __init__(self):
            super().__init__(minute=True)
            self.minute_hits = 0

        def query(self, endpoint, fields="", **params):
            if endpoint == "stk_mins":
                self.minute_hits += 1
                if self.minute_hits > 2:
                    raise RuntimeError("抱歉，您每天最多访问该接口2次")
            return super().query(endpoint, fields=fields, **params)

    class _FakeBao:
        def fetch_minute_bars(self, asset, start, end, frequency="30"):
            import pandas as pd

            return pd.DataFrame([{"date": "2024-01-02 10:00:00", "close": 10.0}])

    client = _TrialClient()
    report = access.check_tushare_access(
        "secret",
        "2024-01-02",
        client=client,
        include_minute=True,
        baostock_fetcher=_FakeBao(),
    )
    assert report["history_ready"] is True
    assert report["minute_ready"] is False
    assert report["minute_source"] == "baostock"
    assert report["minute_fallback_ready"] is True
    stk_row = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk_row["status"] == "denied"
    assert "20 次高频探测" in stk_row["message"]
    assert client.minute_hits >= 3


def test_stk_mins_probe_marks_exhausted_daily_trial_on_first_call_as_denied():
    client = AccessClient(
        failures={"stk_mins": RuntimeError("抱歉，您每天最多访问该接口2次")}
    )
    report = access.check_tushare_access("secret", "2024-01-02", client=client)
    stk_row = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk_row["status"] == "denied"
    assert report["minute_ready"] is False
    assert report["minute_source"] == "baostock"


def test_stk_mins_probe_treats_frequency_limit_as_unusable_and_routes_baostock():
    client = AccessClient(
        failures={
            "stk_mins": RuntimeError("抱歉，您访问接口(stk_mins)频率超限(1次/分钟)")
        }
    )
    report = access.check_tushare_access("secret", "2024-01-02", client=client)
    stk_row = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk_row["status"] == "denied"
    assert report["minute_ready"] is False
    assert report["minute_source"] == "baostock"


def test_stk_mins_rate_limited_report_still_routes_baostock(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "ensure_app_config_dir", lambda: tmp_path)
    monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
    monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "tok-rl")
    (tmp_path / "data-source-check.json").write_text(
        json.dumps(
            {
                "source": "tushare",
                "checked_at": "2026-12-20T15:30:14+00:00",
                "token_fingerprint": access.token_fingerprint("tok-rl"),
                "checks": [{"endpoint": "stk_mins", "status": "rate_limited"}],
            }
        ),
        encoding="utf-8",
    )
    from quantide.data.fetchers.multi import resolve_active_stages

    assert access.known_tushare_minute_denial("tok-rl") is True
    assert resolve_active_stages()["minute_bars"] == ["baostock"]


def test_stk_mins_probe_unknown_status_reports_tushare_unconfirmed():
    client = AccessClient(failures={"stk_mins": TimeoutError("network timeout")})
    report = access.check_tushare_access("secret", "2024-01-02", client=client)
    stk_row = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk_row["status"] == "unavailable"
    assert report["minute_ready"] is False
    assert report["minute_source"] == "tushare_unconfirmed"


def test_stk_mins_probe_runs_full_20_burst_calls_for_paid_account():
    client = AccessClient(minute=True)
    report = access.check_tushare_access("secret", "2024-01-02", client=client)
    stk_calls = [params for endpoint, params in client.calls if endpoint == "stk_mins"]
    assert len(stk_calls) == access.STK_MINS_PROBE_CALLS == 20
    assert len({params["end_date"] for params in stk_calls}) == 20
    assert report["minute_ready"] is True
    assert report["minute_source"] == "tushare"
    stk_row = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk_row["status"] == "ok"
    assert "20/20" in stk_row["message"]
