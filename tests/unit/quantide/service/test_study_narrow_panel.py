"""A study computes its target factor only, and budget limits stay diagnosable."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import polars as pl
import pytest

from quantide.factors.plugins import PluginBudgetError
from quantide.service import ai_factor_tools, factor_study

_DATES = [dt.date(2024, 2, 1) + dt.timedelta(days=index) for index in range(8)]
_TARGET = "ai_probe_target"


def _bars() -> pl.DataFrame:
    return pl.DataFrame(
        [
            {
                "date": day,
                "asset": f"{600000 + asset:06d}.SH",
                "open": 10.0 + asset * 0.1 + index * 0.05,
                "high": 11.0 + asset * 0.07 + index * 0.05,
                "low": 9.5 + asset * 0.1 + index * 0.05,
                "close": 10.0 + asset * 0.03 + index * 0.06,
                "volume": 1000.0 + asset * 7.0 + index * 3.0,
            }
            for asset in range(30)
            for index, day in enumerate(_DATES)
        ]
    )


def _discovery(factor_id: str) -> SimpleNamespace:
    plugin = SimpleNamespace(factor_id=factor_id, bar_interval="1d")

    def by_id(requested: str):
        return plugin if requested == factor_id else None

    return SimpleNamespace(by_id=by_id)


def test_study_panel_requests_only_the_target_factor(monkeypatch) -> None:
    """A study must not compute every built-in feature and every registered plugin."""
    raw = _bars()
    requested: list[tuple[list[str] | None, bool]] = []

    def _load(start, end, assets=None, *, feature_cols=None, strict_plugins=False):
        # The stub must receive ``strict_plugins`` explicitly: swallowing it
        # would let a regression that drops the flag pass unnoticed.
        requested.append((None if feature_cols is None else list(feature_cols), strict_plugins))
        frame = raw.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if feature_cols:
            frame = frame.with_columns([pl.col("close").alias(name) for name in feature_cols])
        return frame

    monkeypatch.setattr(factor_study, "load_factor_panel", _load)
    monkeypatch.setattr(factor_study, "discover_factor_plugins", lambda: _discovery(_TARGET))
    monkeypatch.setattr(factor_study, "trading_days", lambda start, end: tuple(sorted(_DATES)))

    panel, _cutoff, _days, interval = factor_study._load_study_panel(
        _TARGET, dt.date(2024, 2, 2), dt.date(2024, 2, 5), None, None
    )

    assert requested == [([_TARGET], True)]
    assert _TARGET in panel.columns
    assert interval == "1d"


def test_builtin_factor_study_computes_no_external_plugin(monkeypatch) -> None:
    """A built-in factor study asks for the price spine only."""
    raw = _bars().with_columns(pl.col("close").alias("bias_5"))
    requested: list[tuple[list[str] | None, bool]] = []

    def _load(start, end, assets=None, *, feature_cols=None, strict_plugins=False):
        requested.append((None if feature_cols is None else list(feature_cols), strict_plugins))
        return raw

    monkeypatch.setattr(factor_study, "load_factor_panel", _load)
    monkeypatch.setattr(factor_study, "discover_factor_plugins", lambda: _discovery(_TARGET))
    monkeypatch.setattr(factor_study, "trading_days", lambda start, end: tuple(sorted(_DATES)))

    factor_study._load_study_panel("bias_5", dt.date(2024, 2, 2), dt.date(2024, 2, 5), None, None)

    assert requested == [([], True)]


def test_study_panel_keeps_budget_error_instead_of_missing_factor(monkeypatch) -> None:
    """A resource limit keeps its ``resource``; it is not a broken factor."""

    def _over_budget(*_args, **_kwargs):
        raise PluginBudgetError("插件计算超过内存预算", resource="memory")

    monkeypatch.setattr(factor_study, "load_factor_panel", _over_budget)
    monkeypatch.setattr(factor_study, "discover_factor_plugins", lambda: _discovery(_TARGET))

    with pytest.raises(PluginBudgetError) as caught:
        factor_study._load_study_panel(
            _TARGET, dt.date(2024, 2, 2), dt.date(2024, 2, 5), None, None
        )

    assert caught.value.resource == "memory"


def test_study_worker_returns_a_structured_budget_refusal(monkeypatch) -> None:
    """A budget limit becomes a typed sentinel, not ``missing factor``."""

    def _over_budget(*_args, **_kwargs):
        raise PluginBudgetError("插件计算超过内存预算", resource="memory")

    # The worker normally binds the ambient config/data home (and the global
    # SQLite singleton) before running; a unit test must not do any of that.
    monkeypatch.setattr(ai_factor_tools, "_prepare_isolated_worker", lambda _payload: None)
    monkeypatch.setattr("quantide.service.factor_study.run_custom_study", _over_budget)
    from quantide.data.sqlite import db

    before = (db._initialized, str(getattr(db, "db_path", "")))

    result = ai_factor_tools._study_worker(
        {
            "factor_id": _TARGET,
            "start": "2024-02-02",
            "end": "2024-02-06",
            "holdings": [1, 5],
        }
    )

    # Rebinding the process-global database here used to leak into later Web
    # e2e sessions, because the fixture captures/restores that singleton.
    assert (db._initialized, str(getattr(db, "db_path", ""))) == before
    assert result["__tool_error__"]["code"] == "resource_budget"
    assert result["__tool_error__"]["resource"] == "memory"


def test_worker_sentinel_errors_are_raised_at_the_tool_boundary(monkeypatch) -> None:
    """A worker-returned ``__tool_error__`` must not be summarized as success."""
    monkeypatch.setattr(
        ai_factor_tools,
        "run_isolated",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="succeeded",
            value={
                "__tool_error__": {
                    "code": "resource_budget",
                    "message": "budget",
                    "resource": "memory",
                }
            },
            error="",
        ),
    )

    with pytest.raises(ai_factor_tools.AIToolError) as caught:
        ai_factor_tools._run_process(object(), {}, timeout=1.0, cancel=None)

    assert caught.value.code == "resource_budget"
    assert caught.value.data == {"resource": "memory"}


def test_study_panel_surfaces_a_budget_failure_from_the_real_loader(monkeypatch) -> None:
    """Without mocking ``load_factor_panel`` the budget error must keep its type.

    ``compute_feature_panel(..., strict_plugins=True)`` is what turns a plugin
    budget failure into ``PluginBudgetError``; a silent ``ValueError("没有可用数值")``
    would hide a resource limit behind a broken-factor diagnosis.
    """
    from quantide.factors import plugins

    plugin = SimpleNamespace(
        factor_id=_TARGET,
        bar_interval="1d",
        source_path="/tmp/budget_plugin.py",
        required_columns=(),
        price_adjustment="hfq",
        warmup_bars=1,
    )

    def _discover():
        return SimpleNamespace(plugins=(plugin,), by_id=lambda factor_id: plugin)

    def _compute(*_args, **_kwargs):
        raise PluginBudgetError("插件计算超过内存预算", resource="memory")

    from quantide.factors import registry

    monkeypatch.setattr(plugins, "discover_factor_plugins", _discover)
    monkeypatch.setattr(plugins, "compute_plugin", _compute)
    monkeypatch.setattr(registry, "discover_factor_plugins", _discover)
    monkeypatch.setattr(factor_study, "discover_factor_plugins", _discover)
    monkeypatch.setattr(
        "quantide.data.models.daily_bars.daily_bars.get_bars_in_range",
        lambda *args, **kwargs: _bars(),
    )

    with pytest.raises(PluginBudgetError) as caught:
        factor_study._load_study_panel(
            _TARGET, dt.date(2024, 2, 2), dt.date(2024, 2, 5), None, None
        )

    assert caught.value.resource == "memory"
