"""Regression tests for all P1/P2 findings (R1–R9) in V06-ACCEPTANCE-BATCH1 code review."""

from __future__ import annotations

import asyncio
import datetime
import json
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.core.ports.data_fetcher import STANDARD_MINUTE_BAR_COLUMNS
from quantide.data.fetchers.budget import DataSourceErrorKind, SourceErrorMessage
from quantide.data.fetchers.multi import MultiSourceDataFetcher
from quantide.data.fetchers.tushare import TushareDataFetcher
from quantide.data.fetchers.tushare_minute import (
    fetch_tushare_minute_bars,
    fetch_tushare_trading_status,
)
from quantide.service import data_source_access as access


# ---------------------------------------------------------------------------
# R1: Calendar update must not wipe existing disk/memory calendar on error/empty
# ---------------------------------------------------------------------------
def test_r1_multi_fetch_calendar_propagates_error_and_calendar_update_preserves_existing(
    tmp_path, monkeypatch
):
    from quantide.data.models.calendar import Calendar

    cal_path = tmp_path / "calendar.parquet"
    seed = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-02", "2025-01-03"]).astype("datetime64[ms]"),
            "is_open": [1, 1],
        }
    )
    seed.to_parquet(cal_path)

    cal = Calendar()
    cal.load(cal_path)
    before_days = list(cal.day_frames.to_pylist())
    before_bytes = cal_path.read_bytes()

    class _FailFetcher:
        def fetch_calendar(self, _epoch):
            raise RuntimeError("token expired")

    multi_fail = MultiSourceDataFetcher(
        fetchers={"tushare": _FailFetcher()},
        stages={"calendar": ["tushare"]},
    )
    monkeypatch.setattr("quantide.data.models.calendar.get_data_fetcher", lambda: multi_fail)
    with pytest.raises(RuntimeError, match="token expired"):
        cal.update()
    assert list(cal.day_frames.to_pylist()) == before_days
    assert cal_path.read_bytes() == before_bytes

    class _EmptyFetcher:
        def fetch_calendar(self, _epoch):
            return pd.DataFrame(columns=["date", "is_open"])

    multi_empty = MultiSourceDataFetcher(
        fetchers={"tushare": _EmptyFetcher()},
        stages={"calendar": ["tushare"]},
    )
    monkeypatch.setattr("quantide.data.models.calendar.get_data_fetcher", lambda: multi_empty)
    with pytest.raises(RuntimeError, match="保留原日历"):
        cal.update()
    assert list(cal.day_frames.to_pylist()) == before_days
    assert cal_path.read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# R2: Only admins may request a one-off minute sync. It never rewrites settings.
def test_r2_sync_minute30_all_requires_admin(db, monkeypatch):
    from quantide.web.pages.system import jobs

    started = []
    monkeypatch.setattr(
        "quantide.service.init_wizard.init_wizard.save_data_init_config",
        lambda **kw: pytest.fail("manual sync must not change saved settings"),
    )
    monkeypatch.setattr(
        "quantide.web.pages.wizard_sync.start_minute30_background_sync",
        lambda **kw: started.append(kw) or True,
    )
    monkeypatch.setattr("quantide.web.pages.system._auth.is_admin", lambda req: req.admin)
    req = SimpleNamespace(admin=False)
    assert asyncio.run(jobs.run_job(req, "minute30")).status_code == 403
    assert not started
    req.admin = True
    assert asyncio.run(jobs.run_job(req, "minute30")).status_code == 303
    assert started == [{"mode": "all_shsz", "origin": jobs.MINUTE30_ORIGIN}]


# ---------------------------------------------------------------------------
# R3: Missing daily row must NOT be misrecorded as suspension
# ---------------------------------------------------------------------------
def test_r3_missing_daily_bar_not_inferred_as_suspension():
    class _Pro:
        def __init__(self, rows: list[dict[str, Any]]):
            self.rows = rows

        def suspend_d(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(self.rows)

    # Empty suspend_d even if target stock has missing bars -> no suspension inferred
    empty_status = fetch_tushare_trading_status(
        "000001.SZ",
        datetime.date(2025, 1, 2),
        datetime.date(2025, 1, 3),
        pro=_Pro([]),
    )
    assert empty_status.empty

    # Partial-day suspend_timing is excluded; only full-day suspension is returned
    mixed_status = fetch_tushare_trading_status(
        "000001.SZ",
        datetime.date(2025, 1, 2),
        datetime.date(2025, 1, 3),
        pro=_Pro(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20250102",
                    "suspend_timing": "09:30-10:30",
                    "suspend_type": "S",
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20250103",
                    "suspend_timing": "",
                    "suspend_type": "S",
                },
            ]
        ),
    )
    assert list(mixed_status["date"]) == [datetime.date(2025, 1, 3)]


# ---------------------------------------------------------------------------
# R4: Daily trial cap (first chunk & mid-chunk partial) falls back cleanly to BaoStock
# ---------------------------------------------------------------------------
def test_r4_daily_trial_cap_falls_back_on_first_and_mid_chunk_but_not_invalid_token(monkeypatch):
    import quantide.data.fetchers.tushare_minute as tm

    monkeypatch.setattr(
        tm, "_MINUTE_PACER", SimpleNamespace(wait=lambda: None, slow_down=lambda: 20.0)
    )

    class _OkBaostock:
        def __init__(self) -> None:
            self.calls = 0

        def fetch_minute_bars(self, asset, start_date, end_date, period="30", count=320):
            self.calls += 1
            return (
                pd.DataFrame(
                    [
                        {
                            "date": pd.Timestamp("2024-01-02 10:00:00"),
                            "asset": asset,
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.9,
                            "close": 10.2,
                            "volume": 100.0,
                            "amount": 1020.0,
                        }
                    ]
                )[STANDARD_MINUTE_BAR_COLUMNS],
                [],
            )

    # Case A: mid-chunk partial success (chunk 1 succeeds, chunk 2 hits daily trial cap)
    class _MidChunkCapPro:
        def __init__(self) -> None:
            self.calls = 0

        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            self.calls += 1
            if self.calls == 1:
                return pd.DataFrame(
                    [
                        {
                            "ts_code": "000001.SZ",
                            "trade_time": "2023-06-01 10:00:00",
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.9,
                            "close": 10.2,
                            "vol": 10000,
                            "amount": 102000.0,
                        }
                    ]
                )
            raise RuntimeError("抱歉，您每天最多访问该接口2次")

    pro_mid = _MidChunkCapPro()
    monkeypatch.setattr(tm, "_resolve_pro_client", lambda _pro: pro_mid)
    bao_mid = _OkBaostock()
    multi_mid = MultiSourceDataFetcher(
        fetchers={"tushare": TushareDataFetcher(), "baostock": bao_mid},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame, errors = multi_mid.fetch_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2023, 1, 1),
        end_date=datetime.date(2024, 6, 1),
        period="30",
    )
    assert errors == []
    assert bao_mid.calls == 1
    assert not frame.empty
    assert multi_mid.minute_source_name() == "baostock"

    # Case B: invalid token must NOT fall back to BaoStock
    class _AuthFailPro:
        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("token无效")

    monkeypatch.setattr(tm, "_resolve_pro_client", lambda _pro: _AuthFailPro())
    bao_auth = _OkBaostock()
    multi_auth = MultiSourceDataFetcher(
        fetchers={"tushare": TushareDataFetcher(), "baostock": bao_auth},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame2, errors2 = multi_auth.fetch_minute_bars(
        "000001.SZ",
        start_date=datetime.date(2024, 1, 2),
        end_date=datetime.date(2024, 1, 5),
        period="30",
    )
    assert frame2.empty
    assert bao_auth.calls == 0
    assert errors2 and errors2[0][2].kind == DataSourceErrorKind.AUTH_ERROR


# ---------------------------------------------------------------------------
# R5: Detach durable background job from page observation timeout
# ---------------------------------------------------------------------------
def test_r5_minute30_background_task_continues_past_observe_timeout(monkeypatch):
    from quantide.service.minute30_plan import minute30_request
    from quantide.web.pages import wizard_state, wizard_sync

    cancelled = False
    finished = asyncio.Event()

    async def _slow_wait(task_id, on_progress, service):
        nonlocal cancelled
        try:
            await asyncio.sleep(0.15)
            finished.set()
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(
        wizard_sync.data_sync_service,
        "create_task",
        lambda params: SimpleNamespace(task_id="slow-m30"),
    )
    monkeypatch.setattr(wizard_sync, "wait_for_sync", _slow_wait)
    monkeypatch.setattr(wizard_sync, "_run_post_minute30_consistency", lambda: None)

    async def _run():
        req = minute30_request("all_shsz", end=datetime.date(2026, 12, 7))
        await wizard_sync._run_minute30_sync(
            SimpleNamespace(minute30_mode="all_shsz"),
            datetime.date(2025, 12, 8),
            datetime.date(2026, 12, 7),
            req,
            observe_timeout=0.03,
        )
        # Page stopped waiting, but background job must NOT be cancelled
        assert cancelled is False
        assert wizard_state._sync_status["minute30_running"] is True
        await asyncio.wait_for(finished.wait(), timeout=1.0)
        await asyncio.sleep(0.02)
        assert wizard_state._sync_status["minute30_done"] is True
        assert wizard_state._sync_status["minute30_running"] is False

    previous_status = dict(wizard_state._sync_status)
    try:
        asyncio.run(_run())
    finally:
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(previous_status)


# ---------------------------------------------------------------------------
# R6: Scheduled maintenance respects saved minute30_mode
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "mode,expect_include,expect_assets_nonempty,expect_exchanges",
    [
        ("none", False, False, []),
        ("example_pool", True, True, ["SH", "SZ"]),
        ("all_shsz", True, False, ["SH", "SZ"]),
    ],
)
def test_r6_maintenance_respects_saved_minute30_mode(
    monkeypatch, mode, expect_include, expect_assets_nonempty, expect_exchanges
):
    from quantide.data.fetchers.budget import BudgetDecision
    from quantide.service import maintenance
    from quantide.service.data_backfill import BackfillWindow

    captured = []

    class _Budget:
        def acquire(self):
            return BudgetDecision.ALLOW

    monkeypatch.setattr(maintenance, "_source_budget", lambda: _Budget())
    monkeypatch.setattr(
        "quantide.service.init_wizard.init_wizard.get_state",
        lambda force_refresh=False: SimpleNamespace(minute30_mode=mode),
    )
    monkeypatch.setattr(
        maintenance.data_sync_service,
        "create_task",
        lambda params: captured.append(params) or SimpleNamespace(task_id="t1"),
    )
    monkeypatch.setattr(
        maintenance.data_sync_service,
        "run",
        lambda _tid, **_kwargs: True,
    )
    monkeypatch.setattr("quantide.service.data_gaps.resolve_data_gap", lambda **kw: None)

    window = BackfillWindow(
        start=datetime.date(2026, 12, 1),
        end=datetime.date(2026, 12, 7),
        datasets=("daily_bars",),
        phase="tail",
    )
    assert maintenance._run_backfill_window(window) == "ok"
    assert len(captured) == 1
    params = captured[0]
    assert params.include_minute is expect_include
    assert bool(params.minute_assets) is expect_assets_nonempty
    assert params.minute_exchanges == expect_exchanges


# ---------------------------------------------------------------------------
# R7: all_shsz excludes BJ even when Tushare is active minute source
# ---------------------------------------------------------------------------
def test_r7_resolve_minute_assets_intersects_user_exchanges_with_source(monkeypatch):
    import polars as pl

    from quantide.service.minute_backfill import resolve_minute_assets

    fake_stocks = SimpleNamespace(
        size=3,
        data=pl.DataFrame({"asset": ["000001.SZ", "600000.SH", "830799.BJ"]}),
    )
    monkeypatch.setattr("quantide.data.models.stocks.stock_list", fake_stocks)

    ts_shsz = resolve_minute_assets([], source="tushare", exchanges=("SH", "SZ"))
    assert ts_shsz == ["000001.SZ", "600000.SH"]

    bs_shsz = resolve_minute_assets([], source="baostock", exchanges=("SH", "SZ"))
    assert bs_shsz == ["000001.SZ", "600000.SH"]


# ---------------------------------------------------------------------------
# R8: Tri-state & expiry for cached_tushare_minute_permission
# ---------------------------------------------------------------------------
def test_r8_cached_tushare_minute_permission_tri_state_and_expiry(tmp_path):
    prev = set_app_config_dir_override(tmp_path)
    try:
        path = tmp_path / "data-source-check.json"
        now_iso = datetime.datetime.now(datetime.UTC).isoformat()
        expired_iso = (
            datetime.datetime.now(datetime.UTC)
            - datetime.timedelta(seconds=access.CACHE_SECONDS + 60)
        ).isoformat()

        def _write(status: str, checked_at: str = now_iso) -> None:
            path.write_text(
                json.dumps(
                    {
                        "source": "tushare",
                        "checked_at": checked_at,
                        "token_fingerprint": access.token_fingerprint("tok-1"),
                        "minute_ready": status == "ok",
                        "checks": [{"endpoint": "stk_mins", "status": status}],
                    }
                ),
                encoding="utf-8",
            )

        _write("ok")
        assert access.cached_tushare_minute_permission("tok-1") is True
        assert access.cached_tushare_minute_permission("tok-2") is None

        _write("denied")
        assert access.cached_tushare_minute_permission("tok-1") is False

        for transient in ("unavailable", "unconfirmed", "rate_limited"):
            _write(transient)
            assert access.cached_tushare_minute_permission("tok-1") is None

        _write("denied", checked_at=expired_iso)
        assert access.cached_tushare_minute_permission("tok-1") is None
    finally:
        set_app_config_dir_override(prev)


def test_expired_denied_minute_report_keeps_routing_to_baostock_for_same_token(
    tmp_path, monkeypatch
):
    prev = set_app_config_dir_override(tmp_path)
    try:
        now = datetime.datetime.now(datetime.UTC)
        expired = (now - datetime.timedelta(seconds=access.CACHE_SECONDS + 60)).isoformat()
        path = tmp_path / "data-source-check.json"
        path.write_text(
            json.dumps(
                {
                    "source": "tushare",
                    "checked_at": expired,
                    "token_fingerprint": access.token_fingerprint("tok-denied"),
                    "checks": [{"endpoint": "stk_mins", "status": "denied"}],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
        monkeypatch.setattr(
            "quantide.config.settings.get_tushare_token", lambda: "tok-denied"
        )
        from quantide.data.fetchers.multi import resolve_active_stages

        assert access.cached_tushare_minute_permission("tok-denied") is None
        assert access.known_tushare_minute_denial("tok-denied") is True
        assert resolve_active_stages()["minute_bars"] == ["baostock"]

        # A different credential or a new ok probe restores normal routing.
        monkeypatch.setattr(
            "quantide.config.settings.get_tushare_token", lambda: "tok-other"
        )
        assert access.known_tushare_minute_denial("tok-other") is False
        assert resolve_active_stages()["minute_bars"] == ["tushare", "baostock"]

        monkeypatch.setattr(
            "quantide.config.settings.get_tushare_token", lambda: "tok-denied"
        )
        path.write_text(
            json.dumps(
                {
                    "source": "tushare",
                    "checked_at": now.isoformat(),
                    "token_fingerprint": access.token_fingerprint("tok-denied"),
                    "checks": [{"endpoint": "stk_mins", "status": "ok"}],
                }
            ),
            encoding="utf-8",
        )
        assert access.known_tushare_minute_denial("tok-denied") is False
        assert resolve_active_stages()["minute_bars"] == ["tushare", "baostock"]
    finally:
        set_app_config_dir_override(prev)


# ---------------------------------------------------------------------------
# R9: Missing vol/amount must not raise AttributeError; missing OHLC gives structured error
# ---------------------------------------------------------------------------
def test_r9_tushare_minute_handles_missing_vol_amount_and_missing_ohlc():
    class _FakePro:
        def __init__(self, rows: list[dict[str, Any]]):
            self.rows = rows

        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(self.rows)

    # Missing amount
    frame_no_amt, err_no_amt = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2),
        period="30",
        pro=_FakePro(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_time": "2024-01-02 10:00:00",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                    "vol": 10000,
                }
            ]
        ),
    )
    assert err_no_amt == []
    assert len(frame_no_amt) == 1
    assert frame_no_amt.iloc[0]["volume"] == 100.0
    assert frame_no_amt.iloc[0]["amount"] == 0.0

    # Missing vol
    frame_no_vol, err_no_vol = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2),
        period="30",
        pro=_FakePro(
            [
                {
                    "ts_code": "000001.SZ",
                    "trade_time": "2024-01-02 10:00:00",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                    "amount": 20000.0,
                }
            ]
        ),
    )
    assert err_no_vol == []
    assert len(frame_no_vol) == 1
    assert frame_no_vol.iloc[0]["volume"] == 0.0
    assert frame_no_vol.iloc[0]["amount"] == 20.0

    # Missing required OHLC column -> structured INVALID_REQUEST error
    frame_bad, err_bad = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2),
        period="30",
        pro=_FakePro([{"ts_code": "000001.SZ", "trade_time": "2024-01-02 10:00:00", "open": 10.0}]),
    )
    assert frame_bad.empty
    assert len(err_bad) == 1
    assert isinstance(err_bad[0][2], SourceErrorMessage)
    assert err_bad[0][2].kind == DataSourceErrorKind.INVALID_REQUEST


# ---------------------------------------------------------------------------
# Round-2 Follow-up Regressions (V06-ACCEPTANCE-BATCH1-FIX-REVIEW.md)
# ---------------------------------------------------------------------------
def test_r1_round2_truncated_save_fail_and_initial_empty_calendar(tmp_path, monkeypatch):
    from quantide.data.models.calendar import Calendar

    cal_path = tmp_path / "calendar.parquet"
    seed = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-01-03", "2024-01-02", "2025-01-02"]).astype(
                "datetime64[ms]"
            ),
            "is_open": [1, 1, 1],
        }
    )
    seed.to_parquet(cal_path)

    cal = Calendar()
    cal.load(cal_path)
    before_days = list(cal.day_frames.to_pylist())
    before_bytes = cal_path.read_bytes()

    # Truncated response (only recent day) must be rejected
    truncated = pd.DataFrame(
        {"date": pd.to_datetime(["2025-01-02"]).astype("datetime64[ms]"), "is_open": [1]}
    )
    monkeypatch.setattr(
        "quantide.data.models.calendar.get_data_fetcher",
        lambda: SimpleNamespace(fetch_calendar=lambda _e: truncated),
    )
    with pytest.raises(RuntimeError, match="历史交易日"):
        cal.update()
    assert list(cal.day_frames.to_pylist()) == before_days
    assert cal_path.read_bytes() == before_bytes

    # Disk write failure must leave in-memory table & frames unchanged
    extended = pd.DataFrame(
        {
            "date": pd.to_datetime(["2023-01-03", "2024-01-02", "2025-01-02", "2025-01-03"]).astype(
                "datetime64[ms]"
            ),
            "is_open": [1, 1, 1, 1],
        }
    )
    monkeypatch.setattr(
        "quantide.data.models.calendar.get_data_fetcher",
        lambda: SimpleNamespace(fetch_calendar=lambda _e: extended),
    )
    monkeypatch.setattr(cal, "save", lambda _df: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        cal.update()
    assert list(cal.day_frames.to_pylist()) == before_days
    assert cal._data.num_rows == 3

    # Initial missing-file load with empty upstream must NOT write empty file
    fresh_path = tmp_path / "fresh_calendar.parquet"
    monkeypatch.setattr(
        "quantide.data.models.calendar.get_data_fetcher",
        lambda: SimpleNamespace(fetch_calendar=lambda _e: pd.DataFrame()),
    )
    with pytest.raises(RuntimeError, match="空数据"):
        Calendar().load(fresh_path, fetch_missing=True)
    assert not fresh_path.exists()


def test_r2_round2_non_admin_blocked_on_save_enable_toggle_and_run_job(monkeypatch):
    from starlette.responses import Response

    from quantide.web.pages.system import datasource, jobs

    denied_resp = Response("Forbidden", status_code=403)
    monkeypatch.setattr("quantide.web.pages.system._auth.require_admin", lambda _req: denied_resp)
    monkeypatch.setattr(jobs, "require_admin", lambda _req: denied_resp)

    saved = []
    monkeypatch.setattr(
        "quantide.service.init_wizard.init_wizard.save_data_init_config",
        lambda **kw: saved.append(kw),
    )
    ran = []
    monkeypatch.setattr(jobs, "_run_job_now", lambda jid: ran.append(jid))
    monkeypatch.setattr(jobs, "_toggle_job", lambda jid, val: ran.append((jid, val)))

    req = SimpleNamespace()
    assert asyncio.run(datasource.save_config(req)).status_code == 403  # type: ignore[arg-type]
    assert asyncio.run(datasource.enable_provider(req)).status_code == 403  # type: ignore[arg-type]
    assert asyncio.run(jobs.run_job(req, "daily_bars_sync")).status_code == 403  # type: ignore[arg-type]
    assert asyncio.run(jobs.toggle_job(req, "daily_bars_sync")).status_code == 403  # type: ignore[arg-type]
    assert saved == []
    assert ran == []


def test_r3_round2_legacy_suspensions_ignored_and_strict_suspend_d_validation(tmp_path):
    from quantide.service.minute_gaps import (
        SUSPENSION_EVIDENCE_SCHEMA_VERSION,
        record_suspensions,
        suspension_evidence,
    )

    store = SimpleNamespace(_store_path=tmp_path / "minute_bars")
    path = tmp_path / "minute_bars.suspensions.json"
    # Legacy unversioned file must NOT be blindly trusted
    path.write_text(json.dumps({"000001.SZ": ["2025-01-02"]}), encoding="utf-8")
    assert suspension_evidence(store) == {}  # type: ignore[arg-type]

    # Recording writes v2 schema and is trusted on subsequent reads
    record_suspensions(
        store,  # type: ignore[arg-type]
        "000001.SZ",
        datetime.date(2025, 1, 2),
        datetime.date(2025, 1, 3),
        {datetime.date(2025, 1, 3)},
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == SUSPENSION_EVIDENCE_SCHEMA_VERSION
    assert suspension_evidence(store) == {"000001.SZ": ["2025-01-03"]}  # type: ignore[arg-type]

    # Strict suspend_d validation: reject wrong stock, resume rows, out-of-range, missing timing
    class _BadPro:
        def __init__(self, rows: list[dict[str, Any]]):
            self.rows = rows

        def suspend_d(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(self.rows)

    res = fetch_tushare_trading_status(
        "000001.SZ",
        datetime.date(2025, 1, 2),
        datetime.date(2025, 1, 3),
        pro=_BadPro(
            [
                {
                    "ts_code": "000002.SZ",
                    "trade_date": "20250102",
                    "suspend_type": "S",
                    "suspend_timing": "",
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20250102",
                    "suspend_type": "R",
                    "suspend_timing": "",
                },
                {
                    "ts_code": "000001.SZ",
                    "trade_date": "20250110",
                    "suspend_type": "S",
                    "suspend_timing": "",
                },
            ]
        ),
    )
    assert res.empty

    # Missing suspend_timing column -> refuse to trust
    no_timing = fetch_tushare_trading_status(
        "000001.SZ",
        datetime.date(2025, 1, 2),
        datetime.date(2025, 1, 3),
        pro=_BadPro([{"ts_code": "000001.SZ", "trade_date": "20250102", "suspend_type": "S"}]),
    )
    assert no_timing.empty


def test_r4_round2_thrown_auth_error_mixed_quota_and_throttled_trading_status():
    from quantide.data.fetchers.baostock_minute import BaostockThrottledError

    bao_calls = 0

    class _Bao:
        def fetch_minute_bars(self, asset, *args, **kwargs):
            nonlocal bao_calls
            bao_calls += 1
            return (
                pd.DataFrame(
                    [
                        {
                            "date": pd.Timestamp("2024-01-02 10:00:00"),
                            "asset": asset,
                            "open": 10.0,
                            "high": 10.5,
                            "low": 9.9,
                            "close": 10.2,
                            "volume": 100.0,
                            "amount": 1020.0,
                        }
                    ]
                )[STANDARD_MINUTE_BAR_COLUMNS],
                [],
            )

        def fetch_trading_status(self, asset, start, end):
            raise BaostockThrottledError("frozen")

    # 1. Thrown auth exception from Tushare client construction must NOT call BaoStock
    class _ThrowAuthTushare:
        def fetch_minute_bars(self, *args, **kwargs):
            raise RuntimeError("token无效")

    multi_auth = MultiSourceDataFetcher(
        fetchers={"tushare": _ThrowAuthTushare(), "baostock": _Bao()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    f1, e1 = multi_auth.fetch_minute_bars(
        "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)
    )
    assert f1.empty
    assert bao_calls == 0
    assert e1 and e1[0][2].kind == DataSourceErrorKind.AUTH_ERROR

    # 2. Mixed transient timeout + explicit quota exhausted -> fall back to BaoStock
    class _MixedQuotaTushare:
        def fetch_minute_bars(self, asset, *args, **kwargs):
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        asset,
                        SourceErrorMessage("timeout", DataSourceErrorKind.TRANSIENT),
                    ],
                    [
                        "stk_mins",
                        asset,
                        SourceErrorMessage("daily quota", DataSourceErrorKind.QUOTA_EXHAUSTED),
                    ],
                ],
            )

    multi_mixed = MultiSourceDataFetcher(
        fetchers={"tushare": _MixedQuotaTushare(), "baostock": _Bao()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    f2, e2 = multi_mixed.fetch_minute_bars(
        "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)
    )
    assert e2 == []
    assert not f2.empty
    assert bao_calls == 1

    # 3. INVALID_REQUEST (field error) must NOT wastefully call BaoStock
    class _FieldErrTushare:
        def fetch_minute_bars(self, asset, *args, **kwargs):
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        asset,
                        SourceErrorMessage("缺列", DataSourceErrorKind.INVALID_REQUEST),
                    ]
                ],
            )

    bao_before = bao_calls
    multi_field = MultiSourceDataFetcher(
        fetchers={"tushare": _FieldErrTushare(), "baostock": _Bao()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    f3, e3 = multi_field.fetch_minute_bars(
        "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)
    )
    assert f3.empty
    assert bao_calls == bao_before
    assert e3 and e3[0][2].kind == DataSourceErrorKind.INVALID_REQUEST

    # 4. fetch_trading_status must propagate BaostockThrottledError
    multi_bs = MultiSourceDataFetcher(
        fetchers={"baostock": _Bao()},
        stages={"minute_bars": ["baostock"]},
    )
    with pytest.raises(BaostockThrottledError):
        multi_bs.fetch_trading_status(
            "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)
        )


def test_r5_round2_atomic_owner_prevents_double_start_in_same_turn(monkeypatch):
    from quantide.web.pages import wizard_state, wizard_sync

    gate = asyncio.Event()

    async def _slow_run(state, start, end, req, observe_timeout=None, owner_id=None):
        await gate.wait()
        if owner_id is not None:
            wizard_sync._release_minute30_owner(owner_id)

    monkeypatch.setattr(wizard_sync, "_run_minute30_sync", _slow_run)
    monkeypatch.setattr(
        "quantide.service.init_wizard.init_wizard.get_state",
        lambda force_refresh=False: SimpleNamespace(app_home="/tmp"),
    )
    monkeypatch.setattr("quantide.data.init_data", lambda *a, **kw: None)

    previous_status = dict(wizard_state._sync_status)
    previous_owner = wizard_sync._minute30_owner_id
    wizard_sync._minute30_owner_id = None
    wizard_state._sync_status["minute30_running"] = False

    async def _run():
        first = wizard_sync.start_minute30_background_sync("all_shsz")
        second = wizard_sync.start_minute30_background_sync("all_shsz")
        assert (first, second) == (True, False)
        assert wizard_state._sync_status["minute30_running"] is True
        gate.set()
        await asyncio.sleep(0.05)
        assert wizard_state._sync_status["minute30_running"] is False

    try:
        asyncio.run(_run())
    finally:
        wizard_sync._minute30_owner_id = previous_owner
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(previous_status)


def test_r6_r7_round2_manual_market_update_disables_minute_and_explicit_assets_respect_exchanges(
    monkeypatch,
):
    from quantide.service.minute_backfill import resolve_minute_assets
    from quantide.web.pages import data_market

    captured = []
    monkeypatch.setattr(
        "quantide.service.data_sync.data_sync_service.create_task",
        lambda params: captured.append(params) or SimpleNamespace(task_id="m1"),
    )

    async def _noop_wait(*a, **kw):
        return None

    monkeypatch.setattr("quantide.service.sync_jobs.wait_for_sync", _noop_wait)
    asyncio.run(
        data_market._run_market_sync(
            datetime.date(2025, 1, 1), datetime.date(2025, 1, 10), ["000300.SH"]
        )
    )
    assert len(captured) == 1
    assert captured[0].include_minute is False

    # Explicit assets also respect requested exchanges intersection
    filtered = resolve_minute_assets(
        ["000001.SZ", "600000.SH", "830799.BJ"],
        source="tushare",
        exchanges=("SH", "SZ"),
    )
    assert filtered == ["000001.SZ", "600000.SH"]


def test_r8_r9_round2_non_dict_cache_probe_to_routing_and_shared_field_contract(
    tmp_path, monkeypatch
):
    from quantide.data.fetchers.multi import resolve_active_stages
    from tests.init_access_support import AccessClient

    prev = set_app_config_dir_override(tmp_path)
    try:
        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
        monkeypatch.setattr("quantide.config.settings.get_tushare_token", lambda: "tok-e2e")
        # Non-dict JSON cache (null / []) must not crash or block daily routing
        cache_path = tmp_path / "data-source-check.json"
        for payload in ("null", "[]"):
            cache_path.write_text(payload, encoding="utf-8")
            assert access.cached_tushare_minute_permission("tok-e2e") is None
            stages = resolve_active_stages()
            assert stages["daily_bars"] == ["tushare"]
            assert stages["minute_bars"] == ["tushare", "baostock"]

        # Shared field contract (R9): missing optional `amount` still passes stk_mins probe
        client_no_amt = AccessClient(minute=True, missing={"stk_mins": {"amount"}})
        report_ok = access.check_tushare_access("tok-e2e", "2024-01-02", client=client_no_amt)
        assert report_ok["minute_ready"] is True
        cache_path.write_text(json.dumps(report_ok), encoding="utf-8")
        assert access.cached_tushare_minute_permission("tok-e2e") is True
        assert resolve_active_stages()["minute_bars"] == ["tushare", "baostock"]

        # End-to-end probe -> write report -> routing for trial account (denied -> baostock)
        class _TrialClient(AccessClient):
            def __init__(self):
                super().__init__(minute=True)
                self.hits = 0

            def query(self, endpoint, fields="", **params):
                if endpoint == "stk_mins":
                    self.hits += 1
                    if self.hits > 2:
                        raise RuntimeError("抱歉，您每天最多访问该接口2次")
                return super().query(endpoint, fields=fields, **params)

        report_denied = access.check_tushare_access("tok-e2e", "2024-01-02", client=_TrialClient())
        assert report_denied["minute_ready"] is False
        cache_path.write_text(json.dumps(report_denied), encoding="utf-8")
        assert access.cached_tushare_minute_permission("tok-e2e") is False
        assert resolve_active_stages()["minute_bars"] == ["baostock"]
    finally:
        set_app_config_dir_override(prev)


# ---------------------------------------------------------------------------
# Round-3 Regressions (V06-ACCEPTANCE-BATCH1-ROUND2-REVIEW.md findings 1-8)
# ---------------------------------------------------------------------------
def test_round2_1_and_4_shared_minute_suspension_manifest_and_validation(tmp_path):
    from quantide.data.models.calendar import Calendar
    from quantide.service.local_market_rules import LocalMarketIncomplete, read_store_suspensions
    from quantide.service.minute_gaps import (
        coverage_starts,
        record_suspensions,
        suspension_evidence,
    )

    data_dir = tmp_path / "data"
    bars_dir = data_dir / "bars"
    bars_dir.mkdir(parents=True)
    store = SimpleNamespace(_store_path=bars_dir / "minute30")
    manifest_path = bars_dir / "minute30.suspensions.json"

    # 1. Legacy unversioned minute manifest must return empty in BOTH readers (while daily keeps compat)
    manifest_path.write_text(json.dumps({"000001.SZ": ["2025-01-02"]}), encoding="utf-8")
    (bars_dir / "daily.suspensions.json").write_text(
        json.dumps({"000002.SZ": ["2025-01-02"]}), encoding="utf-8"
    )
    assert suspension_evidence(store) == {}  # type: ignore[arg-type]
    df_daily_only = read_store_suspensions(data_dir)
    assert df_daily_only.to_dicts() == [{"date": datetime.date(2025, 1, 2), "asset": "000002.SZ"}]

    # 2. v2 manifest written by formal writer -> BOTH readers see the exact same suspension
    record_suspensions(
        store,  # type: ignore[arg-type]
        "000001.SZ",
        datetime.date(2025, 1, 2),
        datetime.date(2025, 1, 3),
        {datetime.date(2025, 1, 2)},
    )
    assert suspension_evidence(store) == {"000001.SZ": ["2025-01-02"]}  # type: ignore[arg-type]
    df_both = read_store_suspensions(data_dir)
    assert {"date": datetime.date(2025, 1, 2), "asset": "000001.SZ"} in df_both.to_dicts()

    # 3. v2 with source != "explicit_suspension" (e.g. "inferred") must be ignored by BOTH
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "source": "inferred",
                "assets": {"000001.SZ": ["2025-01-02"]},
            }
        ),
        encoding="utf-8",
    )
    assert suspension_evidence(store) == {}  # type: ignore[arg-type]
    assert {row["asset"] for row in read_store_suspensions(data_dir).to_dicts()} == {"000002.SZ"}

    # 4. Invalid date in explicit v2 manifest: coverage_starts skips cleanly, local snapshot rejects
    import polars as pl

    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "source": "explicit_suspension",
                "assets": {"000001.SZ": ["not-a-date", "2025-01-02"]},
            }
        ),
        encoding="utf-8",
    )
    assert suspension_evidence(store) == {"000001.SZ": ["2025-01-02"]}  # type: ignore[arg-type]
    with pytest.raises(LocalMarketIncomplete, match="非法日期"):
        read_store_suspensions(data_dir)

    cal_path = tmp_path / "calendar.parquet"
    pd.DataFrame(
        {
            "date": [datetime.date(2025, 1, 2), datetime.date(2025, 1, 3)],
            "is_open": [1, 1],
        }
    ).to_parquet(cal_path)
    cal = Calendar().load(cal_path)
    empty_min_store = SimpleNamespace(
        _store_path=bars_dir / "minute30",
        get=lambda **kw: pl.DataFrame(
            schema={
                "date": pl.Datetime("ms"),
                "asset": pl.Utf8,
                "open": pl.Float64,
                "high": pl.Float64,
                "low": pl.Float64,
                "close": pl.Float64,
            }
        ).lazy(),
    )
    import quantide.service.minute_gaps as mg

    orig_cal = mg.__dict__.get("calendar")
    del orig_cal
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("quantide.data.models.calendar.calendar", cal)
        mp.setattr("quantide.service.minute_gaps._asset_lifespans", lambda: {})
        starts = coverage_starts(
            empty_min_store,  # type: ignore[arg-type]
            ["000001.SZ"],
            datetime.date(2025, 1, 2),
            datetime.date(2025, 1, 3),
            30,
        )
        assert starts == {"000001.SZ": datetime.date(2025, 1, 3)}


def test_round2_2_jobs_index_is_readonly_and_datasource_never_echoes_raw_token(db, monkeypatch):
    from fasthtml.common import to_xml

    from quantide.web.pages.system import datasource, jobs

    # 1. Jobs index must NOT initialize or schedule jobs on GET
    sched_calls = []
    fake_sched = SimpleNamespace(
        scheduler=SimpleNamespace(get_job=lambda _jid: None),
        add_job=lambda *a, **kw: sched_calls.append(("add_job", a, kw)),
        init=lambda *a, **kw: sched_calls.append("init"),
        start=lambda *a, **kw: sched_calls.append("start"),
        _is_running=False,
    )
    monkeypatch.setattr(jobs, "scheduler", fake_sched)
    monkeypatch.setattr(jobs, "_init_job_history_table", lambda: None)
    monkeypatch.setattr(
        jobs, "_load_persisted_job_enabled_state", lambda: {"daily_bars_sync": True}
    )
    monkeypatch.setattr(jobs, "_get_job_history", lambda _jid, limit=1: [])
    fake_req = SimpleNamespace(query_params={}, url=SimpleNamespace(path="/system/jobs"))
    asyncio.run(jobs.index(fake_req))  # type: ignore[arg-type]
    assert sched_calls == []

    # 2. Datasource config card must NEVER echo saved secret token (neither admin nor user)
    secret = "super-secret-tushare-token-123456"
    cfg = {
        "data_source": "tushare",
        "tushare_token": secret,
        "epoch": "2024-01-01",
        "history_years": 1,
        "minute30_mode": "example_pool",
    }
    admin_html = to_xml(datasource._build_config_card(cfg, viewer_is_admin=True))
    user_html = to_xml(datasource._build_config_card(cfg, viewer_is_admin=False))
    assert secret not in admin_html
    assert secret not in user_html
    assert "su•••••••••••••••••••••••••••••56" in admin_html
    assert "••" not in user_html
    assert "clear_tushare_token" in admin_html
    assert "clear_tushare_token" not in user_html

    # 3. _extract_save_payload keeps token if blank & preserves, clears when checkbox checked
    kept = datasource._extract_save_payload({"data_source": "auto", "tushare_token": ""}, cfg)
    assert kept["tushare_token"] == secret
    assert kept["data_source"] == "tushare"

    cleared = datasource._extract_save_payload(
        {"data_source": "auto", "tushare_token": "", "clear_tushare_token": "1"}, cfg
    )
    assert cleared["tushare_token"] == ""
    assert cleared["data_source"] == "baostock"


def test_round2_3_early_cancel_releases_owner_and_wizard_preserves_external_minute30(
    monkeypatch,
):
    from quantide.web.pages import wizard_state, wizard_sync

    previous_status = dict(wizard_state._sync_status)
    previous_owner = wizard_sync._minute30_owner_id
    wizard_sync._minute30_owner_id = None
    wizard_state._sync_status["minute30_running"] = False

    async def _run():
        # 1. Start and immediately stop_wizard_sync in the SAME event-loop turn before _runner executes
        started = wizard_sync.start_minute30_background_sync("all_shsz")
        assert started is True
        assert wizard_sync._minute30_owner_id is not None
        assert wizard_state._sync_status["minute30_running"] is True
        await wizard_sync.stop_wizard_sync()
        assert wizard_sync._minute30_owner_id is None
        assert wizard_state._sync_status["minute30_running"] is False
        # Can cleanly re-acquire afterwards
        started2 = wizard_sync.start_minute30_background_sync("all_shsz")
        assert started2 is True

        # 2. While external minute30 owner is active, wizard reset_core_sync_status preserves minute30 state
        wizard_sync.reset_core_sync_status()
        assert wizard_sync._minute30_owner_id is not None
        assert wizard_state._sync_status["minute30_running"] is True
        await wizard_sync.stop_wizard_sync()

    try:
        asyncio.run(_run())
    finally:
        wizard_sync._minute30_owner_id = previous_owner
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(previous_status)


def test_round2_5_calendar_allows_baostock_downgrade_and_catches_interior_history_gap(
    tmp_path, monkeypatch
):
    from quantide.data.models.calendar import Calendar

    cal_path = tmp_path / "calendar.parquet"
    # Existing Tushare calendar: historical 5, 6, 7 + future 10 (today = 7)
    seed = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-05", "2025-01-06", "2025-01-07", "2025-01-10"]).astype(
                "datetime64[ms]"
            ),
            "is_open": [1, 1, 1, 1],
        }
    )
    seed.to_parquet(cal_path)
    cal = Calendar().load(cal_path)
    today = datetime.date(2025, 1, 7)

    # 1. Dropping an interior historical day (6) even while adding future day (8) MUST fail
    bad_interior = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-05", "2025-01-07", "2025-01-08"]).astype(
                "datetime64[ms]"
            ),
            "is_open": [1, 1, 1],
        }
    )
    with pytest.raises(RuntimeError, match="历史交易日"):
        cal._validate_calendar_frame(bad_interior, existing_days=cal.day_frames, today=today)

    # 2. BaoStock calendar ending at today (dropping only future 10) MUST pass
    baostock_df = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-05", "2025-01-06", "2025-01-07"]).astype(
                "datetime64[ms]"
            ),
            "is_open": [1, 1, 1],
        }
    )
    table, frames = cal._validate_calendar_frame(
        baostock_df, existing_days=cal.day_frames, today=today
    )
    assert len(frames[0]) == 3
    assert table.num_rows == 3


def test_round2_6_minute_backfill_aborts_immediately_on_auth_error(tmp_path, monkeypatch):
    import polars as pl

    from quantide.data.fetchers.budget import SourceSyncError
    from quantide.service.minute_backfill import MinuteBackfill

    calls: list[str] = []

    class _AuthFailFetcher:
        def minute_source_name(self):
            return "tushare"

        def fetch_minute_bars(self, asset, *a, **kw):
            calls.append(asset)
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        asset,
                        SourceErrorMessage("token无效", DataSourceErrorKind.AUTH_ERROR),
                    ]
                ],
            )

        def close(self):
            pass

    monkeypatch.setattr("quantide.data.get_minute_bars_store", lambda: SimpleNamespace())
    monkeypatch.setattr(
        "quantide.data.fetchers.registry.get_data_fetcher", lambda name=None: _AuthFailFetcher()
    )
    monkeypatch.setattr("quantide.service.minute_backfill._asset_lifespans", lambda: {})
    monkeypatch.setattr(
        "quantide.service.minute_gaps.coverage_starts",
        lambda store, assets, start, end, period: {a: start for a in assets},
    )
    monkeypatch.setattr(
        "quantide.data.models.stocks.stock_list",
        SimpleNamespace(
            size=3, data=pl.DataFrame({"asset": ["000001.SZ", "000002.SZ", "600000.SH"]})
        ),
    )

    import threading

    params = SimpleNamespace(
        start_date=datetime.date(2025, 1, 2),
        end_date=datetime.date(2025, 1, 3),
        minute_frequency="30",
        minute_assets=["000001.SZ", "000002.SZ", "600000.SH"],
        minute_exchanges=["SH", "SZ"],
    )
    bf = MinuteBackfill(params, threading.Event(), lambda _p: None)
    bf.end = datetime.date(2025, 1, 3)
    with pytest.raises(SourceSyncError, match="鉴权失败") as exc_info:
        bf.run()
    assert exc_info.value.kind is DataSourceErrorKind.AUTH_ERROR
    assert calls == ["000001.SZ"]


def test_round2_7_shared_required_columns_and_symbol_identity():
    from tests.init_access_support import AccessClient

    class _Pro:
        def __init__(self, rows: list[dict[str, Any]]):
            self.rows = rows

        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(self.rows)

    # 1. Missing ts_code in download is rejected with INVALID_REQUEST (no silent fill)
    f1, e1 = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2),
        pro=_Pro(
            [
                {
                    "trade_time": "2024-01-02 10:00:00",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                }
            ]
        ),
    )
    assert f1.empty and e1 and e1[0][2].kind is DataSourceErrorKind.INVALID_REQUEST

    # 2. Having `date` instead of `trade_time` is rejected by download (matching probe)
    f2, e2 = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2),
        pro=_Pro(
            [
                {
                    "ts_code": "000001.SZ",
                    "date": "2024-01-02 10:00:00",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                }
            ]
        ),
    )
    assert f2.empty and e2 and e2[0][2].kind is DataSourceErrorKind.INVALID_REQUEST

    # 3. Wrong ts_code in download is rejected
    f3, e3 = fetch_tushare_minute_bars(
        "000001.SZ",
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 2),
        pro=_Pro(
            [
                {
                    "ts_code": "000002.SZ",
                    "trade_time": "2024-01-02 10:00:00",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                }
            ]
        ),
    )
    assert f3.empty and e3 and e3[0][2].kind is DataSourceErrorKind.INVALID_REQUEST

    # 4. Probe also rejects wrong ts_code as incompatible
    class _MismatchClient(AccessClient):
        def query(self, endpoint, fields="", **params):
            df = super().query(endpoint, fields=fields, **params)
            if endpoint == "stk_mins":
                df["ts_code"] = "000002.SZ"
            return df

    rep = access.check_tushare_access("tok", "2024-01-02", client=_MismatchClient(minute=True))
    stk = next(r for r in rep["checks"] if r["endpoint"] == "stk_mins")
    assert stk["status"] == "incompatible"


def test_round2_8_precise_quota_phrases_priority_summary_and_token_bound_denial(
    tmp_path, monkeypatch
):
    import quantide.data.fetchers.tushare_minute as tm
    from quantide.data.fetchers.budget import classify_source_error

    # 1. "daily maintenance timeout" must NOT become QUOTA_EXHAUSTED or denied
    assert classify_source_error("daily maintenance timeout") is DataSourceErrorKind.TRANSIENT
    status, _ = access._failure_status(
        RuntimeError("daily maintenance timeout"), endpoint="stk_mins"
    )
    assert status == "unavailable"

    class _TimeoutPro:
        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("daily maintenance timeout")

    monkeypatch.setattr(
        tm, "_MINUTE_PACER", SimpleNamespace(wait=lambda: None, slow_down=lambda: 20.0)
    )
    _, errs = fetch_tushare_minute_bars(
        "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 2), pro=_TimeoutPro()
    )
    assert errs and errs[0][2].kind is DataSourceErrorKind.TRANSIENT

    # 2. Burst summary prioritizes denied/rate_limited over a concurrent unavailable timeout
    summary = access._summarize_minute_burst(
        "30 分钟历史线",
        [
            {
                "endpoint": "stk_mins",
                "label": "30 分钟历史线",
                "status": "unavailable",
                "message": "timeout",
            },
            {
                "endpoint": "stk_mins",
                "label": "30 分钟历史线",
                "status": "rate_limited",
                "message": "受限",
            },
        ],
        total=20,
    )
    assert summary["status"] == "denied"

    # 3. Dynamic MultiSourceDataFetcher clears minute denial automatically when token changes
    prev = set_app_config_dir_override(tmp_path)
    try:
        active_token = {"val": "tok-old"}
        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
        monkeypatch.setattr(
            "quantide.config.settings.get_tushare_token", lambda: active_token["val"]
        )

        class _TokenAwareTushare:
            def fetch_minute_bars(self, asset, *a, **kw):
                if active_token["val"] == "tok-old":
                    return (
                        pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                        [
                            [
                                "stk_mins",
                                asset,
                                SourceErrorMessage("无权限", DataSourceErrorKind.PERMISSION_DENIED),
                            ]
                        ],
                    )
                return (
                    pd.DataFrame(
                        [
                            {
                                "date": pd.Timestamp("2024-01-02 10:00:00"),
                                "asset": asset,
                                "open": 10.0,
                                "high": 10.5,
                                "low": 9.9,
                                "close": 10.2,
                                "volume": 100.0,
                                "amount": 1020.0,
                            }
                        ]
                    )[STANDARD_MINUTE_BAR_COLUMNS],
                    [],
                )

        class _OkBao:
            def fetch_minute_bars(self, asset, *a, **kw):
                return (
                    pd.DataFrame(
                        [
                            {
                                "date": pd.Timestamp("2024-01-02 10:00:00"),
                                "asset": asset,
                                "open": 10.0,
                                "high": 10.5,
                                "low": 9.9,
                                "close": 10.2,
                                "volume": 100.0,
                                "amount": 1020.0,
                            }
                        ]
                    )[STANDARD_MINUTE_BAR_COLUMNS],
                    [],
                )

        multi = MultiSourceDataFetcher(
            fetchers={"tushare": _TokenAwareTushare(), "baostock": _OkBao()},
            dynamic=True,
        )
        # Denied on tok-old -> falls back to baostock for tok-old
        multi.fetch_minute_bars("000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3))
        assert multi.minute_source_name() == "baostock"

        # Switching to tok-new invalidates runtime denial immediately
        active_token["val"] = "tok-new"
        assert multi.minute_source_name() == "tushare"
        f_new, e_new = multi.fetch_minute_bars(
            "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)
        )
        assert e_new == [] and not f_new.empty
        assert multi.minute_source_name() == "tushare"
    finally:
        set_app_config_dir_override(prev)


def test_round3_1_bootstrap_runtime_starts_services_idempotently(monkeypatch):
    from starlette.applications import Starlette

    import quantide.app_factory as app_factory_mod
    import quantide.core.runtime as runtime_mod
    import quantide.service.data_readiness as readiness_mod
    import quantide.service.factor_tracking as factor_mod
    import quantide.service.lifecycle as lifecycle_mod
    import quantide.web.pages.system.jobs as jobs_mod
    from quantide.web.pages.wizard_runtime import bootstrap_runtime_for_initialized_app

    app = Starlette()
    app.state.runtime = None
    app.state.startup_error = None
    app.state.root_app = app

    calls: list[str] = []
    monkeypatch.setattr(jobs_mod, "_init_scheduler_jobs", lambda: calls.append("init_jobs"))
    monkeypatch.setattr(
        "quantide.service.quote_observation.observation.start",
        lambda: calls.append("observation_start"),
    )
    monkeypatch.setattr(
        readiness_mod,
        "data_readiness_monitor",
        SimpleNamespace(start=lambda: calls.append("readiness_start")),
    )
    monkeypatch.setattr(
        factor_mod,
        "factor_tracking_service",
        SimpleNamespace(
            start=lambda recover=False: calls.append("factor_start"),
            stop=lambda: calls.append("factor_stop"),
        ),
    )
    monkeypatch.setattr(
        "quantide.core.scheduler.scheduler",
        SimpleNamespace(stop=lambda wait=True: calls.append("sched_stop")),
    )

    # Booting uninitialized (runtime=None) does not start scheduler jobs
    lifecycle_mod.start_runtime_services(app)
    assert calls.count("init_jobs") == 0

    # Completing wizard mounts runtime and starts runtime services exactly once
    fake_runtime = SimpleNamespace()
    monkeypatch.setattr("quantide.data.init_data", lambda *a, **kw: None)
    monkeypatch.setattr(
        runtime_mod,
        "RuntimeBootstrap",
        lambda: SimpleNamespace(bootstrap=lambda: fake_runtime),
    )
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_runtime_manager",
        SimpleNamespace(bootstrap_from_runtime=lambda rt: None),
    )
    monkeypatch.setattr(app_factory_mod, "_attach_runtime_to_app_states", lambda rt: None)

    bootstrap_runtime_for_initialized_app(app)
    assert app.state.runtime is fake_runtime
    assert calls.count("init_jobs") == 1
    assert calls.index("observation_start") < calls.index("init_jobs")
    assert app.state.runtime_services_started is True

    # Repeated calls remain idempotent
    bootstrap_runtime_for_initialized_app(app)
    lifecycle_mod.start_runtime_services(app)
    assert calls.count("init_jobs") == 1
    assert calls.count("observation_start") == 1


def test_round3_4_reenabling_startup_disabled_job_registers_apscheduler(db, monkeypatch):
    import quantide.web.pages.system.jobs as jobs_mod
    from quantide.core.scheduler import SchedulerManager

    # Keep real APScheduler registration and next-run calculation, without
    # dispatching startup maintenance into another test's market profile.
    mgr = SchedulerManager.__wrapped__()
    mgr.init()
    mgr.start()
    mgr.pause()
    monkeypatch.setattr(jobs_mod, "scheduler", mgr)

    prev_state = dict(jobs_mod._job_enabled_state)
    try:
        jobs_mod._job_enabled_state.clear()
        jobs_mod._save_job_enabled_state("calendar_sync", False)

        jobs_mod._init_scheduler_jobs()
        assert mgr.scheduler.get_job("data_maintenance_startup") is not None
        assert mgr.scheduler.get_job("calendar_sync") is None

        jobs_mod._toggle_job("calendar_sync", True)
        registered = mgr.scheduler.get_job("calendar_sync")
        assert registered is not None
        assert registered.next_run_time is not None
        assert jobs_mod._load_persisted_job_enabled_state()["calendar_sync"] is True
    finally:
        mgr.stop(wait=True)
        jobs_mod._job_enabled_state.clear()
        jobs_mod._job_enabled_state.update(prev_state)


@pytest.mark.asyncio
async def test_round3_2_wizard_completion_does_not_clobber_active_minute30_owner(
    tmp_path, monkeypatch
):
    from quantide.service.data_sync import SyncParams, data_sync_service
    from quantide.service.minute30_plan import Minute30Request
    from quantide.web.pages import wizard_state, wizard_sync

    prev_status = dict(wizard_state._sync_status)
    prev_owner = wizard_sync._minute30_owner_id
    try:
        wizard_state._sync_status.update(
            {
                "minute30_mode": "all_shsz",
                "minute30_running": True,
                "minute30_done": False,
                "minute30_progress": 60,
                "minute30_message": "全部沪深同步中",
                "minute30_error": None,
            }
        )
        wizard_sync._minute30_owner_id = "settings-owner-1"

        state_stub = SimpleNamespace(
            app_home=tmp_path,
            history_start_date=datetime.date(2024, 1, 2),
            epoch=datetime.date(2024, 1, 2),
            minute30_mode="example_pool",
        )
        monkeypatch.setattr(
            "quantide.service.init_wizard.init_wizard",
            SimpleNamespace(
                get_state=lambda force_refresh=False: state_stub,
                complete_initialization=lambda: None,
            ),
        )
        monkeypatch.setattr("quantide.data.init_data", lambda *a, **kw: None)
        monkeypatch.setattr("quantide.data.models.calendar.calendar.update", lambda: None)
        monkeypatch.setattr(
            "quantide.data.models.calendar.calendar.last_trade_date",
            lambda: datetime.date(2024, 1, 5),
        )
        monkeypatch.setattr(
            wizard_sync,
            "published_history_end",
            lambda d: datetime.date(2024, 1, 5),
        )
        monkeypatch.setattr(
            data_sync_service,
            "create_task",
            lambda params: SimpleNamespace(task_id="core-task-1"),
        )

        async def _fake_wait(task_id):
            return None

        monkeypatch.setattr(wizard_sync, "_wait_for_pipeline", _fake_wait)
        monkeypatch.setattr(
            wizard_sync,
            "_minute30_request",
            lambda s: Minute30Request(
                mode="example_pool",
                assets=["000001.SZ"],
                start=datetime.date(2024, 1, 2),
                end=datetime.date(2024, 1, 5),
                downloads=True,
                label="示例标的",
            ),
        )
        monkeypatch.setattr(
            wizard_sync,
            "_build_minute30_params",
            lambda req, s, e: SyncParams(s, e, include_minute=True),
        )

        await wizard_sync._run_data_sync()

        assert wizard_sync._minute30_owner_id == "settings-owner-1"
        assert wizard_state._sync_status["minute30_mode"] == "all_shsz"
        assert wizard_state._sync_status["minute30_progress"] == 60
        assert wizard_state._sync_status["minute30_message"] == "全部沪深同步中"
    finally:
        wizard_sync._minute30_owner_id = prev_owner
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(prev_status)


def test_round3_3_strict_v2_suspension_manifest_rejects_corrupt_entries(tmp_path):
    from quantide.service.local_market_rules import LocalMarketIncomplete, read_store_suspensions
    from quantide.service.minute_gaps import suspension_evidence

    bars_dir = tmp_path / "bars"
    bars_dir.mkdir(parents=True, exist_ok=True)
    manifest = bars_dir / "minute30.suspensions.json"
    store = SimpleNamespace(_store_path=bars_dir / "minute30")

    # 1. Trailing garbage date string is rejected (no [:10] truncation!)
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "source": "explicit_suspension",
                "assets": {"000001.SZ": ["2026-12-07-not-a-date"]},
            }
        ),
        encoding="utf-8",
    )
    assert suspension_evidence(store) == {}
    with pytest.raises(LocalMarketIncomplete):
        read_store_suspensions(tmp_path)

    # 2. Non-list asset value raises LocalMarketIncomplete in strict reader
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "source": "explicit_suspension",
                "assets": {"000001.SZ": "2026-12-07"},
            }
        ),
        encoding="utf-8",
    )
    assert suspension_evidence(store) == {}
    with pytest.raises(LocalMarketIncomplete):
        read_store_suspensions(tmp_path)


def test_round3_5_calendar_preserves_pre_epoch_history_after_epoch_advance(tmp_path, monkeypatch):
    import pyarrow as pa

    from quantide.data.models.calendar import Calendar

    cal = Calendar()
    cal._path = tmp_path / "calendar.parquet"
    old_rows = pd.DataFrame(
        [
            {"date": datetime.date(2000, 1, 4), "is_open": 1},
            {"date": datetime.date(2005, 1, 4), "is_open": 1},
        ]
    )
    cal._data = pa.Table.from_pandas(old_rows)
    cal.day_frames, cal.week_frames, cal.month_frames = cal._build_frames_arrow(cal._data)

    monkeypatch.setattr(
        "quantide.data.models.calendar.get_epoch", lambda: datetime.date(2005, 1, 1)
    )
    seen_starts: list[datetime.date] = []

    class _PartialFetcher:
        def fetch_calendar(self, epoch: datetime.date) -> pd.DataFrame:
            seen_starts.append(epoch)
            # Even if upstream ignores fetch_start and returns only 2005+, pre-2005 is kept
            return pd.DataFrame(
                [
                    {"date": datetime.date(2005, 1, 4), "is_open": 1},
                    {"date": datetime.date(2024, 1, 2), "is_open": 1},
                ]
            )

    monkeypatch.setattr("quantide.data.models.calendar.get_data_fetcher", lambda: _PartialFetcher())
    cal.update()
    assert seen_starts == [datetime.date(2000, 1, 4)]
    saved_dates = {
        d.date() if isinstance(d, datetime.datetime) else d for d in cal.day_frames.to_pylist()
    }
    assert saved_dates == {
        datetime.date(2000, 1, 4),
        datetime.date(2005, 1, 4),
        datetime.date(2024, 1, 2),
    }


def test_round3_6_mixed_auth_trial_and_suspend_d_auth_abort_batch(monkeypatch):
    import threading

    import quantide.data.fetchers.tushare_minute as tm
    from quantide.data.fetchers.budget import SourceSyncError, classify_source_error
    from quantide.service import data_source_access as access
    from quantide.service.minute_backfill import MinuteBackfill

    # Mixed auth + trial text classifies strictly as AUTH_ERROR / invalid_token
    mixed_msg = "401 Unauthorized: token无效，每天最多试用5次"
    assert classify_source_error(mixed_msg) is DataSourceErrorKind.AUTH_ERROR
    status, _ = access._failure_status(RuntimeError(mixed_msg), endpoint="stk_mins")
    assert status == "invalid_token"

    # Mixed error in MultiSourceDataFetcher never falls back to BaoStock
    bao_calls: list[str] = []

    class _MixedFailTushare:
        def fetch_minute_bars(self, asset, start_date=None, end_date=None, **kw):
            return (
                pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                [
                    [
                        "stk_mins",
                        asset,
                        SourceErrorMessage(mixed_msg, classify_source_error(mixed_msg)),
                    ]
                ],
            )

    class _BaoTrap:
        def fetch_minute_bars(self, asset, *a, **kw):
            bao_calls.append(asset)
            return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), []

    multi = MultiSourceDataFetcher(
        fetchers={"tushare": _MixedFailTushare(), "baostock": _BaoTrap()},
        stages={"minute_bars": ["tushare", "baostock"]},
    )
    frame, errs = multi.fetch_minute_bars(
        "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 2)
    )
    assert frame.empty and errs and errs[0][2].kind is DataSourceErrorKind.AUTH_ERROR
    assert bao_calls == []

    # suspend_d AUTH_ERROR aborts MinuteBackfill batch on stock #1
    class _AuthSuspendPro:
        def suspend_d(self, **kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("401 Unauthorized: invalid token")

    monkeypatch.setattr(
        tm, "_MINUTE_PACER", SimpleNamespace(wait=lambda: None, slow_down=lambda: 20.0)
    )
    with pytest.raises(SourceSyncError) as exc_info:
        tm.fetch_tushare_trading_status(
            "000001.SZ",
            datetime.date(2024, 1, 2),
            datetime.date(2024, 1, 2),
            pro=_AuthSuspendPro(),
        )
    assert exc_info.value.kind is DataSourceErrorKind.AUTH_ERROR

    attempted: list[str] = []

    class _AdapterAuthOnStatus:
        def minute_source_name(self):
            return "tushare"

        def fetch_minute_bars(self, asset, *a, **kw):
            attempted.append(asset)
            return pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS), []

        def fetch_trading_status(self, asset, start, end):
            raise SourceSyncError("401 Unauthorized", kind=DataSourceErrorKind.AUTH_ERROR)

        def close(self):
            pass

    monkeypatch.setattr("quantide.data.get_minute_bars_store", lambda: SimpleNamespace())
    monkeypatch.setattr("quantide.service.minute_backfill._asset_lifespans", lambda: {})
    monkeypatch.setattr(
        "quantide.data.models.calendar.calendar",
        SimpleNamespace(
            is_trade_day=lambda d: d == datetime.date(2024, 1, 2),
            get_frames=lambda start, end, frame_type: (
                [datetime.date(2024, 1, 2)] if start <= datetime.date(2024, 1, 2) <= end else []
            ),
        ),
    )
    monkeypatch.setattr(
        "quantide.data.fetchers.registry.get_data_fetcher",
        lambda name=None: _AdapterAuthOnStatus(),
    )
    monkeypatch.setattr(
        "quantide.service.minute_backfill._minute_history_end",
        lambda d: datetime.date(2024, 1, 2),
    )
    monkeypatch.setattr(
        "quantide.service.minute_backfill.resolve_minute_assets",
        lambda assets, **kw: ["000001.SZ", "000002.SZ"],
    )
    monkeypatch.setattr(
        "quantide.service.minute_gaps.coverage_starts",
        lambda *a, **kw: {
            "000001.SZ": datetime.date(2024, 1, 2),
            "000002.SZ": datetime.date(2024, 1, 2),
        },
    )
    bf = MinuteBackfill(
        SimpleNamespace(
            start_date=datetime.date(2024, 1, 2),
            end_date=datetime.date(2024, 1, 2),
            minute_frequency="30",
            minute_assets=["000001.SZ", "000002.SZ"],
            minute_exchanges=["SZ"],
        ),
        threading.Event(),
        lambda ev: None,
    )
    with pytest.raises(SourceSyncError) as bf_exc:
        bf.run()
    assert bf_exc.value.kind is DataSourceErrorKind.AUTH_ERROR
    assert attempted == ["000001.SZ"]


def test_round3_7_clips_out_of_range_bars_and_probe_validates_normalized_rows():
    from quantide.service import data_source_access as access
    from quantide.service.minute_coverage import require_minute_coverage
    from tests.init_access_support import AccessClient

    def _session_rows(asset: str, day: datetime.date) -> list[dict[str, Any]]:
        times = [
            "10:00:00",
            "10:30:00",
            "11:00:00",
            "11:30:00",
            "13:30:00",
            "14:00:00",
            "14:30:00",
            "15:00:00",
        ]
        return [
            {
                "ts_code": asset,
                "trade_time": f"{day.isoformat()} {t}",
                "open": 10.0,
                "high": 10.5,
                "low": 9.8,
                "close": 10.2,
                "vol": 1000.0,
                "amount": 10000.0,
            }
            for t in times
        ]

    day6 = datetime.date(2024, 1, 5)
    day7 = datetime.date(2024, 1, 8)
    raw_df = pd.DataFrame(_session_rows("000001.SZ", day6) + _session_rows("000001.SZ", day7))

    class _OverbroadPro:
        def stk_mins(self, **kwargs: Any) -> pd.DataFrame:
            return raw_df

    clipped, errs = fetch_tushare_minute_bars("000001.SZ", day7, day7, pro=_OverbroadPro())
    assert errs == []
    assert set(pd.to_datetime(clipped["date"]).dt.date) == {day7}

    # Unclipped out-of-range frame fails require_minute_coverage explicitly
    class _Cal:
        def is_trade_day(self, d: datetime.date) -> bool:
            return d in {day6, day7}

        def get_frames(self, start, end, frame_type):
            return [d for d in (day6, day7) if start <= d <= end]

    bad_coverage_df = pd.DataFrame(
        [
            {
                "date": pd.Timestamp(r["trade_time"]),
                "asset": r["ts_code"],
                "open": 10.0,
                "high": 10.5,
                "low": 9.8,
                "close": 10.2,
                "volume": 10.0,
                "amount": 10.0,
            }
            for r in raw_df.to_dict("records")
        ]
    )
    with pytest.raises(RuntimeError, match="请求区间之外"):
        require_minute_coverage(bad_coverage_df, day7, day7, "30", _Cal())

    # Probe rejects null trade_time or unparseable price rows as incompatible
    class _CorruptSampleClient(AccessClient):
        def query(self, endpoint, fields="", **params):
            df = super().query(endpoint, fields=fields, **params)
            if endpoint == "stk_mins":
                df["trade_time"] = None
                df["close"] = "not-a-number"
            return df

    rep = access.check_tushare_access("tok", "2024-01-02", client=_CorruptSampleClient(minute=True))
    stk = next(r for r in rep["checks"] if r["endpoint"] == "stk_mins")
    assert stk["status"] == "incompatible"


def test_round3_8_inflight_token_swap_and_close_reset(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override

    prev = set_app_config_dir_override(tmp_path)
    try:
        active_token = {"val": "token-A"}
        tushare_seen_tokens: list[str] = []

        monkeypatch.setattr("quantide.config.settings.get_data_source", lambda: "tushare")
        monkeypatch.setattr(
            "quantide.config.settings.get_tushare_token", lambda: active_token["val"]
        )

        class _InflightSwapTushare:
            def fetch_minute_bars(self, asset, *a, **kw):
                used = active_token["val"]
                tushare_seen_tokens.append(used)
                if used == "token-A":
                    # Simulate admin changing token to token-B while token-A call is in flight
                    active_token["val"] = "token-B"
                    return (
                        pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                        [
                            [
                                "stk_mins",
                                asset,
                                SourceErrorMessage("无权限", DataSourceErrorKind.PERMISSION_DENIED),
                            ]
                        ],
                    )
                return (
                    pd.DataFrame(
                        [
                            {
                                "date": pd.Timestamp("2024-01-02 10:00:00"),
                                "asset": asset,
                                "open": 10.0,
                                "high": 10.5,
                                "low": 9.9,
                                "close": 10.2,
                                "volume": 100.0,
                                "amount": 1020.0,
                            }
                        ]
                    )[STANDARD_MINUTE_BAR_COLUMNS],
                    [],
                )

        class _OkBao:
            def fetch_minute_bars(self, asset, *a, **kw):
                return (
                    pd.DataFrame(
                        [
                            {
                                "date": pd.Timestamp("2024-01-02 10:00:00"),
                                "asset": asset,
                                "open": 10.0,
                                "high": 10.5,
                                "low": 9.9,
                                "close": 10.2,
                                "volume": 100.0,
                                "amount": 1020.0,
                            }
                        ]
                    )[STANDARD_MINUTE_BAR_COLUMNS],
                    [],
                )

        multi = MultiSourceDataFetcher(
            fetchers={"tushare": _InflightSwapTushare(), "baostock": _OkBao()},
            dynamic=True,
        )
        # Call 1 starts with token-A, swaps to token-B in flight, then token-A returns denial
        multi.fetch_minute_bars("000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 2))
        # Current token is token-B -> denial was bound to token-A so token-B is NOT marked denied!
        assert multi.minute_source_name() == "tushare"
        f_b, e_b = multi.fetch_minute_bars(
            "000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 2)
        )
        assert e_b == [] and not f_b.empty
        assert tushare_seen_tokens == ["token-A", "token-B"]

        # Reset back to token-A so token-A gets denied, then verify close() clears fingerprint
        active_token["val"] = "token-A"
        # Prevent swap in a simpler second fetcher to test close() cleanly
        multi2 = MultiSourceDataFetcher(
            fetchers={
                "tushare": SimpleNamespace(
                    fetch_minute_bars=lambda asset, *a, **kw: (
                        pd.DataFrame(columns=STANDARD_MINUTE_BAR_COLUMNS),
                        [
                            [
                                "stk_mins",
                                asset,
                                SourceErrorMessage("无权限", DataSourceErrorKind.PERMISSION_DENIED),
                            ]
                        ],
                    )
                ),
                "baostock": _OkBao(),
            },
            dynamic=True,
        )
        multi2.fetch_minute_bars("000001.SZ", datetime.date(2024, 1, 2), datetime.date(2024, 1, 2))
        assert multi2._tushare_minute_denied_token_fp is not None
        assert multi2.minute_source_name() == "baostock"
        multi2.close()
        assert multi2._tushare_minute_denied_token_fp is None
        assert multi2.minute_source_name() == "tushare"
    finally:
        set_app_config_dir_override(prev)
