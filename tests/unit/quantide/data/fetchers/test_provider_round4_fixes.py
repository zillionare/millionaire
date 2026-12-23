"""Round-4 provider fixes: auth classification, log redaction, minute samples, token snapshots.

Covers review items 4, 5 and 6 of
``.louke/project/reviews/2026-12-08/V06-ACCEPTANCE-BATCH1-ROUND4-REVIEW.md``.
All checks are offline; credentials are test placeholders only.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest
from loguru import logger

from quantide.data.fetchers.budget import (
    DataSourceErrorKind,
    SourceSyncError,
    classify_source_error,
    raise_if_auth_exception,
)


# ---------------------------------------------------------------------------
# Item 4: auth classification is exact, not a stock-code substring
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("600401.SH: 每日试用次数已用完", DataSourceErrorKind.QUOTA_EXHAUSTED),
        ("600401.SH 权限不足", DataSourceErrorKind.PERMISSION_DENIED),
        ("401 Unauthorized", DataSourceErrorKind.AUTH_ERROR),
        ("HTTP 401", DataSourceErrorKind.AUTH_ERROR),
        ("status=401 error=invalid", DataSourceErrorKind.AUTH_ERROR),
        ("invalid token", DataSourceErrorKind.AUTH_ERROR),
        ("token无效，每天最多试用5次", DataSourceErrorKind.AUTH_ERROR),
    ],
)
def test_auth_classification_ignores_stock_codes(message: str, expected: DataSourceErrorKind) -> None:
    assert classify_source_error(message) is expected


class _HttpError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.response = SimpleNamespace(status_code=status_code)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, DataSourceErrorKind.AUTH_ERROR),
        (403, DataSourceErrorKind.PERMISSION_DENIED),
        (429, DataSourceErrorKind.RATE_LIMITED),
    ],
)
def test_structured_http_status_is_authoritative(
    status: int, expected: DataSourceErrorKind
) -> None:
    # The provider text deliberately contains a stock code so the status wins.
    assert classify_source_error(_HttpError(status, "600401.SH boom")) is expected


def test_real_requests_http_401_response_is_auth_error() -> None:
    import requests

    response = requests.Response()
    response.status_code = 401
    error = requests.HTTPError("401 Client Error for 600401.SH", response=response)
    assert classify_source_error(error) is DataSourceErrorKind.AUTH_ERROR
    # The same status text in a plain string without HTTP context stays quota.
    assert classify_source_error("600401.SH: 每日试用次数已用完") is (
        DataSourceErrorKind.QUOTA_EXHAUSTED
    )


def test_auth_exception_does_not_chain_provider_text() -> None:
    with pytest.raises(SourceSyncError) as excinfo:
        try:
            raise RuntimeError("invalid token: placeholder-SECRET-123")
        except RuntimeError as exc:
            raise_if_auth_exception("suspend_d", exc)

    error = excinfo.value
    assert error.kind is DataSourceErrorKind.AUTH_ERROR
    assert error.__cause__ is None
    assert error.__suppress_context__ is True
    assert "placeholder-SECRET-123" not in str(error)


def test_data_sync_stage_failure_log_never_carries_credentials(db) -> None:
    from quantide.service.data_sync import DataSyncService, SyncParams

    captured: list[str] = []
    sink_id = logger.add(lambda message: captured.append(str(message)), level="DEBUG")
    service = DataSyncService()
    params = SyncParams(
        start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 31)
    )
    try:
        task = service.create_task(params)
        with patch.object(
            DataSyncService,
            "_run_stage",
            side_effect=RuntimeError("upstream rejected token=placeholder-SECRET-123"),
        ):
            assert service.run(task.task_id) is False
        assert captured, "stage failure must still be logged"
        joined = "\n".join(captured)
        assert "placeholder-SECRET-123" not in joined
    finally:
        logger.remove(sink_id)


# ---------------------------------------------------------------------------
# Item 5: probe honours its request window, minute parse never blocks the day
# ---------------------------------------------------------------------------
def _stk_mins_probe_client(rows: list[dict[str, Any]]) -> Any:
    """Return a probe client whose ``stk_mins`` endpoint echoes ``rows`` verbatim."""

    class _Client:
        def query(self, endpoint: str, *, fields: str, **params: object) -> pd.DataFrame:
            if endpoint == "trade_cal":
                return pd.DataFrame([{"cal_date": "20240102", "is_open": 1}])
            if endpoint == "stk_mins":
                return pd.DataFrame(rows)
            columns = [name.strip() for name in fields.split(",")]
            return pd.DataFrame([{name: "1" for name in columns}])

    return _Client()


def _sample_row(trade_time: str, *, close: float = 10.0) -> dict[str, Any]:
    return {
        "ts_code": "000001.SZ",
        "trade_time": trade_time,
        "open": 10.0,
        "high": 10.5,
        "low": 9.8,
        "close": close,
        "vol": 1000.0,
        "amount": 10000.0,
    }


def test_probe_rejects_row_outside_the_requested_day_window() -> None:
    from quantide.service import data_source_access as access

    # Probe asks for 2024-01-02 but the source returns only a stale 2024-01-01 row.
    client = _stk_mins_probe_client([_sample_row("2024-01-01 14:00:00")])
    report = access.check_tushare_access("tok", "2024-01-02", client=client, include_minute=False)
    stk = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk["status"] == "incompatible"
    assert report["minute_ready"] is False


def test_probe_accepts_row_inside_the_requested_day_window() -> None:
    from quantide.service import data_source_access as access

    client = _stk_mins_probe_client([_sample_row("2024-01-02 10:00:00")])
    report = access.check_tushare_access("tok", "2024-01-02", client=client, include_minute=False)
    stk = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk["status"] == "ok"
    assert report["minute_ready"] is True


def test_stk_mins_trial_rows_do_not_prove_formal_permission() -> None:
    """A few returned rows can be the vendor's limited trial allowance."""
    from quantide.service import data_source_access as access

    class _TrialClient:
        def __init__(self) -> None:
            self.calls = 0

        def query(self, endpoint: str, *, fields: str, **params: object) -> pd.DataFrame:
            if endpoint != "stk_mins":
                return pd.DataFrame()
            self.calls += 1
            if self.calls > 2:
                raise RuntimeError("抱歉，您今天最多访问该接口2次")
            return pd.DataFrame([_sample_row("2024-01-02 10:00:00")])

    client = _TrialClient()
    result = access._probe_tushare_minute_access(client, "20240102", probe_calls=5)
    assert result["status"] == "denied"
    assert "试用或受限频次" in result["message"]


@pytest.mark.parametrize(
    ("trade_time", "expected_local"),
    [
        ("2024-01-02 10:00:00", "2024-01-02 10:00:00"),
        ("2024-01-02T10:00:00+08:00", "2024-01-02 10:00:00"),
        ("2024-01-02T10:00:00Z", "2024-01-02 18:00:00"),
    ],
)
def test_minute_naive_time_stays_shanghai_local(trade_time: str, expected_local: str) -> None:
    from quantide.data.fetchers.tushare_minute import normalize_tushare_minute_frame

    frame, error = normalize_tushare_minute_frame(
        pd.DataFrame([_sample_row(trade_time)]), "000001.SZ"
    )
    assert error is None
    assert list(frame["date"]) == [pd.Timestamp(expected_local)]


def test_minute_mixed_timezone_frame_does_not_raise_and_keeps_both_days() -> None:
    from quantide.data.fetchers.tushare_minute import normalize_tushare_minute_frame

    rows = [
        _sample_row("2024-01-02 10:00:00+08:00"),
        _sample_row("2024-01-03 10:00:00"),
    ]
    frame, error = normalize_tushare_minute_frame(
        pd.DataFrame(rows), "000001.SZ", start_date=datetime.date(2024, 1, 1),
        end_date=datetime.date(2024, 1, 31),
    )
    assert error is None
    assert str(frame["date"].dtype) == "datetime64[ms]"
    assert [stamp.date().isoformat() for stamp in frame["date"]] == [
        "2024-01-02",
        "2024-01-03",
    ]


def test_malformed_minute_sample_does_not_block_daily_probe() -> None:
    from quantide.service import data_source_access as access

    client = _stk_mins_probe_client([_sample_row("not-a-timestamp", close=0.0)])
    report = access.check_tushare_access("tok", "2024-01-02", client=client, include_minute=False)
    stk = next(row for row in report["checks"] if row["endpoint"] == "stk_mins")
    assert stk["status"] == "incompatible"
    # Daily history is determined by the other endpoints, none of which failed.
    assert report["history_ready"] is True


# ---------------------------------------------------------------------------
# Item 6: one credential snapshot builds the client and records the denial
# ---------------------------------------------------------------------------
def test_inflight_token_swap_cannot_misattribute_denial(monkeypatch, tmp_path) -> None:
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.fetchers.multi import MultiSourceDataFetcher

    prev = set_app_config_dir_override(tmp_path)
    try:
        active = {"token": "token-A"}
        built_with: list[str | None] = []

        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
        monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: active["token"])

        def _fake_pro_api(token=None, timeout=None):
            built_with.append(token)

            class _Pro:
                def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
                    # Swap credentials while this request is in flight.
                    active["token"] = "token-B"
                    raise RuntimeError("抱歉，您没有接口(stk_mins)访问权限")

            return _Pro()

        monkeypatch.setattr("quantide.data.fetchers.tushare_minute.ts.pro_api", _fake_pro_api)

        class _OkBao:
            def fetch_minute_bars(self, asset, start_date=None, end_date=None, **kw):
                frame = pd.DataFrame([_sample_row("2024-01-02 10:00:00")])
                frame["asset"] = asset
                frame["date"] = pd.to_datetime(frame["trade_time"]).astype("datetime64[ms]")
                frame["volume"] = frame["vol"] / 100.0
                columns = ["date", "asset", "open", "high", "low", "close", "volume", "amount"]
                return frame[columns], []

        multi = MultiSourceDataFetcher(
            fetchers={"tushare": _TushareMinuteAdapter(), "baostock": _OkBao()},
            dynamic=True,
        )
        multi.fetch_minute_bars("000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3))

        # The client was built from the snapshot, not the post-swap global value.
        assert built_with == ["token-A"]
        # The denial is bound to token-A, so token-B still prefers Tushare.
        assert multi.minute_source_name() == "tushare"
    finally:
        set_app_config_dir_override(prev)


def test_minute_chunk_log_never_carries_credentials() -> None:
    from quantide.data.fetchers.tushare_minute import fetch_tushare_minute_bars

    captured: list[str] = []
    sink_id = logger.add(lambda message: captured.append(str(message)), level="DEBUG")

    class _Pro:
        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("invalid token: placeholder-SECRET-456")

    try:
        with patch(
            "quantide.data.fetchers.tushare_minute._MINUTE_PACER",
            SimpleNamespace(wait=lambda: None, slow_down=lambda: 20.0),
        ):
            _frame, errors = fetch_tushare_minute_bars(
                "000001.SZ",
                datetime.date(2024, 1, 2),
                datetime.date(2024, 1, 2),
                pro=_Pro(),
            )
        assert errors and errors[0][2].kind is DataSourceErrorKind.AUTH_ERROR
        joined = "\n".join(captured)
        assert captured, "a failed minute chunk must still log its classification"
        assert "placeholder-SECRET-456" not in joined
    finally:
        logger.remove(sink_id)


class _TushareMinuteAdapter:
    """Minimal adapter that exercises the real snapshot plumbing end to end."""

    source_name = "tushare"
    _fetcher: Any = None

    def fetch_minute_bars(
        self,
        asset: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        period: str = "30",
        count: int = 320,
        *,
        token_snapshot: str | None = None,
    ):
        from quantide.data.fetchers.tushare_minute import fetch_tushare_minute_bars

        return fetch_tushare_minute_bars(
            asset,
            start_date=start_date,
            end_date=end_date,
            period=period,
            count=count,
            token_snapshot=token_snapshot,
        )
