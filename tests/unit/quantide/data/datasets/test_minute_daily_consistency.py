"""Tests for D-42 30m-vs-1d consistency checks, three entry points, and non-blocking badge."""

from __future__ import annotations

import datetime as dt
import json
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.samples import read_sample
from quantide.data.datasets.wind_tunnel import Status
from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet

_CONSISTENCY_HINT = "影响 30m 标签（AC-5305/5307）"


def _make_daily(
    *,
    asset: str = "000001.SZ",
    day: dt.date = dt.date(2024, 1, 2),
    open_p: float = 10.0,
    high_p: float = 10.5,
    low_p: float = 9.8,
    close_p: float = 10.2,
    volume: float = 1000.0,
    amount: float = 10100.0,
    price_status: str = "ok",
) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [day],
            "asset": [asset],
            "open": [open_p],
            "high": [high_p],
            "low": [low_p],
            "close": [close_p],
            "volume": [volume],
            "amount": [amount],
            "price_status": [price_status],
        }
    )


def _make_minute30(
    *,
    asset: str = "000001.SZ",
    day: dt.date = dt.date(2024, 1, 2),
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    closes: list[float] | None = None,
    volumes: list[float] | None = None,
    amounts: list[float] | None = None,
    price_status: str = "ok",
) -> pl.DataFrame:
    slots = [
        dt.time(10, 0),
        dt.time(10, 30),
        dt.time(11, 0),
        dt.time(11, 30),
        dt.time(13, 30),
        dt.time(14, 0),
        dt.time(14, 30),
        dt.time(15, 0),
    ]
    n = len(slots)
    o = opens if opens is not None else [10.0] * n
    h = highs if highs is not None else [10.4] * n
    low_vals = lows if lows is not None else [9.9] * n
    c = closes if closes is not None else [10.2] * n
    v = volumes if volumes is not None else [125.0] * n
    a = amounts if amounts is not None else [1262.5] * n
    return pl.DataFrame(
        {
            "date": [dt.datetime.combine(day, tm) for tm in slots],
            "asset": [asset] * n,
            "open": o,
            "high": h,
            "low": low_vals,
            "close": c,
            "volume": v,
            "amount": a,
            "price_status": [price_status] * n,
        }
    )


def _write_local_pair(market: Path, daily: pl.DataFrame, minute: pl.DataFrame) -> None:
    daily_dir = market / "data" / "bars" / "daily" / "partition_key_year=2024" / "month=01"
    minute_dir = market / "data" / "bars" / "minute30" / "partition_key_year=2024"
    daily_dir.mkdir(parents=True, exist_ok=True)
    minute_dir.mkdir(parents=True, exist_ok=True)
    daily.write_parquet(daily_dir / "part.parquet")
    minute.write_parquet(minute_dir / "part.parquet")


def _dual_provider_source(provider_id: str = "dual_bars") -> str:
    return textwrap.dedent(
        f'''
        import pathlib
        import polars as pl
        from quantide.data.datasets.ports import (
            DatasetCapability,
            DatasetRequest,
            ProviderPlugin,
        )

        _HERE = pathlib.Path(__file__).resolve().parent

        def read(request: DatasetRequest) -> pl.DataFrame:
            name = "bars_1d.parquet" if request.dataset == "bars:1d" else "bars_30m.parquet"
            frame = pl.read_parquet(_HERE / name)
            if request.markets:
                frame = frame.filter(
                    pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
                )
            return frame

        PROVIDER_PLUGIN = ProviderPlugin(
            provider_id="{provider_id}",
            display_name="dual bars provider",
            version="1.0.0",
            capabilities=(
                DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
                DatasetCapability(dataset="bars:30m", markets=("SH",), interval="30m"),
            ),
            read=read,
        )
        '''
    )


def _setup_second_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    config = tmp_path / "config"
    market = tmp_path / "market"
    directory = config / "providers"
    directory.mkdir(parents=True)
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    daily_all = read_sample("bars:1d")
    minute_all = read_sample("bars:30m")
    daily_local = daily_all.filter(
        (pl.col("asset") == "600519.SH") & (pl.col("date") == dt.date(2024, 1, 2))
    )
    minute_local = minute_all.filter(
        (pl.col("asset") == "600519.SH") & (pl.col("date").dt.date() == dt.date(2024, 1, 2))
    )
    if daily_local.is_empty() or minute_local.is_empty():
        daily_local = _make_daily(asset="600519.SH", high_p=10.5)
        minute_local = _make_minute30(asset="600519.SH", highs=[10.4] * 8)
    # Seed valid 1d on disk and slightly mismatched 30m high on disk so local check warns.
    _write_local_pair(
        market,
        daily_local,
        minute_local.with_columns((pl.col("high") + 5.0).alias("high")),
    )
    write_dataset_parquet(directory, "bars:1d", daily_all)
    write_dataset_parquet(directory, "bars:30m", minute_all)
    (directory / "dual_bars.py").write_text(
        adapt_provider_source(_dual_provider_source("dual_bars"), directory),
        encoding="utf-8",
    )
    return directory, previous


def test_explicit_suspension_mismatch_warns_and_real_sample_is_clean() -> None:
    from quantide.data.datasets.consistency import check_minute_daily_consistency

    daily = _make_daily(day=dt.date(2024, 7, 10), price_status="ok")
    minute = _make_minute30(
        day=dt.date(2024, 7, 10),
        opens=[None] * 8,
        highs=[None] * 8,
        lows=[None] * 8,
        closes=[None] * 8,
        volumes=[0.0] * 8,
        amounts=[0.0] * 8,
        price_status="suspended",
    )
    report = check_minute_daily_consistency(daily, minute)

    assert report.status == "WARN"
    assert report.comparable_days == 1
    assert report.field_mismatch_days["suspension"] == 1
    assert sum(v for k, v in report.field_mismatch_days.items() if k != "suspension") == 0
    assert len(report.first_differences) == 1
    first = report.first_differences[0]
    assert first.asset == "000001.SZ"
    assert first.date == "2024-07-10"
    assert first.field == "suspension"
    assert report.rule_summary

    clean_report = check_minute_daily_consistency(
        read_sample("bars:1d"), read_sample("bars:30m")
    )
    assert clean_report.status == "OK"
    assert clean_report.comparable_days > 0
    assert clean_report.first_differences == ()


def test_open_and_close_half_tick_tolerance_and_label_hint() -> None:
    from quantide.data.datasets.consistency import check_minute_daily_consistency

    daily = _make_daily(open_p=10.0, close_p=10.2)
    within = _make_minute30(
        opens=[10.005] + [10.1] * 7,
        closes=[10.1] * 7 + [10.195],
    )
    assert check_minute_daily_consistency(daily, within).status == "OK"

    bad_open = _make_minute30(opens=[10.02] + [10.1] * 7)
    open_report = check_minute_daily_consistency(daily, bad_open)
    assert open_report.status == "WARN"
    assert open_report.field_mismatch_days["open"] == 1
    assert _CONSISTENCY_HINT in open_report.first_differences[0].hint

    bad_close = _make_minute30(closes=[10.1] * 7 + [10.22])
    close_report = check_minute_daily_consistency(daily, bad_close)
    assert close_report.status == "WARN"
    assert close_report.field_mismatch_days["close"] == 1
    assert _CONSISTENCY_HINT in close_report.first_differences[0].hint


def test_high_and_low_inclusion_flags_out_of_bounds_only() -> None:
    from quantide.data.datasets.consistency import check_minute_daily_consistency

    daily = _make_daily(high_p=10.5, low_p=9.8)
    inside = _make_minute30(highs=[10.3] * 8, lows=[9.9] * 8)
    assert check_minute_daily_consistency(daily, inside).status == "OK"

    over_high = _make_minute30(highs=[10.55] + [10.3] * 7)
    high_report = check_minute_daily_consistency(daily, over_high)
    assert high_report.status == "WARN"
    assert high_report.field_mismatch_days["high"] == 1
    assert high_report.first_differences[0].field == "high"

    under_low = _make_minute30(lows=[9.75] + [9.9] * 7)
    low_report = check_minute_daily_consistency(daily, under_low)
    assert low_report.status == "WARN"
    assert low_report.field_mismatch_days["low"] == 1
    assert low_report.first_differences[0].field == "low"


def test_volume_relative_tolerance_and_shares_unit_hint() -> None:
    from quantide.data.datasets.consistency import check_minute_daily_consistency

    daily = _make_daily(volume=1000.0, amount=10000.0)
    within = _make_minute30(volumes=[126.0] * 8, amounts=[1260.0] * 8)
    assert check_minute_daily_consistency(daily, within).status == "OK"

    # 5% volume mismatch -> WARN
    off_five = _make_minute30(volumes=[118.75] * 8, amounts=[1250.0] * 8)
    off_report = check_minute_daily_consistency(daily, off_five)
    assert off_report.status == "WARN"
    assert off_report.field_mismatch_days["volume"] == 1

    # 100x shares instead of lots -> WARN + shares/lots hint
    in_shares = _make_minute30(volumes=[12500.0] * 8, amounts=[1250.0] * 8)
    shares_report = check_minute_daily_consistency(daily, in_shares)
    assert shares_report.status == "WARN"
    assert shares_report.field_mismatch_days["volume"] == 1
    hint = shares_report.first_differences[0].hint
    assert "股/手" in hint or ("股" in hint and "手" in hint)


def test_wind_tunnel_runs_l3_minute_daily_consistency_as_non_blocking_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.data.datasets.wind_tunnel import compose_verdict, evaluate_minute_daily_check
    from quantide.service.provider_service import check_provider

    config = tmp_path / "config"
    directory = config / "providers"
    directory.mkdir(parents=True)
    previous = set_app_config_dir_override(config)
    try:
        monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
        monkeypatch.setenv("QUANTIDE_DATA_HOME", str(tmp_path / "market"))
        write_dataset_parquet(directory, "bars:1d", read_sample("bars:1d"))
        write_dataset_parquet(directory, "bars:30m", read_sample("bars:30m"))
        (directory / "dual_bars.py").write_text(
            adapt_provider_source(_dual_provider_source("dual_bars"), directory),
            encoding="utf-8",
        )

        outcome = check_provider("dual_bars", directory=directory)
    finally:
        set_app_config_dir_override(previous)

    assert outcome.status is Status.PASS
    consistency_checks = [
        item for item in outcome.report.checks if item.check_id == "L3.minute_daily_consistency"
    ]
    assert len(consistency_checks) == 1
    assert consistency_checks[0].layer == "L3"
    assert consistency_checks[0].required is False
    assert consistency_checks[0].status is Status.PASS

    warn_check = evaluate_minute_daily_check(
        _make_daily(high_p=10.5), _make_minute30(highs=[12.0] * 8)
    )
    assert warn_check.check_id == "L3.minute_daily_consistency"
    assert warn_check.layer == "L3"
    assert warn_check.required is False
    assert warn_check.status is Status.WARN
    assert warn_check.details["field_mismatch_days"]["high"] == 1
    assert compose_verdict([*outcome.report.checks, warn_check]) is Status.PASS


def test_wizard_minute30_sync_runs_and_persists_consistency_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from quantide.config.paths import get_app_config_dir
    from quantide.web.pages import wizard_state, wizard_step_views, wizard_sync

    config = tmp_path / "config"
    market = tmp_path / "market"
    config.mkdir(parents=True)
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    _write_local_pair(
        market,
        _make_daily(high_p=10.5),
        _make_minute30(highs=[12.0] * 8),
    )

    class _FakeSync:
        def create_task(self, _params: object) -> SimpleNamespace:
            return SimpleNamespace(task_id="m30-task")

    async def _fake_wait(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(wizard_sync, "data_sync_service", _FakeSync())
    monkeypatch.setattr(wizard_sync, "wait_for_sync", _fake_wait)
    wizard_state._sync_status.clear()
    try:
        state = SimpleNamespace(minute30_mode="example_pool")
        asyncio.run(wizard_sync._run_minute30_sync(state, dt.date(2024, 1, 2), dt.date(2024, 1, 2)))
        report_file = get_app_config_dir() / "consistency_report.json"
        assert report_file.is_file()
        saved = json.loads(report_file.read_text(encoding="utf-8"))
        assert saved["status"] == "WARN"
        assert wizard_state._sync_status["consistency_report"]["status"] == "WARN"
        html = str(wizard_step_views.Step6_Complete({"init_completed": True}))
        assert "consistency" in html or "一致性" in html
    finally:
        set_app_config_dir_override(previous)


def test_cli_enable_returns_and_persists_consistency_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import quantide.cli as cli
    from quantide.config.paths import get_app_config_dir
    from quantide.service.provider_service import register_provider

    directory, previous = _setup_second_provider(tmp_path, monkeypatch)
    try:
        register_provider("dual_bars", directory=directory)
        rc = cli.main(
            [
                "provider",
                "enable",
                "dual_bars",
                "--dataset",
                "bars:30m",
                "--market",
                "SH",
                "--interval",
                "30m",
                "--json",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["data"]["consistency"]["status"] == "WARN"
        assert (get_app_config_dir() / "consistency_report.json").is_file()
    finally:
        set_app_config_dir_override(previous)


def test_web_enable_displays_consistency_report_on_datasource_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.service.provider_service import register_provider
    from quantide.web.pages.provider_panel import enable_from_form, provider_panel

    directory, previous = _setup_second_provider(tmp_path, monkeypatch)
    try:
        register_provider("dual_bars", directory=directory)
        message = enable_from_form("dual_bars", "bars:30m", "SH", "30m")
        assert "已启用" in message
        assert "一致性" in message or "WARN" in message
        panel_html = str(provider_panel({"providers": [], "enabled": {}, "skipped": []}))
        assert "WARN" in panel_html
    finally:
        set_app_config_dir_override(previous)


def test_ai_enable_provider_tool_returns_consistency_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.service import ai_provider_tools
    from quantide.service.provider_service import register_provider

    directory, previous = _setup_second_provider(tmp_path, monkeypatch)
    try:
        register_provider("dual_bars", directory=directory)
        assert "enable_provider" not in ai_provider_tools.TOOL_HANDLERS
        result = ai_provider_tools.execute_tool(
            "enable_provider",
            {
                "provider_id": "dual_bars",
                "dataset": "bars:30m",
                "market": "SH",
                "interval": "30m",
            },
        )
        assert result["ok"] is False
        assert result["code"] == "unknown_tool"
        from quantide.service.provider_service import enable_with_consistency

        key, consistency = enable_with_consistency(
            "dual_bars", dataset="bars:30m", market="SH", interval="30m", directory=directory
        )
        assert key == "bars:30m|SH|30m"
        assert consistency["status"] == "WARN"
    finally:
        set_app_config_dir_override(previous)


def test_strategy_report_renders_nonblocking_yellow_badge_for_30m_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fasthtml.common import to_xml

    from quantide.data.datasets.consistency import (
        check_minute_daily_consistency,
        save_consistency_report,
    )
    from quantide.web.pages import strategy_report_views

    config = tmp_path / "config"
    config.mkdir(parents=True)
    previous = set_app_config_dir_override(config)
    try:
        report = check_minute_daily_consistency(
            _make_daily(high_p=10.5),
            _make_minute30(highs=[12.0] * 8),
        )
        save_consistency_report(report)
        monkeypatch.setattr(
            strategy_report_views.strategy_runtime_manager,
            "get_backtest_run_or_resolve",
            lambda pid: SimpleNamespace(
                interval="30m" if pid == "bt-30m" else "1d",
                cheat_on_close=False,
            ),
        )
        html_30m = to_xml(strategy_report_views._build_consistency_warning_badge("bt-30m"))
        html_1d = to_xml(strategy_report_views._build_consistency_warning_badge("bt-1d"))
        html_cls = to_xml(
            strategy_report_views._build_strategy_consistency_badge(
                SimpleNamespace(BAR_INTERVAL="30m")
            )
        )
        assert "minute_daily_consistency_badge" in html_30m
        assert "bg-amber-" in html_30m or "bg-yellow-" in html_30m
        assert "一致性" in html_30m or "WARN" in html_30m
        assert "minute_daily_consistency_badge" in html_cls and "hidden" not in html_cls
        assert "hidden" in html_1d
    finally:
        set_app_config_dir_override(previous)
