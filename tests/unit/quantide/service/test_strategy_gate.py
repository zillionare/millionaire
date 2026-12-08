"""Simulation gate: a local-market PASS admits paper; any change makes it stale.

The only verdict that can admit paper trading is one produced on the *current*
local market.  Sample evidence never authorises a production market, an edited
bar or parameter invalidates the verdict, and an unwired interval or an
incomplete store fails closed while its backtest still runs.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path

import polars as pl
import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.core.strategy import BaseStrategy
from quantide.data.datasets.wind_tunnel import Status
from quantide.service.local_market_snapshot import (
    LocalMarketIncomplete,
    read_local_store_market,
    read_materialized_market,
    write_local_market,
)
from quantide.service.strategy_gate import (
    LOCAL_REPLAY_GAP,
    TunnelToolError,
    canonical_backtest_config,
    config_for_run,
    current_verdict,
    declaration_for_config,
    require_backtest_paper_gate,
    run_class_check,
)
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyCheck,
    StrategyWindTunnelReport,
    TunnelInputs,
    TunnelScope,
    evaluate_strategy,
)
from quantide.strategies.templates.rule_30m import Rule30mStrategy
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy

START = dt.date(2024, 6, 3)
END = dt.date(2024, 8, 30)
THIRTY_START = dt.date(2024, 1, 2)
THIRTY_END = dt.date(2024, 1, 10)
THIRTY_SESSIONS = tuple(dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8, 9, 10))
MINUTE_PART = Path(
    "data/bars/minute30/partition_key_year=2024/partition_key_month=01/part-0.parquet"
)


class _DailyPeek30mStrategy(BaseStrategy):
    """S2 has T+1 trades; S3 exposes a same-session daily-close look-ahead."""

    STRATEGY_ID = "DailyPeek30mStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "30m 日线前视测试策略"
    BAR_INTERVAL = "30m"
    REQUIRED_DATASETS = ("bars:30m", "bars:1d")
    fill_mode = "next_open"
    PARAMS = {"symbols": ["000001.SZ"], "invest": 100_000, "fill_mode": "next_open"}

    @staticmethod
    def default_config() -> dict:
        return dict(_DailyPeek30mStrategy.PARAMS)

    def __init__(self, broker, config=None):
        super().__init__(broker, config or {})
        self.seed_buy_sent = False
        self.seed_sell_sent = False
        self.leak_buy_sent = False

    async def on_bar(self, tm: dt.datetime) -> None:
        from quantide.data.models.daily_bars import daily_bars
        from quantide.strategies.templates._pending import has_pending_order

        position = self.broker.positions.get("000001.SZ")
        if tm.date() == dt.date(2024, 1, 2) and not self.seed_buy_sent:
            self.seed_buy_sent = True
            await self.broker.buy_amount("000001.SZ", 100_000, price=0, order_time=tm)
            return
        if (
            tm.date() > dt.date(2024, 1, 2)
            and position is not None
            and int(getattr(position, "avail", 0) or 0) > 0
            and not self.seed_sell_sent
            and not has_pending_order(self.broker, "000001.SZ")
        ):
            self.seed_sell_sent = True
            await self.broker.sell(
                "000001.SZ", int(position.avail), price=0, order_time=tm
            )
            return
        if tm.date() < dt.date(2024, 1, 5) or position is not None or self.leak_buy_sent:
            return
        if has_pending_order(self.broker, "000001.SZ"):
            return
        daily = daily_bars.get_bars_in_range(
            tm.date(), tm.date(), assets=["000001.SZ"]
        )
        if daily.is_empty():
            return
        row = daily.tail(1).to_dicts()[0]
        # A same-day daily return is not knowable at an intraday decision time.
        if float(row["close"]) <= float(row["open"]) * 1.03:
            return
        self.leak_buy_sent = True
        await self.broker.buy_amount("000001.SZ", 100_000, price=0, order_time=tm)


@pytest.fixture(scope="module")
def seeded_market(tmp_path_factory) -> Path:
    """Seed a real local 1d store from the committed A-share fixture."""
    from tests.e2e.support.market_seed import seed_market_data

    home = tmp_path_factory.mktemp("local-market")
    seed_market_data(home)
    return home


@pytest.fixture
def market(tmp_path, seeded_market, monkeypatch):
    """Copy the seeded store so one test's mutation cannot leak into another."""
    home = tmp_path / "market"
    shutil.copytree(seeded_market, home)
    monkeypatch.setattr("quantide.config.settings.get_data_home", lambda: str(home))
    return home


@pytest.fixture(autouse=True)
def isolated_report_store(tmp_path):
    previous = set_app_config_dir_override(tmp_path / "config")
    yield
    set_app_config_dir_override(previous)


def _check(market: Path, strategy_cls=RuleRotationStrategy, **config) -> StrategyWindTunnelReport:
    return run_class_check(
        strategy_cls,
        strategy_id=engine_name(strategy_cls),
        preset_id=None,
        start=START,
        end=END,
        data_home=market,
    )


def engine_name(strategy_cls: type) -> str:
    return str(getattr(strategy_cls, "STRATEGY_ID", "") or strategy_cls.__name__)


def _verdict(market: Path, config: dict | None = None, **kwargs):
    return current_verdict(
        kwargs.pop("strategy_cls", RuleRotationStrategy),
        config=config,
        preset_id=None,
        start=kwargs.pop("start", START),
        end=kwargs.pop("end", END),
        data_home=market,
    )


def _edit_one_close(market: Path, asset: str, day: dt.date) -> None:
    """Change one bar on disk; the store path, size and shape stay the same."""
    partition = market / "data/bars/daily" / f"partition_key_year={day.year}" / (
        f"partition_key_month={day.month:02d}/part-0.parquet"
    )
    frame = pl.read_parquet(partition)
    edited = frame.with_columns(
        pl.when((pl.col("asset") == asset) & (pl.col("date") == day))
        .then(pl.col("close") + 0.01)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    assert edited["close"].sum() != frame["close"].sum()
    edited.write_parquet(partition)


def test_a_local_pass_admits_paper_and_binds_the_signed_market(market):
    report = _check(market)
    assert report.status is Status.PASS
    assert report.data_hash.startswith("local-daily:")
    verdict = _verdict(market)
    assert verdict.badge is Status.PASS, verdict.reason
    assert verdict.paper_eligible is True
    assert verdict.fingerprint == report.fingerprint


def test_editing_one_bar_turns_the_pass_stale(market):
    assert _check(market).status is Status.PASS
    _edit_one_close(market, "600519.SH", dt.date(2024, 7, 1))
    verdict = _verdict(market)
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False
    assert "行情内容已变化" in verdict.reason


def test_changing_a_strategy_parameter_turns_the_pass_stale(market):
    assert _check(market).status is Status.PASS
    verdict = _verdict(market, config={"top_k": 1})
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False


def test_a_different_range_has_no_verdict(market):
    assert _check(market).status is Status.PASS
    verdict = _verdict(market, start=dt.date(2024, 7, 1), end=dt.date(2024, 8, 30))
    assert verdict.badge is Status.UNVERIFIED
    assert verdict.paper_eligible is False


def test_sample_evidence_never_authorises_the_local_market(market):
    config = config_for_run(engine_name(RuleRotationStrategy), RuleRotationStrategy)
    report = evaluate_strategy(
        declaration=declaration_for_config(RuleRotationStrategy, config),
        inputs=TunnelInputs(),
        scope=TunnelScope(start=START, end=END, data_hash="sample:fixture"),
    )
    record_report(
        StrategyWindTunnelReport(
            run_id=report.run_id,
            strategy_id=report.strategy_id,
            preset_id=None,
            start=START.isoformat(),
            end=END.isoformat(),
            fingerprint=report.fingerprint,
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at=report.generated_at,
            data_hash="sample:fixture",
        )
    )
    verdict = _verdict(market)
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False
    assert "离线样本" in verdict.reason


def test_an_unwired_interval_is_inconclusive_but_the_backtest_still_runs(market):
    class UnwiredFiveMinuteStrategy(BaseStrategy):
        BAR_INTERVAL = "5m"
        STRATEGY_ID = "UnwiredFiveMinuteStrategy"
        VERSION = "1.0.0"
        DISPLAY_NAME = "unsupported five-minute test"

        @staticmethod
        def default_config():
            return {}

    verdict = _verdict(market, strategy_cls=UnwiredFiveMinuteStrategy)
    assert verdict.badge is Status.INCONCLUSIVE
    assert verdict.reason == LOCAL_REPLAY_GAP
    with pytest.raises(TunnelToolError) as exc:
        _check(market, strategy_cls=UnwiredFiveMinuteStrategy)
    assert exc.value.code == "local_replay_unavailable"


def test_an_incomplete_store_refuses_the_gate(market):
    from quantide.service.strategy_gate import config_for_run as _config

    pool = _config(engine_name(RuleRotationStrategy), RuleRotationStrategy)["pool"]
    missing = Path(market) / "data/bars/daily/partition_key_year=2024/partition_key_month=07/part-0.parquet"
    frame = pl.read_parquet(missing)
    frame = frame.filter(~((pl.col("asset") == pool[0]) & (pl.col("date") == dt.date(2024, 7, 1))))
    frame.write_parquet(missing)
    verdict = _verdict(market)
    assert verdict.badge is Status.INCONCLUSIVE
    assert "缺少 1 个交易日行情" in verdict.reason


def test_the_materialised_market_refuses_bytes_that_moved(market, tmp_path):
    frames = read_local_store_market(
        market,
        assets=["600519.SH", "000001.SZ", "600036.SH"],
        start=START,
        end=END,
        warmup_sessions=80,
    )
    directory = write_local_market(frames, tmp_path / "materialised")
    assert read_materialized_market(directory).snapshot.digest == frames.snapshot.digest
    daily = directory / "daily.parquet"
    frame = pl.read_parquet(daily)
    frame.with_columns((pl.col("close") + 1.0).alias("close")).write_parquet(daily)
    with pytest.raises(LocalMarketIncomplete, match="内容与签名不符"):
        read_materialized_market(directory)


def test_deploy_to_paper_is_blocked_without_a_current_pass(market):
    from quantide.service.runtime_models import BacktestRun

    # The deploy path also re-checks implementation qualification as its own
    # gate; this test isolates the run-identity verdict, so record the current
    # implementation qualification first.
    from quantide.service.strategy_qualification import qualification_for
    from quantide.service.strategy_runtime import strategy_runtime_manager

    qualification = qualification_for(
        RuleRotationStrategy, config=config_for_run(engine_name(RuleRotationStrategy), RuleRotationStrategy)
    )
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-qual-gate",
            strategy_id=engine_name(RuleRotationStrategy),
            preset_id=None,
            start=START.isoformat(),
            end=END.isoformat(),
            fingerprint="qualification-only",
            status=Status.PASS,
            checks=(StrategyCheck("S1.contract", True, Status.PASS),),
            first_difference=None,
            generated_at=dt.datetime(2026, 12, 9, tzinfo=dt.UTC).isoformat(),
            data_hash="local-daily:qualification",
            qualification_fingerprint=qualification.fingerprint,
        )
    )

    run = BacktestRun(
        runtime_id="backtest:bt-gate",
        portfolio_id="bt-gate",
        strategy_name=engine_name(RuleRotationStrategy),
        config=config_for_run(engine_name(RuleRotationStrategy), RuleRotationStrategy),
        interval="1d",
        start_date=START.isoformat(),
        end_date=END.isoformat(),
        initial_cash=1_000_000.0,
        status="finished",
    )
    with pytest.raises(SimulationGateError, match="PASS"):
        require_backtest_paper_gate(run, run.config)
    assert strategy_runtime_manager is not None
    assert _check(market).status is Status.PASS
    verdict = require_backtest_paper_gate(run, run.config)
    assert verdict.badge is Status.PASS
    # Changing initial capital/principal invalidates the PASS.
    with pytest.raises(SimulationGateError, match="PASS"):
        require_backtest_paper_gate(run, {**run.config, "initial_cash": 100_000.0})


def test_strategy_params_keeps_extra_decision_keys():
    from quantide.service.strategy_gate import strategy_params
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    params = strategy_params(
        LightGBM1DStrategy,
        {"features": ["ma20_slope"], "label_kind": "cs_rank", "horizon": 5, "invest": 50_000},
    )
    assert params["features"] == ["ma20_slope"]
    assert params["label_kind"] == "cs_rank"
    assert params["horizon"] == 5
    assert params["invest"] == 50_000


def test_strategy_params_signs_a_non_allowlisted_decision_key():
    """R-04: a key outside PARAMS and the old allow-list still changes the fingerprint."""
    from quantide.service.strategy_gate import strategy_params
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    base = strategy_params(LightGBM1DStrategy, {"top_k": 5})
    changed = strategy_params(LightGBM1DStrategy, {"top_k": 5, "max_universe_size": 100})
    assert "max_universe_size" not in base
    assert changed["max_universe_size"] == 100


def test_strategy_params_excludes_presentation_keys():
    """R-04: benchmark/logging never changes the strategy identity."""
    from quantide.service.strategy_gate import strategy_params
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    params = strategy_params(
        LightGBM1DStrategy, {"benchmark": "000300.SH", "save_logs": True, "top_k": 5}
    )
    assert "benchmark" not in params
    assert "save_logs" not in params


def test_stamp_tax_alias_is_folded_into_stamp_duty():
    """R-04: one canonical fee key is signed; the legacy alias is normalised."""
    from quantide.service.strategy_gate import canonical_config
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    merged = canonical_config(LightGBM1DStrategy, {"stamp_tax": 0.001})
    assert merged["stamp_duty"] == 0.001
    assert "stamp_tax" not in merged


def test_deploy_form_default_fees_do_not_change_the_strategy_fingerprint():
    """R-04: a deploy form that injects default fee keys is the same identity.

    The paper deploy form fills broker fee defaults into the config; those equal
    the execution contract's defaults, so they must not look like a strategy
    change.  A genuine fee change is still caught (next test).
    """
    from quantide.service.strategy_gate import declaration_for_config
    from quantide.strategies.example.dual_ma import DualMAStrategy

    backtest = {"invest": 100000, "fill_mode": "next_open"}
    deploy_form = {
        **backtest,
        "slippage": 0.001,
        "commission": 0.0001,
        "stamp_duty": 0.0005,
        "transfer_fee": 1e-05,
        "min_commission": 5.0,
    }
    assert declaration_for_config(DualMAStrategy, backtest).params == declaration_for_config(
        DualMAStrategy, deploy_form
    ).params


def test_execution_and_fee_changes_turn_a_local_pass_stale(market):
    from quantide.service.risk_programs import RISK_PROGRAMS_KEY

    assert _check(market).status is Status.PASS
    for mutation in (
        {"commission": 0.0005},
        {"stamp_duty": 0.001},
        {"transfer_fee": 0.00002},
        {"min_commission": 10.0},
        {"slippage": 0.003},
        {"initial_cash": 500_000.0},
        {"allow_same_bar_repurchase": False},
        {RISK_PROGRAMS_KEY: [{"id": "fixed_stop", "params": {"stop_loss": 0.05}, "priority": 0}]},
    ):
        verdict = _verdict(market, config=mutation)
        assert verdict.badge is Status.STALE, f"expected STALE for {mutation}"
        assert verdict.paper_eligible is False


def test_nfr6003_fill_identity_binds_mode_lead_and_cutoffs():
    """NFR-6003: the persisted PASS identity binds the real execution declaration.

    The signed scope carries ``execution_spec`` (``fill_mode``/``fill_variant``/
    ``decision_lead_minutes``/``decision_time``) plus the cutoff list, so a PASS
    recorded for one contract cannot be reused after the runtime switches to a
    different ``fill_mode``, changes the close lead (n=3 -> n=1), or reuses a
    multi-cutoff (n=3) verdict for a single-cutoff (n=1) check.  Same-semantic
    reruns must be stable.  Uses the built-in 30m class because it is the only
    one that can resolve a 30m ``cheat_on_close`` plan.
    """
    from types import SimpleNamespace

    from quantide.service.strategy_gate import (
        canonical_backtest_config,
        declaration_for_config,
        scope_for_local,
    )
    from quantide.service.strategy_wind_tunnel import scope_fingerprint
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    frames = SimpleNamespace(
        snapshot=SimpleNamespace(
            window_start=dt.date(2024, 1, 2),
            end=dt.date(2024, 1, 5),
            digest="local-30m:nfr6003",
        )
    )
    pool = ["000001.SZ", "600036.SH"]
    single = (dt.datetime(2024, 1, 3, 14, 0),)
    triple = (
        dt.datetime(2024, 1, 3, 11, 0),
        dt.datetime(2024, 1, 4, 11, 0),
        dt.datetime(2024, 1, 5, 11, 0),
    )
    base = {"pool": pool, "fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 3}

    def signed(config: dict, cutoffs=single) -> tuple[str, dict]:
        effective = canonical_backtest_config(LightGBM30mStrategy, config)
        scope = scope_for_local(
            LightGBM30mStrategy, effective, frames, preset_id=None, cutoffs=cutoffs
        )
        return (
            scope_fingerprint(declaration_for_config(LightGBM30mStrategy, effective), scope),
            scope.execution_spec,
        )

    fingerprint_n3, spec_n3 = signed(base)
    # The declared contract is what the fingerprint actually signs.
    assert spec_n3["fill_mode"] == "cheat_on_close"
    assert spec_n3["decision_lead_minutes"] == 3
    assert spec_n3["decision_time"] == "14:57"

    # Same semantics rerun to the same identity (stable).
    assert signed(base)[0] == fingerprint_n3

    # Switching the close lead (n=3 -> n=1) changes the identity and the instant.
    fingerprint_n1, spec_n1 = signed({**base, "cheat_on_close_lead_minutes": 1})
    assert spec_n1["decision_lead_minutes"] == 1
    assert spec_n1["decision_time"] == "14:59"
    assert fingerprint_n1 != fingerprint_n3

    # Switching next_open vs cheat_on_close changes the identity.
    fingerprint_open, spec_open = signed({"pool": pool, "fill_mode": "next_open"})
    assert spec_open["fill_mode"] == "next_open"
    assert spec_open["decision_time"] == "09:30"
    assert fingerprint_open != fingerprint_n3

    # A multi-cutoff (n=3) verdict cannot be reused for a single-cutoff (n=1)
    # identity even with identical execution semantics.
    assert signed(base, triple)[0] != fingerprint_n3


def test_unaligned_fill_modes_are_explicitly_rejected(market):
    from quantide.strategies.example.dual_ma import DualMAStrategy

    # 1d cheat_on_close / auction_close are not aligned in paper simulation.
    for cfg in (
        {"fill_mode": "cheat_on_close"},
        {"fill_timing": "auction_close"},
        {"cheat_on_close": True},
    ):
        verdict = _verdict(market, config=cfg)
        assert verdict.badge is Status.INCONCLUSIVE
        assert "next_open" in verdict.reason

    # Implicit DualMA (without fill_mode) runs immediate 9:30 in backtest vs queued in paper.
    implicit = _verdict(market, strategy_cls=DualMAStrategy, config={"invest": 100_000})
    assert implicit.badge is Status.INCONCLUSIVE
    assert "fill_mode=next_open" in implicit.reason

    with pytest.raises(TunnelToolError) as exc:
        _check(market, strategy_cls=DualMAStrategy)
    assert exc.value.code == "paper_execution_gap"


def test_run_backtest_check_uses_persisted_config_without_rereading_presets(market, monkeypatch):
    from quantide.service.factor_presets import resolve_preset_selection
    from quantide.service.runtime_models import BacktestRun
    from quantide.service.strategy_gate import run_backtest_check
    from quantide.service.strategy_runtime import strategy_runtime_manager
    from quantide.strategies.example.dual_ma import DualMAStrategy

    # Qualification is a separate gate that the deploy path also checks.  The
    # persisted run is DualMAStrategy, a shipped built-in with only built-in
    # factors, so it is release-qualified without a local run.

    custom_cfg = {
        "symbol": "600036.SH",
        "fast": 3,
        "slow": 10,
        "invest": 50_000,
        "fill_mode": "next_open",
        "slippage": 0.002,
        "commission": 0.0002,
        "stamp_duty": 0.0005,
        "transfer_fee": 1e-5,
        "min_commission": 5.0,
    }
    run = BacktestRun(
        runtime_id="backtest:bt-custom-1d",
        portfolio_id="bt-custom-1d",
        strategy_name="DualMAStrategy",
        config=custom_cfg,
        interval="1d",
        start_date=START.isoformat(),
        end_date=END.isoformat(),
        initial_cash=500_000.0,
        status="finished",
        preset_id="deleted-or-edited-preset",
    )
    monkeypatch.setattr(
        strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda pid: run if pid == "bt-custom-1d" else None,
    )
    # Deleting/breaking preset lookup on disk must not break or alter the persisted run check.
    def _broken_preset(_pid):
        raise AssertionError("run_backtest_check must not re-read presets from disk")

    monkeypatch.setattr("quantide.service.strategy_gate.resolve_preset_selection", _broken_preset)
    assert resolve_preset_selection is not None

    with pytest.raises(SimulationGateError):
        require_backtest_paper_gate(run, run.config)

    report = run_backtest_check("bt-custom-1d", data_home=market)
    assert report.status is Status.PASS
    assert report.preset_id == "deleted-or-edited-preset"
    assert report.data_hash.startswith("local-daily:")

    # Exact persisted identity passes deploy gate, while tampering fee/slippage/cash fails.
    assert require_backtest_paper_gate(run, run.config).badge is Status.PASS
    with pytest.raises(SimulationGateError):
        require_backtest_paper_gate(run, {**run.config, "commission": 0.0005})
    with pytest.raises(SimulationGateError):
        require_backtest_paper_gate(run, {**run.config, "slippage": 0.005})
    with pytest.raises(SimulationGateError):
        require_backtest_paper_gate(run, {**run.config, "initial_cash": 250_000.0})

    # Verify DualMAStrategy check never ran with default 000001.SZ.
    verdict_default = _verdict(
        market,
        strategy_cls=DualMAStrategy,
        config={"symbol": "000001.SZ", "fast": 5, "slow": 20, "fill_mode": "next_open"},
    )
    assert verdict_default.badge is not Status.PASS


def test_gate_jobs_are_single_flight_per_scope(market, monkeypatch):
    import threading
    import time

    from quantide.service.runtime_models import BacktestRun
    from quantide.service.strategy_gate_jobs import (
        get_backtest_gate_job,
        reset_gate_jobs,
        start_backtest_gate_check,
    )
    from quantide.service.strategy_runtime import strategy_runtime_manager

    reset_gate_jobs()
    run = BacktestRun(
        runtime_id="backtest:bt-job",
        portfolio_id="bt-job",
        strategy_name=engine_name(RuleRotationStrategy),
        config=config_for_run(engine_name(RuleRotationStrategy), RuleRotationStrategy),
        interval="1d",
        start_date=START.isoformat(),
        end_date=END.isoformat(),
        initial_cash=1_000_000.0,
        status="finished",
    )
    monkeypatch.setattr(
        strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda pid: run if pid == "bt-job" else None,
    )
    started_gate = threading.Event()
    release_gate = threading.Event()
    calls = 0

    def _slow_check(pid: str):
        nonlocal calls
        calls += 1
        started_gate.set()
        release_gate.wait(timeout=5)
        return StrategyWindTunnelReport(
            run_id="strategy-slow",
            strategy_id=engine_name(RuleRotationStrategy),
            preset_id=None,
            start=START.isoformat(),
            end=END.isoformat(),
            fingerprint="fp",
            status=Status.PASS,
            checks=(),
            first_difference=None,
            generated_at="2026-11-25T00:00:00+00:00",
            data_hash="local-daily:abc",
        )

    monkeypatch.setattr("quantide.service.strategy_gate_jobs.run_backtest_check", _slow_check)
    job1, created1 = start_backtest_gate_check("bt-job")
    assert created1 is True
    assert started_gate.wait(timeout=2)
    job2, created2 = start_backtest_gate_check("bt-job")
    assert created2 is False
    assert job2.job_id == job1.job_id
    release_gate.set()

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        latest = get_backtest_gate_job("bt-job")
        if latest is not None and latest.status == "completed":
            break
        time.sleep(0.02)
    latest = get_backtest_gate_job("bt-job")
    assert latest is not None and latest.status == "completed"
    assert calls == 1
    reset_gate_jobs()


def test_old_checker_version_report_is_stale_under_new_contract(market):
    import quantide.service.strategy_wind_tunnel as wt
    from quantide.service.strategy_gate import scope_for_local

    frames = read_local_store_market(
        market,
        assets=["600519.SH", "000001.SZ", "600036.SH"],
        start=START,
        end=END,
        warmup_sessions=80,
    )
    cfg = config_for_run(engine_name(RuleRotationStrategy), RuleRotationStrategy)
    scope = scope_for_local(RuleRotationStrategy, cfg, frames, preset_id=None)
    old_report = StrategyWindTunnelReport(
        run_id="strategy-old-v1",
        strategy_id=engine_name(RuleRotationStrategy),
        preset_id=None,
        start=START.isoformat(),
        end=END.isoformat(),
        fingerprint="legacy-v1-fingerprint",
        status=Status.PASS,
        checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
        first_difference=None,
        generated_at="2026-11-24T00:00:00+00:00",
        data_hash=frames.snapshot.digest,
    )
    record_report(old_report)
    assert wt.CHECKER_VERSION != "1.0.0"
    assert scope.execution_spec["fill_mode"] == "next_open"
    verdict = _verdict(market)
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False




# ------------------------------------------------------------- 30m local gate


def _seed_30m(market: Path) -> None:
    """Add deterministic closed 30m bars for the rule template's own universe."""
    from tests.e2e.support.market_seed import ASSETS_ROOT
    from tests.e2e.support.minute_seed import minute_bars_from_daily, seed_minute30

    daily = pl.read_parquet(ASSETS_ROOT / "2024_bars.parquet")
    seed_minute30(
        market,
        minute_bars_from_daily(daily, assets=["000001.SZ"], sessions=THIRTY_SESSIONS),
    )


@pytest.fixture(scope="module")
def seeded_minute_market(tmp_path_factory, seeded_market) -> Path:
    """Copy the seeded store so 30m bars never leak into 1d tests."""
    home = tmp_path_factory.mktemp("local-minute-market") / "market"
    shutil.copytree(seeded_market, home)
    _seed_30m(home)
    return home


@pytest.fixture
def minute_market(tmp_path, seeded_minute_market) -> Path:
    home = tmp_path / "minute-market"
    shutil.copytree(seeded_minute_market, home)
    return home


def _check_30m(market: Path) -> StrategyWindTunnelReport:
    return run_class_check(
        Rule30mStrategy,
        strategy_id="Rule30mStrategy",
        preset_id=None,
        start=THIRTY_START,
        end=THIRTY_END,
        data_home=market,
    )


def _verdict_30m(market: Path, config: dict | None = None):
    return current_verdict(
        Rule30mStrategy,
        config=config,
        preset_id=None,
        start=THIRTY_START,
        end=THIRTY_END,
        data_home=market,
    )


def _edit_one_minute_close(market: Path, moment: dt.datetime, delta: float = 0.05) -> None:
    partition = market / MINUTE_PART
    frame = pl.read_parquet(partition)
    edited = frame.with_columns(
        pl.when((pl.col("asset") == "000001.SZ") & (pl.col("date") == moment))
        .then(pl.col("close") + delta)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    assert edited["close"].sum() != frame["close"].sum()
    edited.write_parquet(partition)


def test_a_local_30m_pass_admits_paper_and_binds_the_closed_minute_market(
    minute_market, monkeypatch, capsys
):
    report = _check_30m(minute_market)

    assert report.status is Status.PASS
    assert report.data_hash.startswith("local-30m:")
    checks = {check.check_id: check for check in report.checks}
    assert checks["S2.smoke"].details["trades"] > 0
    assert checks["S3.future"].details["cutoffs"] == 1
    assert checks["S4.account"].status is Status.PASS

    verdict = _verdict_30m(minute_market)
    assert verdict.badge is Status.PASS, verdict.reason
    assert verdict.paper_eligible is True
    assert verdict.data_hash == report.data_hash

    from quantide.service.runtime_models import BacktestRun
    from quantide.service.strategy_runtime import strategy_runtime_manager

    monkeypatch.setattr(
        "quantide.config.settings.get_data_home", lambda: str(minute_market)
    )
    run = BacktestRun(
        runtime_id="backtest:bt-30m-gate",
        portfolio_id="bt-30m-gate",
        strategy_name="Rule30mStrategy",
        config=config_for_run("Rule30mStrategy", Rule30mStrategy),
        interval="30m",
        start_date=THIRTY_START.isoformat(),
        end_date=THIRTY_END.isoformat(),
        initial_cash=1_000_000.0,
        status="finished",
    )
    monkeypatch.setattr(
        strategy_runtime_manager,
        "get_backtest_run_or_resolve",
        lambda portfolio_id: run if portfolio_id == run.portfolio_id else None,
    )
    from quantide.cli import main as cli_main

    exit_code = cli_main(
        ["strategy", "check", "--backtest", run.portfolio_id, "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["status"] == "PASS"
    assert payload["data"]["data_hash"].startswith("local-30m:")
    assert payload["data"]["paper_eligible"] is True
    assert payload["data"]["backtest_id"] == run.portfolio_id
    assert require_backtest_paper_gate(run, run.config).badge is Status.PASS


def test_editing_one_closed_minute_bar_turns_the_30m_pass_stale(minute_market):
    assert _check_30m(minute_market).status is Status.PASS

    _edit_one_minute_close(minute_market, dt.datetime(2024, 1, 5, 14, 0))

    verdict = _verdict_30m(minute_market)
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False
    assert "行情内容已变化" in verdict.reason


def test_changing_a_30m_strategy_parameter_turns_the_pass_stale(minute_market):
    assert _check_30m(minute_market).status is Status.PASS

    changed = {**config_for_run("Rule30mStrategy", Rule30mStrategy), "slow": 13}
    verdict = _verdict_30m(minute_market, config=changed)
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False


def test_sample_pass_never_authorises_the_30m_market(minute_market):
    config = config_for_run("Rule30mStrategy", Rule30mStrategy)
    sample = evaluate_strategy(
        declaration=declaration_for_config(Rule30mStrategy, config),
        inputs=TunnelInputs(),
        scope=TunnelScope(start=THIRTY_START, end=THIRTY_END, data_hash="sample:fixture"),
    )
    record_report(
        StrategyWindTunnelReport(
            run_id=sample.run_id,
            strategy_id=sample.strategy_id,
            preset_id=None,
            start=THIRTY_START.isoformat(),
            end=THIRTY_END.isoformat(),
            fingerprint=sample.fingerprint,
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at=sample.generated_at,
            data_hash="sample:fixture",
        )
    )

    verdict = _verdict_30m(minute_market)
    assert verdict.badge is Status.STALE
    assert verdict.paper_eligible is False
    assert "离线样本" in verdict.reason


def test_a_missing_30m_slot_is_inconclusive_not_filled(minute_market):
    partition = minute_market / MINUTE_PART
    frame = pl.read_parquet(partition).filter(
        ~(
            (pl.col("asset") == "000001.SZ")
            & (pl.col("date") == dt.datetime(2024, 1, 4, 11, 0))
        )
    )
    frame.write_parquet(partition)

    verdict = _verdict_30m(minute_market)
    assert verdict.badge is Status.INCONCLUSIVE
    assert "缺少 30 分钟已收盘 bar" in verdict.reason


def test_a_forming_30m_bar_is_inconclusive_not_used(minute_market):
    partition = minute_market / MINUTE_PART
    frame = pl.read_parquet(partition).with_columns(
        pl.when(
            (pl.col("asset") == "000001.SZ")
            & (pl.col("date") == dt.datetime(2024, 1, 4, 10, 30))
        )
        .then(pl.lit(dt.datetime(2024, 1, 4, 10, 15)))
        .otherwise(pl.col("date"))
        .alias("date")
    )
    frame.write_parquet(partition)

    verdict = _verdict_30m(minute_market)
    assert verdict.badge is Status.INCONCLUSIVE
    assert "未闭合或非标准槽位" in verdict.reason


@pytest.mark.parametrize(
    ("table", "column", "value"),
    (
        ("minute", "close", float("inf")),
        ("minute", "open", float("inf")),
        ("minute", "volume", float("nan")),
        ("minute", "amount", float("inf")),
        ("daily", "adjust", float("inf")),
        ("daily", "up_limit", float("nan")),
    ),
)
def test_non_finite_30m_inputs_are_inconclusive_not_a_gate_pass(
    minute_market, table: str, column: str, value: float
):
    path = (
        minute_market / MINUTE_PART
        if table == "minute"
        else minute_market
        / "data/bars/daily/partition_key_year=2024/partition_key_month=01/part-0.parquet"
    )
    frame = pl.read_parquet(path).with_columns(
        pl.when(
            (pl.col("asset") == "000001.SZ")
            & (
                pl.col("date")
                == (
                    dt.datetime(2024, 1, 2, 10, 0)
                    if table == "minute"
                    else THIRTY_SESSIONS[0]
                )
            )
        )
        .then(pl.lit(value))
        .otherwise(pl.col(column))
        .alias(column)
    )
    frame.write_parquet(path)

    verdict = _verdict_30m(minute_market)

    assert verdict.badge is Status.INCONCLUSIVE
    assert verdict.paper_eligible is False
    assert "非有限" in verdict.reason
    assert column in verdict.reason


def test_an_empty_30m_store_never_falls_back_to_daily_or_sample(market):
    verdict = _verdict_30m(market)
    assert verdict.badge is Status.INCONCLUSIVE
    assert "30 分钟" in verdict.reason
    assert verdict.paper_eligible is False


def test_lightgbm_30m_default_pool_is_not_shrunk_to_the_rule_fixture(minute_market):
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    config = config_for_run("LightGBM30mStrategy", LightGBM30mStrategy)
    assert len(config["pool"]) == 30

    verdict = current_verdict(
        LightGBM30mStrategy,
        config={**config, "warmup_sessions": 0, "train_window_bars": 0},
        preset_id=None,
        start=THIRTY_START,
        end=THIRTY_END,
        data_home=minute_market,
    )

    assert verdict.badge is Status.INCONCLUSIVE
    assert verdict.paper_eligible is False
    assert "缺少" in verdict.reason
    assert "30m" in verdict.reason or "30 分钟" in verdict.reason


def test_a_30m_non_next_open_fill_mode_is_rejected(minute_market):
    config = {**config_for_run("Rule30mStrategy", Rule30mStrategy), "fill_mode": "cheat_on_close"}
    verdict = _verdict_30m(minute_market, config=config)
    assert verdict.badge is Status.INCONCLUSIVE
    assert "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6" in verdict.reason


# -------------------------------------------------------------- monthly gate


@pytest.fixture
def monthly_market(tmp_path) -> Path:
    from tests.e2e.support.monthly_seed import seed_monthly_market

    return seed_monthly_market(tmp_path / "monthly-market")


def _monthly_verdict(market: Path, strategy_cls, config: dict | None = None):
    return current_verdict(
        strategy_cls,
        config=config,
        preset_id=None,
        start=dt.date(2024, 5, 1),
        end=dt.date(2024, 9, 27),
        data_home=market,
    )


def test_monthly_local_market_is_signed_separately_and_starts_unverified(monthly_market):
    from quantide.strategies.example.monthly_ma import MonthlyMAStrategy

    verdict = _monthly_verdict(monthly_market, MonthlyMAStrategy)

    assert verdict.badge is Status.UNVERIFIED
    assert verdict.data_hash.startswith("local-monthly:")
    assert verdict.paper_eligible is False


def test_monthly_missing_warmup_bar_is_inconclusive_not_shortened(monthly_market):
    from quantide.strategies.example.monthly_ma import MonthlyMAStrategy

    partition = (
        monthly_market
        / "data/bars/daily/partition_key_year=2023/partition_key_month=12/part-0.parquet"
    )
    frame = pl.read_parquet(partition).filter(
        ~(
            (pl.col("asset") == "000001.SZ")
            & (pl.col("date") == dt.date(2023, 12, 29))
        )
    )
    frame.write_parquet(partition)

    verdict = _monthly_verdict(monthly_market, MonthlyMAStrategy)

    assert verdict.badge is Status.INCONCLUSIVE
    assert "缺少 1 个交易日行情" in verdict.reason
    assert verdict.paper_eligible is False


def test_monthly_lightgbm_default_pool_is_not_shrunk(monthly_market):
    from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy

    config = config_for_run("LightGBM1MStrategy", LightGBM1MStrategy)
    assert len(config["pool"]) == 30

    verdict = _monthly_verdict(monthly_market, LightGBM1MStrategy, config)

    assert verdict.badge is Status.INCONCLUSIVE
    assert verdict.paper_eligible is False
    assert "证券池缺少行情" in verdict.reason


def test_monthly_gate_is_inconclusive_when_a_next_open_intent_cannot_fill(monthly_market):
    from quantide.strategies.example.monthly_ma import MonthlyMAStrategy

    report = run_class_check(
        MonthlyMAStrategy,
        strategy_id="MonthlyMAStrategy",
        preset_id=None,
        start=dt.date(2024, 5, 1),
        end=dt.date(2024, 10, 31),
        data_home=monthly_market,
    )
    smoke = next(check for check in report.checks if check.check_id == "S2.smoke")
    future = next(check for check in report.checks if check.check_id == "S3.future")

    assert smoke.status is Status.INCONCLUSIVE
    assert "月线 next_open 意图未执行" in smoke.message
    assert future.status is Status.PASS, repr(future.first_difference)
    unresolved = [
        check.as_dict()
        for check in report.checks
        if check.status in {Status.FAIL, Status.INCONCLUSIVE}
    ]
    assert report.status is Status.INCONCLUSIVE, unresolved


def test_a_30m_daily_close_peek_is_caught_by_bar_level_s3(minute_market):
    report = run_class_check(
        _DailyPeek30mStrategy,
        strategy_id="DailyPeek30mStrategy",
        preset_id=None,
        start=THIRTY_START,
        end=THIRTY_END,
        data_home=minute_market,
    )
    checks = {check.check_id: check for check in report.checks}

    assert checks["S2.smoke"].status is Status.PASS
    assert checks["S2.smoke"].details["trades"] > 0
    assert checks["S3.future"].status is Status.FAIL
    assert checks["S3.future"].first_difference["cutoff"] == "2024-01-05T13:30:00"
    assert checks["S4.account"].status is Status.PASS
    assert checks["S5.determinism"].status is Status.PASS
    assert report.status is Status.FAIL


def test_feature_intervals_records_each_factors_source_interval(tmp_path, monkeypatch):
    """AC-5315: the fingerprint input names where every factor comes from.

    Built-in daily factors report ``1d``; an external ``30m`` plugin reports
    ``30m``.  The mapping is what a preset/fingerprint needs to stay auditable,
    so it must be derived from the live plugin, not guessed from the strategy.
    """
    from quantide.factors.plugins import clear_plugin_cache
    from quantide.service.strategy_gate import feature_intervals

    plugin_dir = tmp_path / "factors"
    plugin_dir.mkdir()
    (plugin_dir / "ai_intraday.py").write_text(
        "from quantide.factors.plugins import FactorPlugin\n"
        "FACTOR_PLUGIN = FactorPlugin(\n"
        '    factor_id="ai_intraday",\n'
        '    display_name="intraday",\n'
        "    compute=lambda panel: panel[\"close\"],\n"
        '    required_columns=("close",),\n'
        '    bar_interval="30m",\n'
        ")\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(plugin_dir))
    clear_plugin_cache()
    try:
        mapping = feature_intervals(("ma20_slope", "ai_intraday"))
    finally:
        clear_plugin_cache()
    assert mapping == {"ma20_slope": "1d", "ai_intraday": "30m"}


def test_feature_intervals_is_empty_for_no_factors():
    from quantide.service.strategy_gate import feature_intervals

    assert feature_intervals(()) == {}


def test_rule_strategy_is_not_capped_by_hardcoded_80_day_warmup(market):
    """N-11: rule strategies with zero declared warmup pass without 80 pre-window days."""
    from quantide.service.strategy_gate import declared_warmup_sessions, read_market_for

    class _ZeroWarmupRule(RuleRotationStrategy):
        STRATEGY_ID = "ZeroWarmupRule"
        WARMUP_SESSIONS = 0
        PARAMS = {"symbols": ["000001.SZ"], "invest": 100_000}

    assert declared_warmup_sessions(_ZeroWarmupRule, "1d") == 0
    # Market fixture starts at 2024-01-02; choosing 2024-02-01 gives ~22 pre-window days (< 80).
    frames = read_market_for(
        _ZeroWarmupRule,
        start=dt.date(2024, 2, 1),
        end=dt.date(2024, 3, 29),
        data_home=market,
        config=_ZeroWarmupRule.PARAMS,
    )
    assert frames.snapshot.warmup_sessions == 0


def test_config_train_window_override_enforces_matching_warmup(market):
    """N-11: enlarging config['train_window'] beyond PARAMS demands matching pre-window bars."""
    from quantide.service.strategy_gate import declared_warmup_sessions, read_market_for

    class _ParamML(RuleRotationStrategy):
        STRATEGY_ID = "ParamML"
        WARMUP_SESSIONS = 0
        PARAMS = {"symbols": ["000001.SZ"], "train_window": 10}

    assert declared_warmup_sessions(_ParamML, "1d", config={"train_window": 200}) >= 200
    with pytest.raises(LocalMarketIncomplete, match="预热历史不足"):
        read_market_for(
            _ParamML,
            start=dt.date(2024, 2, 1),
            end=dt.date(2024, 3, 29),
            data_home=market,
            config={"symbols": ["000001.SZ"], "train_window": 200},
        )


def test_index_pit_gate_requires_index_weight_and_stales_on_edit(market):
    """R-11: missing/broken index_weight makes index_pit gate INCONCLUSIVE; edits stale PASS."""
    from quantide.data.models.calendar import Calendar
    from quantide.data.stores.index_weight import IndexWeightStore
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    cfg = {
        "universe_mode": "index_pit",
        "index_pool_codes": ["000300.SH"],
        "train_window": 10,
        "retrain_days": 5,
        "future_return_horizon": 2,
        "min_listing_days": 0,
        "top_k": 2,
        "invest_amount": 300_000,
        "features": ["ma20_slope"],
        "fill_mode": "next_open",
    }
    # 1. Empty index_weight store -> INCONCLUSIVE & run_class_check rejects with market_incomplete.
    missing_verdict = _verdict(market, config=cfg, strategy_cls=LightGBM1DStrategy)
    assert missing_verdict.badge is Status.INCONCLUSIVE
    with pytest.raises(TunnelToolError) as exc_info:
        from quantide.service.strategy_gate import _run_local_check_for

        _run_local_check_for(
            LightGBM1DStrategy,
            config=canonical_backtest_config(LightGBM1DStrategy, cfg),
            preset_id=None,
            start=START,
            end=END,
            data_home=market,
        )
    assert exc_info.value.code == "market_incomplete"

    # 2. Corrupt parquet in index_weight -> INCONCLUSIVE (never swallow read error).
    bad_part = (
        market / "data/index_weight/partition_key_year=2024/partition_key_month=06/part-0.parquet"
    )
    bad_part.parent.mkdir(parents=True, exist_ok=True)
    bad_part.write_bytes(b"not-a-parquet-file")
    corrupt_verdict = _verdict(market, config=cfg, strategy_cls=LightGBM1DStrategy)
    assert corrupt_verdict.badge is Status.INCONCLUSIVE
    bad_part.unlink()

    # 3. Valid index_weight snapshots covering pre-window PIT & window -> passes and stales on edit.
    cal = Calendar()
    cal.load(market / "data/calendar.parquet", fetch_missing=False)
    iw_store = IndexWeightStore(market / "data/index_weight", cal)
    snapshot_days = [dt.date(2024, 3, 29), dt.date(2024, 5, 31), dt.date(2024, 6, 28)]
    constituents = ["600519.SH", "000001.SZ", "600036.SH", "600000.SH", "000002.SZ"]
    rows = [
        {"date": d, "index_code": "000300.SH", "con_code": asset, "weight": 20.0}
        for d in snapshot_days
        for asset in constituents
    ]
    iw_store.append_data(pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date)))

    unverified = _verdict(market, config=cfg, strategy_cls=LightGBM1DStrategy)
    assert unverified.badge is Status.UNVERIFIED
    report = _run_local_check_for(
        LightGBM1DStrategy,
        config=canonical_backtest_config(LightGBM1DStrategy, cfg),
        preset_id=None,
        start=START,
        end=END,
        data_home=market,
    )
    assert report.status is Status.PASS, [c.as_dict() for c in report.checks]
    passed = _verdict(market, config=cfg, strategy_cls=LightGBM1DStrategy)
    assert passed.badge is Status.PASS

    # Edit weight inside window -> PASS turns STALE.
    iw_store.append_data(
        pl.DataFrame(
            {
                "date": [dt.date(2024, 6, 28)],
                "index_code": ["000300.SH"],
                "con_code": ["600000.SH"],
                "weight": [25.5],
            }
        ).with_columns(pl.col("date").cast(pl.Date))
    )
    stale = _verdict(market, config=cfg, strategy_cls=LightGBM1DStrategy)
    assert stale.badge is Status.STALE


def test_gate_allows_explicit_pool_with_suspension_and_names_real_gap(market):
    """R-08: explicit pool with suspended day passes gate check; true non-suspended gap names asset/date."""
    from quantide.service.strategy_gate import config_for_run as _config

    pool = _config(engine_name(RuleRotationStrategy), RuleRotationStrategy)["pool"]
    part = Path(market) / "data/bars/daily/partition_key_year=2024/partition_key_month=07/part-0.parquet"
    frame = pl.read_parquet(part).with_columns(
        pl.when((pl.col("asset") == pool[1]) & (pl.col("date") == dt.date(2024, 7, 1)))
        .then(None)
        .otherwise(pl.col("close"))
        .alias("close"),
        pl.when((pl.col("asset") == pool[1]) & (pl.col("date") == dt.date(2024, 7, 1)))
        .then(None)
        .otherwise(pl.col("open"))
        .alias("open"),
        pl.when((pl.col("asset") == pool[1]) & (pl.col("date") == dt.date(2024, 7, 1)))
        .then(None)
        .otherwise(pl.col("high"))
        .alias("high"),
        pl.when((pl.col("asset") == pool[1]) & (pl.col("date") == dt.date(2024, 7, 1)))
        .then(None)
        .otherwise(pl.col("low"))
        .alias("low"),
        pl.when((pl.col("asset") == pool[1]) & (pl.col("date") == dt.date(2024, 7, 1)))
        .then(0.0)
        .otherwise(pl.col("volume"))
        .alias("volume"),
        pl.when((pl.col("asset") == pool[1]) & (pl.col("date") == dt.date(2024, 7, 1)))
        .then(0.0)
        .otherwise(pl.col("amount"))
        .alias("amount"),
    )
    frame.write_parquet(part)

    ok_verdict = _verdict(market)
    assert ok_verdict.badge is Status.UNVERIFIED

    # Now delete a non-suspended bar row -> must refuse as INCONCLUSIVE naming asset and date.
    broken = frame.filter(~((pl.col("asset") == pool[0]) & (pl.col("date") == dt.date(2024, 7, 2))))
    broken.write_parquet(part)
    gap_verdict = _verdict(market)
    assert gap_verdict.badge is Status.INCONCLUSIVE
    assert pool[0] in gap_verdict.reason
    assert "2024-07-02" in gap_verdict.reason


def test_d40_gate_scope_matches_lightgbm_30m_features_and_plugin_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """D-40: gate feature_ids/intervals/hashes/alignment match LightGBM30mStrategy exactly."""
    from quantide.factors import plugins
    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
    from quantide.service.strategy_gate import (
        alignment_rules_for,
        canonical_backtest_config,
        feature_intervals,
        feature_source_hashes,
        selected_features,
    )
    from quantide.service.strategy_wind_tunnel import (
        TunnelScope,
        declaration_from_class,
        scope_fingerprint,
    )
    from quantide.strategies.example._ml_intraday import DEFAULT_DAILY_FEATURES
    from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

    plugin_dir = tmp_path / "factors"
    plugin_dir.mkdir()
    daily_plugin = plugin_dir / "ai_daily_sig.py"
    minute_plugin = plugin_dir / "ai_m30_sig.py"
    daily_plugin.write_text(
        "from quantide.factors.plugins import FactorPlugin\n"
        "# v1\n"
        "FACTOR_PLUGIN = FactorPlugin(\n"
        '    factor_id="ai_daily_sig",\n'
        '    display_name="daily sig",\n'
        '    compute=lambda panel: panel["close"],\n'
        '    required_columns=("close",),\n'
        '    bar_interval="1d",\n'
        ")\n",
        encoding="utf-8",
    )
    minute_plugin.write_text(
        "from quantide.factors.plugins import FactorPlugin\n"
        "# v1\n"
        "FACTOR_PLUGIN = FactorPlugin(\n"
        '    factor_id="ai_m30_sig",\n'
        '    display_name="m30 sig",\n'
        '    compute=lambda panel: panel["close"],\n'
        '    required_columns=("close",),\n'
        '    bar_interval="30m",\n'
        ")\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(plugin_dir))
    plugins.clear_plugin_cache()
    try:
        # 1. Default (no preset): exact 5 30m + 5 default 1d, ignoring unused plugins.
        default_eff = canonical_backtest_config(LightGBM30mStrategy, {})
        default_feats = selected_features(LightGBM30mStrategy, default_eff)
        expected_default = (*MINUTE_FACTOR_IDS, *DEFAULT_DAILY_FEATURES)
        assert set(default_feats) == set(expected_default)
        assert len(default_feats) == len(expected_default)
        assert feature_source_hashes(default_feats) == {}
        default_intervals = feature_intervals(default_feats)
        assert default_intervals == {
            **{name: "30m" for name in MINUTE_FACTOR_IDS},
            **{name: "1d" for name in DEFAULT_DAILY_FEATURES},
        }
        assert alignment_rules_for(LightGBM30mStrategy, (), default_intervals)["alignment_rule"] == "d-1_calendar"

        # 2. Preset with extra 1d builtin + 1d plugin: matches strategy and tracks plugin source.
        cfg_1d = canonical_backtest_config(
            LightGBM30mStrategy, {"features": ["m30_open_return", "bias_5", "ai_daily_sig"]}
        )
        feats_1d = selected_features(LightGBM30mStrategy, cfg_1d)
        assert {f.removesuffix("_d1") for f in LightGBM30mStrategy._resolve_feature_ids(cfg_1d)} == set(feats_1d)
        assert feature_intervals(feats_1d) == {
            "m30_open_return": "30m",
            "bias_5": "1d",
            "ai_daily_sig": "1d",
        }
        hashes_1d = feature_source_hashes(feats_1d)
        assert list(hashes_1d) == ["ai_daily_sig"]

        def _fp(feats):
            f_int = feature_intervals(feats)
            return scope_fingerprint(
                declaration_from_class(LightGBM30mStrategy),
                TunnelScope(
                    start=THIRTY_START,
                    end=THIRTY_END,
                    data_hash="local-30m:test",
                    feature_ids=feats,
                    feature_intervals=f_int,
                    feature_source_hashes=feature_source_hashes(feats),
                    alignment_rules=alignment_rules_for(LightGBM30mStrategy, (), f_int),
                ),
            )

        fp_1d_before = _fp(feats_1d)
        daily_plugin.write_text(
            daily_plugin.read_text(encoding="utf-8").replace("# v1", "# v2"), encoding="utf-8"
        )
        plugins.clear_plugin_cache()
        assert _fp(feats_1d) != fp_1d_before

        # 3. Preset with 30m plugin + 1d factor: tracks 30m plugin source hash and interval.
        cfg_m30 = canonical_backtest_config(
            LightGBM30mStrategy, {"features": ["ai_m30_sig", "ma20_slope"]}
        )
        feats_m30 = selected_features(LightGBM30mStrategy, cfg_m30)
        assert {f.removesuffix("_d1") for f in LightGBM30mStrategy._resolve_feature_ids(cfg_m30)} == set(feats_m30)
        assert feature_intervals(feats_m30) == {"ai_m30_sig": "30m", "ma20_slope": "1d"}
        fp_m30_before = _fp(feats_m30)
        minute_plugin.write_text(
            minute_plugin.read_text(encoding="utf-8").replace("# v1", "# v2"), encoding="utf-8"
        )
        plugins.clear_plugin_cache()
        assert _fp(feats_m30) != fp_m30_before

        # 4. Minute-only preset: alignment rule is same_interval, no daily factors included.
        cfg_only30 = canonical_backtest_config(
            LightGBM30mStrategy, {"features": ["m30_open_return"]}
        )
        feats_only30 = selected_features(LightGBM30mStrategy, cfg_only30)
        assert feats_only30 == ("m30_open_return",)
        intervals_only30 = feature_intervals(feats_only30)
        assert intervals_only30 == {"m30_open_return": "30m"}
        assert alignment_rules_for(LightGBM30mStrategy, (), intervals_only30)["alignment_rule"] == "same_interval"
    finally:
        plugins.clear_plugin_cache()
