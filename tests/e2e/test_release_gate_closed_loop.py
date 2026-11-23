"""Release gate: a seeded local market runs the real research -> ML -> SHAP loop.

This used to live inside the demo-bundle test.  The demo bundle is gone, but the
closed loop it verified is still the strongest end-to-end evidence: a factor
study, a wind-tunnel PASS, a real LightGBM backtest with trades, and a SHAP
explanation for one of those trades.  The fixture-seeded market provides the
same deterministic local data without any bundled feature.
"""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.data.sqlite import db
from quantide.service.research_backtest import run_single_backtest
from tests.e2e.support.system_settings_session import system_settings_e2e_session

STUDY_START = dt.date(2024, 1, 2)
STUDY_END = dt.date(2024, 6, 28)


@pytest.mark.e2e
@pytest.mark.release_gate
def test_local_market_runs_study_wind_tunnel_ml_and_shap() -> None:
    from quantide.factors.alphatest import load_factor_panel, study_single_factor
    from quantide.service.attribution import explain_prediction
    from quantide.service.factor_wind_tunnel import run_factor_wind_tunnel

    with system_settings_e2e_session():
        # The attribution lookup goes through the strategy registry, which the
        # strategy page populates on first visit.  A headless release gate has to
        # do that explicitly, otherwise ``explain_prediction`` sees no strategy.
        from quantide.service.discovery import strategy_loader

        strategy_loader.ensure_builtin_strategies()

        panel = load_factor_panel(STUDY_START, STUDY_END)
        study = study_single_factor(panel, "ma20_slope", holding_days=5)
        assert study.rank_ic.n_days > 20
        assert study.n_rows > 0

        tunnel = run_factor_wind_tunnel(
            "ma20_slope",
            start=STUDY_START,
            end=STUDY_END,
            save=False,
        )
        assert tunnel.status == "PASS"
        assert tunnel.report.status.value == "PASS"

        backtest = run_single_backtest(
            "MLMomentumReversalStrategy",
            # Start late enough that the attribution replay's panel build has
            # the ~80 trading days of history it needs (the fixture covers 2024).
            start=dt.date(2024, 2, 1),
            end=dt.date(2024, 2, 29),
            initial_cash=1_000_000,
            params={
                "train_window": 20,
                "universe_rebalance_days": 20,
                "retrain_days": 20,
                "top_k": 3,
                "universe_size": 150,
            },
        )
        assert backtest["trade_count"] > 0
        assert backtest["shap_top_features"]
        trades = db.get_trades(portfolio_id=backtest["portfolio_id"])
        assert trades is not None and not trades.is_empty()
        buys = trades.filter(trades["side"] == 1)
        assert not buys.is_empty()
        # Later trades have enough preceding history for the attribution panel,
        # which the 2024-only fixture cannot provide on the first trading days.
        row = buys.sort("tm").tail(1).row(0, named=True)
        trade_date = row["tm"].date()
        attribution = explain_prediction(backtest["portfolio_id"], str(row["asset"]), trade_date)
        assert attribution is not None
        assert str(attribution["engine"]).lower() == "lightgbm"
        assert attribution["features"]
