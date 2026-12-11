"""Record actual training samples at the ML fit boundary, without changing them."""

from contextlib import ExitStack
from unittest.mock import patch


def observe_training(scenario, events):
    stack = ExitStack()
    if scenario == "lightgbm_1m":
        from quantide.strategies.example import _ml_monthly

        fit = _ml_monthly._fit_booster

        def monthly(rows, feature_ids):
            months = sorted({str(row["month"]) for row in rows})
            events.append(
                {
                    "start": months[0],
                    "end": months[-1],
                    "periods": len(months),
                    "rows": len(rows),
                    "assets": len({row["asset"] for row in rows}),
                }
            )
            return fit(rows, feature_ids)

        stack.enter_context(patch.object(_ml_monthly, "_fit_booster", monthly))
    elif scenario == "lightgbm_30m":
        from quantide.strategies.example._ml_intraday import MinuteRankModel

        fit = MinuteRankModel.fit

        def minute(model, panel, *args, **kwargs):
            fitted = fit(model, panel, *args, **kwargs)
            events.append(
                {
                    "start": str(model.train_start),
                    "end": str(model.train_end),
                    "periods": panel["date"].n_unique(),
                    "rows": model.fitted_rows,
                    "assets": panel["asset"].n_unique(),
                    "embargo": model.embargo_bars,
                }
            )
            return fitted

        stack.enter_context(patch.object(MinuteRankModel, "fit", minute))
    return stack
