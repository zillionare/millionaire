"""FR-6003 #3: a real strict CLI ablation is readable from the existing report.

This is the isolated end-to-end proof that the *completed* strict CLI report
reaches a user-openable route read-only.  It runs the real
``millionaire backtest run --ablation-vs ... --remove-source-interval 1d`` child
process on a fixed local market, then opens the *existing*
``/strategy/backtest/{portfolio_id}`` report for both executed runs and requires
the verified slot attribution to be there.  Nothing is stuffed into a session or
a card: the route reads the association the runner wrote onto the run's existing
audit binding, keyed by the trusted run/experiment id.

It also proves the reader stays silent for a run without an association, a wrong
id, and a record from another profile, and that a degraded (partial /
unavailable) association is never shown as a success.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import polars as pl
import pytest

from quantide.core.enums import BrokerKind
from quantide.data.models.app_state import AppState
from quantide.data.models.entities import Portfolio
from quantide.data.sqlite import db
from quantide.service import factor_presets, init_wizard
from tests.e2e.support.minute_seed import minute_bars_from_daily
from tests.e2e.support.system_settings_session import open_system_settings_client

pytestmark = [pytest.mark.e2e]

REPO = Path(__file__).resolve().parents[3]
CALENDAR = REPO / "tests" / "assets" / "baseline_calendar.parquet"
ASSETS = tuple(f"{index:06d}.SZ" for index in range(20))
MINUTE_FEATURES = ("m30_open_return", "m30_vwap_dev", "m30_volume_ratio")
DAILY_FEATURES = (
    "rev_5d_shrink_vol",
    "ma20_slope",
    "intraday_ret",
    "overnight_gap",
    "vol_ratio_5_20",
)
PARAMS = {
    "pool": list(ASSETS),
    "top_k": 3,
    "train_window_bars": 480,
    "retrain_bars": 40,
    "min_history_bars": 60,
    "fill_mode": "next_open",
    "slippage": 0.001,
}
START = "2024-05-06"
END = "2024-05-10"


def _pin_profile(config: Path, market: Path, logs: Path) -> None:
    """Point this process at the isolated profile after any test import."""
    os.environ["QUANTIDE_CONFIG_HOME"] = str(config)
    os.environ["QUANTIDE_DATA_HOME"] = str(market)
    os.environ["QUANTIDE_LOG_HOME"] = str(logs)


def _daily_frame(sessions: list[dt.date]) -> pl.DataFrame:
    rows = []
    for day_index, day in enumerate(sessions):
        for asset_index, asset in enumerate(ASSETS):
            price = 10.0 + asset_index * 0.05 + 0.002 * day_index
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": price,
                    "high": price * 1.01,
                    "low": price * 0.99,
                    "close": price * (1.0 + 0.001 * asset_index),
                    "volume": 100_000.0,
                    "amount": price * 100_000.0,
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": price * 1.1,
                    "down_limit": price * 0.9,
                }
            )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def _seed_store(home: Path) -> None:
    from quantide.data.models.calendar import calendar

    calendar.load(CALENDAR, fetch_missing=False)
    sessions = list(calendar.get_trade_dates(dt.date(2023, 9, 1), dt.date(2024, 6, 28)))
    daily = _daily_frame(sessions)
    minute = minute_bars_from_daily(daily, assets=ASSETS, sessions=sessions)
    data = home / "data"
    (data / "bars" / "daily").mkdir(parents=True)
    (data / "bars" / "minute30").mkdir(parents=True)
    shutil.copy2(CALENDAR, data / "calendar.parquet")
    daily.write_parquet(data / "bars" / "daily" / "part-0.parquet")
    minute.write_parquet(data / "bars" / "minute30" / "part-0.parquet")
    pl.DataFrame(
        {
            "asset": list(ASSETS),
            "name": list(ASSETS),
            "list_date": [dt.date(2000, 1, 1)] * len(ASSETS),
            "delist_date": [None] * len(ASSETS),
        },
        schema={
            "asset": pl.Utf8,
            "name": pl.Utf8,
            "list_date": pl.Date,
            "delist_date": pl.Date,
        },
    ).write_parquet(data / "stock_list.parquet")


def _save_app_state(market: Path) -> None:
    init_wizard.init_wizard.save_state(
        AppState(
            app_home=str(market),
            init_completed=True,
            init_step=6,
            data_source="tushare",
            tushare_token="",
            epoch=dt.date(2024, 1, 1),
        )
    )


def _run_strict_cli(tmp_path: Path, config: Path, market: Path, logs: Path) -> dict:
    runner = tmp_path / "cli_runner.py"
    runner.write_text(
        "from quantide.cli import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config),
        "QUANTIDE_DATA_HOME": str(market),
        "QUANTIDE_LOG_HOME": str(logs),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    completed = subprocess.run(
        [
            sys.executable,
            str(runner),
            "backtest",
            "run",
            "--strategy",
            "LightGBM30mStrategy",
            "--ablation-vs",
            "m30_full",
            "--remove-source-interval",
            "1d",
            "--start",
            START,
            "--end",
            END,
            "--json",
        ],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    assert "NaN" not in completed.stdout and "Infinity" not in completed.stdout
    return json.loads(completed.stdout)


def _page(client, portfolio_id: str) -> str:
    response = client.get(f"/strategy/backtest/{portfolio_id}")
    assert response.status_code == 200
    return response.text


def _attribution_block(html: str) -> str:
    match = re.search(r'id="strict-attribution".*?(?=<div id="modal-container")', html, re.S)
    if match is None:
        return ""
    return " ".join(re.sub(r"<[^>]+>", " ", match.group(0)).split())


def _rewrite_association(config: Path, portfolio_id: str, status: str) -> None:
    path = config / "backtest-audit-bindings.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    association = payload["bindings"][portfolio_id]["strict_attribution"]
    association["attribution"]["status"] = status
    association["attribution"]["reason"] = "review: degraded association"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _mutate_association(config: Path, original: dict, portfolio_id: str, mutate) -> None:
    """Publish one hand-edited association derived from the untouched original."""
    path = config / "backtest-audit-bindings.json"
    payload = json.loads(json.dumps(original))
    mutate(payload["bindings"][portfolio_id]["strict_attribution"])
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.timeout(900)
def test_real_strict_cli_report_is_readable_from_the_existing_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    market = tmp_path / "market"
    logs = tmp_path / "logs"
    for path in (config, market, logs):
        path.mkdir()
    _pin_profile(config, market, logs)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    monkeypatch.setenv("QUANTIDE_LOG_HOME", str(logs))

    from quantide.migrations import initialize_v1_profile

    initialize_v1_profile(config, data_home=market)
    _seed_store(market)
    db.init(config / "quantide.db")
    _save_app_state(market)
    factor_presets.save_preset(
        "m30_full",
        "m30_full",
        [*MINUTE_FEATURES, *DAILY_FEATURES],
        strategy_id="LightGBM30mStrategy",
        strategy_params=dict(PARAMS),
    )

    envelope = _run_strict_cli(tmp_path, config, market, logs)
    data = envelope["data"]
    baseline_id = data["baseline"]["portfolio_id"]
    variant_id = data["variants"][0]["portfolio_id"]
    experiment_id = data["experiment_id"]
    assert envelope["status"] == "OK"
    assert data["attribution"]["status"] == "available"
    assert data["attribution"]["coverage"]["variant"]["captured_slots"] == 40

    # A plain backtest portfolio that never ran a strict ablation.
    db.init(config / "quantide.db")
    if db.get_portfolio("plain-run") is None:
        db.insert_portfolio(
            Portfolio(
                portfolio_id="plain-run",
                kind=BrokerKind.BACKTEST,
                start=dt.date(2024, 5, 6),
                end=dt.date(2024, 5, 10),
                name="LightGBM30mStrategy",
                status=False,
            )
        )

    with open_system_settings_client(config) as client:
        original = json.loads((config / "backtest-audit-bindings.json").read_text(encoding="utf-8"))
        for portfolio_id in (baseline_id, variant_id):
            html = _page(client, portfolio_id)
            block = _attribution_block(html)
            assert "严格源周期消融归因" in block, block[:400]
            assert "槽位归因" in block
            assert experiment_id in block
            assert "可用" in block
            assert "PASS" not in block
            # Both sides' verified factor sets are shown; the variant has no
            # removed daily factor in its list.
            assert MINUTE_FEATURES[0] in block
            assert DAILY_FEATURES[0] in block
            assert "40 槽" in block and "120 条" in block

        # A completed run without an association renders no attribution block.
        plain = _page(client, "plain-run")
        assert "严格源周期消融归因" not in plain
        assert "槽位归因" not in plain

        # A wrong id shows no attribution block.
        wrong = _page(client, "does-not-exist")
        assert "严格源周期消融归因" not in wrong
        assert "槽位归因" not in wrong

        # A degraded association is labelled as such, never as success.
        _rewrite_association(config, baseline_id, "partial")
        partial = _attribution_block(_page(client, baseline_id))
        assert "部分覆盖" in partial
        assert "状态：可用" not in partial
        assert "PASS" not in partial

        _rewrite_association(config, baseline_id, "unavailable")
        unavailable = _attribution_block(_page(client, baseline_id))
        assert "不可用" in unavailable
        assert "状态：可用" not in unavailable
        assert "PASS" not in unavailable

        # Reviewer counterexample 1: flipping the baseline record's role to
        # ``variant`` must not relabel it — the record is hidden, not shown as
        # the variant.
        _mutate_association(
            config,
            original,
            baseline_id,
            lambda association: association.__setitem__("role", "variant"),
        )
        relabelled = _page(client, baseline_id)
        assert "严格源周期消融归因" not in relabelled
        assert "槽位归因" not in relabelled
        # The other real record still opens normally.
        assert "严格源周期消融归因" in _page(client, variant_id)

        # Reviewer counterexample 2: ``sides.baseline`` replaced with a string
        # must not raise while rendering; the block is hidden and the report
        # page still opens.
        _mutate_association(
            config,
            original,
            baseline_id,
            lambda association: association["attribution"]["sides"].__setitem__(
                "baseline", "baseline"
            ),
        )
        malformed = _page(client, baseline_id)
        assert "严格源周期消融归因" not in malformed
        assert "槽位归因" not in malformed
        assert "收益概述" in malformed

    # Another profile that merely holds a copy of this binding must not surface
    # the association for a record it does not own.
    other_config = tmp_path / "config-other"
    other_market = tmp_path / "market-other"
    other_config.mkdir()
    other_market.mkdir()
    initialize_v1_profile(other_config, data_home=other_market)
    shutil.copy2(
        config / "backtest-audit-bindings.json", other_config / "backtest-audit-bindings.json"
    )
    _pin_profile(other_config, other_market, logs)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(other_config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(other_market))
    db.init(other_config / "quantide.db")
    _save_app_state(other_market)
    with open_system_settings_client(other_config) as client:
        cross = _page(client, baseline_id)
        assert "严格源周期消融归因" not in cross
        assert "槽位归因" not in cross
