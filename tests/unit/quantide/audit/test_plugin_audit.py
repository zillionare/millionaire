"""Wind-tunnel audit for external factor plugins."""

from __future__ import annotations

import datetime as dt
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.audit.models import AuditStatus
from quantide.audit.plugin_factor import audit_factor_plugin
from quantide.factors import plugins


@pytest.fixture(autouse=True)
def _clear_plugin_cache():
    plugins.clear_plugin_cache()
    yield
    plugins.clear_plugin_cache()


@pytest.fixture(autouse=True)
def _payload_dir(tmp_path: Path, monkeypatch) -> Path:
    """Keep streamed warm payloads inside pytest's tmp_path."""
    from quantide.factors import plugin_worker

    directory = tmp_path / "plugin-payloads"
    directory.mkdir()
    monkeypatch.setattr(plugin_worker, "payload_directory", lambda: directory)
    return directory


def _write_plugin(directory: Path, compute: str, factor_id: str = "ai_plugin") -> None:
    (directory / f"{factor_id}.py").write_text(
        textwrap.dedent(
            f"""
            import polars as pl
            from quantide.factors.plugins import FactorPlugin

            FACTOR_PLUGIN = FactorPlugin(
                factor_id="{factor_id}",
                display_name="AI plugin",
                compute={compute},
                required_columns=("close",),
                warmup_bars=1,
                formula="test",
                principle="test",
            )
            """
        ),
        encoding="utf-8",
    )


def _frame(days: int = 40, assets: int = 5) -> pl.DataFrame:
    rows = []
    start = dt.date(2025, 1, 2)
    for index in range(days):
        for asset in range(assets):
            close = 10.0 + asset + index * 0.1
            rows.append(
                {
                    "date": start + dt.timedelta(days=index),
                    "asset": f"{asset:06d}.SZ",
                    "open": close - 0.05,
                    "high": close + 0.2,
                    "low": close - 0.2,
                    "close": close,
                    "volume": 1000.0 + index,
                    "amount": 10_000.0 + index,
                    "adjust": 1.0,
                }
            )
    return pl.DataFrame(rows).sort(["asset", "date"])


def _cutoffs(frame: pl.DataFrame) -> tuple[dt.date, ...]:
    dates = sorted(frame["date"].unique().to_list())
    return (dates[10], dates[20], dates[30])


def _plugin(tmp_path: Path, compute: str):
    _write_plugin(tmp_path, compute)
    return plugins.discover_factor_plugins(tmp_path).external_plugins[0]


def test_good_plugin_passes_wind_tunnel(tmp_path: Path) -> None:
    plugin = _plugin(
        tmp_path, 'lambda panel: panel.select(pl.col("close").shift(1).over("asset")).to_series()'
    )
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.PASS
    assert all(
        check.status in {AuditStatus.PASS, AuditStatus.NOT_APPLICABLE} for check in report.checks
    )


def test_missing_over_asset_fails_cross_section_isolation(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, 'lambda panel: panel.select(pl.col("close").shift(1)).to_series()')
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.FAIL
    failed = next(
        check
        for check in report.checks
        if check.status is AuditStatus.FAIL and check.check_id == "plugin.cross_section_isolation"
    )
    assert failed.first_difference is not None


def test_future_shift_fails_future_invariance(tmp_path: Path) -> None:
    plugin = _plugin(
        tmp_path, 'lambda panel: panel.select(pl.col("close").shift(-1).over("asset")).to_series()'
    )
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.FAIL
    failed = next(
        check
        for check in report.checks
        if check.status is AuditStatus.FAIL and check.check_id == "plugin.future_invariance"
    )
    assert failed.first_difference is not None
    assert failed.first_difference.kind == "future_dependency"


def test_future_metadata_and_row_presence_fail_prefix_invariance(tmp_path: Path) -> None:
    """Future checks must cover non-numeric metadata and future-row presence."""
    plugin = _plugin(
        tmp_path,
        'lambda panel: panel.select('
        'pl.col("date").dt.epoch("d").max().over("asset").cast(pl.Float64)'
        ').to_series()',
    )
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.FAIL
    failed = next(
        check
        for check in report.checks
        if check.status is AuditStatus.FAIL and check.check_id == "plugin.future_invariance"
    )
    assert failed.first_difference is not None
    assert failed.first_difference.kind == "future_dependency"


def test_stateful_global_cache_cannot_hide_future_dependency(tmp_path: Path) -> None:
    plugin_path = tmp_path / "ai_plugin.py"
    plugin_path.write_text(
        textwrap.dedent(
            """
            import polars as pl
            from quantide.factors.plugins import FactorPlugin

            _STATE = {"mean": None}

            def _compute(panel):
                if _STATE["mean"] is None:
                    _STATE["mean"] = float(panel["close"].mean())
                return panel["close"] / _STATE["mean"]

            FACTOR_PLUGIN = FactorPlugin(
                factor_id="ai_plugin",
                display_name="AI plugin",
                compute=_compute,
                required_columns=("close",),
                warmup_bars=0,
                formula="test",
                principle="test",
            )
            """
        ),
        encoding="utf-8",
    )
    plugins.clear_plugin_cache()
    plugin = plugins.discover_factor_plugins(tmp_path).external_plugins[0]
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.FAIL
    check = next(item for item in report.checks if item.check_id == "plugin.future_invariance")
    assert check.status is AuditStatus.FAIL
    assert check.details["executed_branches"] == ["cold", "warm"]


def test_source_less_plugin_cannot_claim_cold_warm_evidence(tmp_path: Path) -> None:
    def _compute(panel: pl.DataFrame) -> pl.Series:
        return panel.select(pl.col("close").shift(1).over("asset")).to_series()

    plugin = plugins.FactorPlugin(
        factor_id="ai_source_less",
        display_name="source-less",
        compute=_compute,
        required_columns=("close",),
        warmup_bars=1,
    )
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    check = next(item for item in report.checks if item.check_id == "plugin.future_invariance")
    assert check.status is AuditStatus.INCONCLUSIVE
    assert check.details["executed_branches"] == ["cold"]
    assert check.details["warm_branch"] == "unavailable"


def test_contract_rejects_non_finite_values(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, 'lambda panel: panel["close"] / (panel["close"] - panel["close"])')
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.FAIL
    assert report.checks[0].check_id == "plugin.contract"


def test_warmup_window_must_be_null(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, 'lambda panel: panel["close"]')
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    contract = next(check for check in report.checks if check.check_id == "plugin.contract")
    assert contract.status is AuditStatus.FAIL
    assert contract.first_difference is not None
    assert contract.first_difference.kind == "warmup_violation"


def test_budget_exhaustion_is_reported_as_execution_budget_not_factor_defect(
    tmp_path: Path, monkeypatch
) -> None:
    from quantide.service.process_runner import MEMORY, ProcessOutcome

    plugin = _plugin(tmp_path, 'lambda panel: panel["close"]')
    frame = _frame()

    def exhausted(*args, **kwargs):  # type: ignore[no-untyped-def]
        return ProcessOutcome(MEMORY, error="computation exceeded its memory budget (620 > 512)")

    monkeypatch.setattr("quantide.service.process_runner.run_isolated", exhausted)

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    # A budget shortfall is missing evidence, not a wrong formula: it must not
    # permanently gate a correct factor as FAIL.
    assert report.status is AuditStatus.INCONCLUSIVE
    budget_checks = [
        check for check in report.checks if check.details.get("category") == "resource_budget"
    ]
    assert budget_checks
    assert all("执行预算不足" in check.message for check in budget_checks)
    assert {check.details["resource"] for check in budget_checks} == {"memory"}
    golden = next(check for check in report.checks if check.check_id == "plugin.golden_cases")
    assert golden.status is AuditStatus.NOT_APPLICABLE


def test_warm_branch_streams_payloads_from_runtime_temp(tmp_path: Path, _payload_dir: Path) -> None:
    plugin = _plugin(
        tmp_path, 'lambda panel: panel.select(pl.col("close").shift(1).over("asset")).to_series()'
    )
    frame = _frame()

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.PASS
    warm = next(check for check in report.checks if check.check_id == "plugin.future_invariance")
    assert warm.details["executed_branches"] == ["cold", "warm"]
    assert list(_payload_dir.iterdir()) == []


def test_budget_shortfall_keeps_the_factor_usable_end_to_end(
    tmp_path: Path, monkeypatch
) -> None:
    """A correct factor blocked only by budget must stay selectable and saveable."""
    from quantide.service.process_runner import MEMORY, ProcessOutcome

    plugin = _plugin(tmp_path, 'lambda panel: panel["close"]')
    frame = _frame()

    def exhausted(*args, **kwargs):  # type: ignore[no-untyped-def]
        return ProcessOutcome(MEMORY, error="computation exceeded its memory budget (620 > 512)")

    monkeypatch.setattr("quantide.service.process_runner.run_isolated", exhausted)

    report = audit_factor_plugin(plugin, frame, cutoffs=_cutoffs(frame))

    assert report.status is AuditStatus.INCONCLUSIVE
    assert report.status is not AuditStatus.FAIL
    # A budget report must never claim a first difference: there is no evidence
    # about the formula at all.
    assert report.first_difference is None
    budget_checks = [
        check for check in report.checks if check.details.get("category") == "resource_budget"
    ]
    assert budget_checks
    assert all(check.status is AuditStatus.INCONCLUSIVE for check in budget_checks)


def test_small_input_timeout_is_a_contract_failure_not_a_budget_shortfall(
    monkeypatch,
) -> None:
    """A few rows cannot legitimately need the whole time budget."""
    from quantide.factors.plugins import PluginContractError, _plugin_outcome_value
    from quantide.service.process_runner import TIMEOUT, ProcessOutcome

    outcome = ProcessOutcome(TIMEOUT, error="killed after timeout")

    with pytest.raises(PluginContractError) as caught:
        _plugin_outcome_value(outcome, 30.0, rows=12)

    assert "死循环" in str(caught.value)


def test_large_input_timeout_remains_a_budget_shortfall() -> None:
    from quantide.factors.plugins import PluginBudgetError, _plugin_outcome_value
    from quantide.service.process_runner import TIMEOUT, ProcessOutcome

    outcome = ProcessOutcome(TIMEOUT, error="killed after timeout")

    with pytest.raises(PluginBudgetError) as caught:
        _plugin_outcome_value(outcome, 30.0, rows=500_000)

    assert caught.value.resource == "time"


@pytest.mark.parametrize(
    ("error", "memory_bytes"),
    [
        ("MemoryError: Unable to allocate 8.00 GiB", None),
        ("worker exited without a result", 512 * 1024 * 1024),
    ],
)
def test_memory_pressure_is_classified_as_a_budget_shortfall(error, memory_bytes) -> None:
    from quantide.factors.plugins import PluginBudgetError, _plugin_outcome_value
    from quantide.service.process_runner import FAILED, ProcessOutcome

    outcome = ProcessOutcome(FAILED, error=error)

    with pytest.raises(PluginBudgetError) as caught:
        _plugin_outcome_value(outcome, 30.0, memory_bytes=memory_bytes, rows=100)

    assert caught.value.resource.startswith("memory")


def test_naive_30m_bars_audit_with_aware_cutoffs(tmp_path: Path) -> None:
    """Intraday bars keep their wall clock when compared to +08:00 cutoffs."""
    from zoneinfo import ZoneInfo

    plugin = _plugin(
        tmp_path, 'lambda panel: panel.select(pl.col("close").shift(1).over("asset")).to_series()'
    )
    bars = [
        dt.datetime(2025, 1, 2, 10, 0) + dt.timedelta(minutes=30 * index)
        for index in range(12)
    ]
    rows = []
    for asset in range(3):
        for index, bar in enumerate(bars):
            rows.append(
                {
                    "date": bar,
                    "asset": f"{asset:06d}.SZ",
                    "close": 10.0 + asset + index * 0.1,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "volume": 100.0,
                    "amount": 1000.0,
                    "adjust": 1.0,
                }
            )
    frame = pl.DataFrame(rows).sort(["asset", "date"]).with_columns(
        pl.col("date").cast(pl.Datetime("ms"))
    )
    cutoffs = tuple(
        bars[index].replace(tzinfo=ZoneInfo("Asia/Shanghai")) for index in (4, 6, 8)
    )

    report = audit_factor_plugin(plugin, frame, cutoffs=cutoffs)

    assert report.status is AuditStatus.PASS, [check.message for check in report.checks]
