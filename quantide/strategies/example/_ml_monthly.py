"""Monthly ML support: month-end features, next-month rank labels, a model.

Pure functions so tests can compute expected labels by hand.  The label is the
cross-sectional rank of the return from next month's first open to the month
after's first open, matching the ``next_open`` execution of the strategy.

Training excludes any signal month whose exit point is not earlier than the
current decision point (purge), which is what makes the label leak-free.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import polars as pl

from quantide.data.datasets.schema import DatasetId

REQUIRED_DATASETS_1M: tuple[DatasetId, ...] = (
    "bars:1d",
    "security_list",
    "st_status",
    "limit_price",
    "adj_factor",
)
DEFAULT_MONTH_WINDOW = 60
MIN_RANK_SAMPLE = 2


@dataclass
class MonthlyRankModel:
    """A LightGBM ranker over month-end features, fitted to next-month ranks.

    Labels are cross-sectional ranks in ``[0, 1]``, so the fitted target is a
    ranking score, not a return forecast.  Training is single-threaded with a
    fixed seed and a deterministic boosting order (``D-22``), and a model that
    has not been fitted falls back to the momentum feature — the documented
    "no model yet" behaviour — instead of inventing a score.
    """

    weights: dict[str, float] = field(default_factory=dict)
    fitted_months: int = 0
    feature_ids: tuple[str, ...] = ()
    train_start: str = ""
    train_end: str = ""
    _booster: Any = None

    @property
    def ready(self) -> bool:
        return self._booster is not None

    def fit(
        self,
        labels: dict[dt.date, dict[str, float]],
        *,
        window: int,
        features: dict[dt.date, dict[str, dict[str, float]]] | None = None,
    ) -> None:
        """Fit on the matured months, optionally with their month-end features.

        Without a feature panel the model keeps its deterministic
        momentum-only behaviour, so callers that have labels but no features
        still get a reproducible ranking.
        """
        months = sorted(labels)[-window:]
        self.fitted_months = len(months)
        self.weights = {}
        self._booster = None
        if not features:
            self._fit_rank_mean(labels, months)
            return
        rows = _training_rows(labels, features, months)
        if len(rows) < MIN_TRAINING_ROWS:
            self._fit_rank_mean(labels, months)
            return
        self._booster = _fit_booster(rows)
        self.feature_ids = MONTHLY_FEATURE_IDS
        dates = sorted({row["month"] for row in rows})
        self.train_start, self.train_end = str(dates[0]), str(dates[-1])

    def _fit_rank_mean(
        self, labels: dict[dt.date, dict[str, float]], months: list[dt.date]
    ) -> None:
        totals, counts = 0.0, 0
        for month in months:
            for rank in labels[month].values():
                totals += rank
                counts += 1
        self.weights = {"rank": totals / max(counts, 1)}

    def rank(self, features: dict[str, dict[str, float]]) -> list[str]:
        """Order assets by their month-end feature score, descending."""
        if self._booster is not None:
            return self._booster_rank(features)
        scored: list[tuple[float, str]] = []
        for asset, values in features.items():
            score = sum(values.get(name, 0.0) * weight for name, weight in self.weights.items())
            if not self.weights:
                score = values.get("momentum", 0.0)
            scored.append((score, asset))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [asset for _, asset in scored]

    def _booster_rank(self, features: dict[str, dict[str, float]]) -> list[str]:
        assets = sorted(features)
        if not assets:
            return []
        matrix = [
            [float(features[asset].get(name, 0.0)) for name in self.feature_ids] for asset in assets
        ]
        scores = self._booster.predict(matrix)
        order = sorted(
            zip(assets, (float(value) for value in scores), strict=True),
            key=lambda item: (-item[1], item[0]),
        )
        return [asset for asset, _ in order]

    def feature_mapping(self) -> dict[str, Any]:
        """Return the provenance a verdict and a model reference must carry."""
        return {
            "engine": "LightGBM" if self.ready else "RankMean",
            "feature_ids": list(self.feature_ids),
            "fitted_months": self.fitted_months,
            "train_start": self.train_start,
            "train_end": self.train_end,
        }


#: Fewest labelled feature rows before a booster is fitted (else rank-mean).
MIN_TRAINING_ROWS = 20
#: Month-end features the monthly panel exposes to the model.
MONTHLY_FEATURE_IDS: tuple[str, ...] = ("momentum", "volatility", "last_return")
#: Deterministic LightGBM settings (``D-22``).
MONTHLY_LIGHTGBM_PARAMS: dict[str, Any] = {
    "n_estimators": 40,
    "max_depth": 3,
    "num_leaves": 7,
    "learning_rate": 0.05,
    "min_child_samples": 5,
    "subsample_for_bin": 200,
    "verbosity": -1,
    "n_jobs": 1,
    "deterministic": True,
    "force_row_wise": True,
    "random_state": 42,
}


def _training_rows(
    labels: dict[dt.date, dict[str, float]],
    features: dict[dt.date, dict[str, dict[str, float]]],
    months: list[dt.date],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for month in months:
        month_features = features.get(month)
        if not month_features:
            continue
        for asset, rank in labels[month].items():
            values = month_features.get(asset)
            if values is None:
                continue
            rows.append({"month": month, "asset": asset, "label": rank, **values})
    return rows


def _fit_booster(rows: list[dict[str, Any]]) -> Any:
    import lightgbm as lgb

    matrix = [[float(row.get(name, 0.0)) for name in MONTHLY_FEATURE_IDS] for row in rows]
    target = [float(row["label"]) for row in rows]
    model = lgb.LGBMRegressor(**MONTHLY_LIGHTGBM_PARAMS)
    model.fit(matrix, target)
    return model


def monthly_feature_panel(
    series: dict[str, Any],
    months: list[dt.date],
) -> dict[dt.date, dict[str, dict[str, float]]]:
    """Month-end features for each signal month, using only months up to it.

    The panel is rebuilt per signal month so a feature can never read a month
    that had not closed yet.
    """
    panel: dict[dt.date, dict[str, dict[str, float]]] = {}
    for month in sorted(months):
        panel[month] = month_end_features(
            {asset: _closed_until(asset_series, month) for asset, asset_series in series.items()}
        )
    return panel


def _closed_until(asset_series: Any, month: dt.date) -> SimpleNamespace:
    """Return a series view holding only the bars closed by ``month``."""
    return SimpleNamespace(
        closed=tuple(bar for bar in getattr(asset_series, "closed", ()) if bar.month <= month),
        forming=(),
        incomplete=(),
    )


def month_end_features(series: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Compute month-end features from closed monthly bars only.

    ``momentum`` is the trailing 12-closed-month return; ``volatility`` is the
    standard deviation of monthly returns.  Forming or incomplete months never
    contribute.
    """
    features: dict[str, dict[str, float]] = {}
    for asset, asset_series in series.items():
        closed = list(getattr(asset_series, "closed", ()))
        if len(closed) < 2:
            continue
        closes = [float(bar.close) for bar in closed if bar.close is not None]
        if len(closes) < 2:
            continue
        window = closes[-min(len(closes), 13) :]
        momentum = window[-1] / window[0] - 1.0
        returns = [
            window[index] / window[index - 1] - 1.0
            for index in range(1, len(window))
            if window[index - 1]
        ]
        mean = sum(returns) / len(returns) if returns else 0.0
        variance = (
            sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
            if len(returns) > 1
            else 0.0
        )
        features[str(asset)] = {
            "momentum": momentum,
            "volatility": variance**0.5,
            "last_return": window[-1] / window[-2] - 1.0 if window[-2] else 0.0,
        }
    return features


def _month_open(bar: Any) -> float | None:
    value = getattr(bar, "open", None)
    return float(value) if value is not None else None


def _forward_returns(
    per_asset_closed: dict[str, list[Any]],
    entry_key: tuple[int, int],
    exit_key: tuple[int, int],
) -> dict[str, float]:
    """Return (exit_open / entry_open - 1) for every asset with both bars."""
    returns: dict[str, float] = {}
    for asset, bars in per_asset_closed.items():
        entry_bar = _bar_for(bars, entry_key)
        exit_bar = _bar_for(bars, exit_key)
        if entry_bar is None or exit_bar is None:
            continue
        entry, exit_price = _month_open(entry_bar), _month_open(exit_bar)
        if entry is None or exit_price is None or entry <= 0:
            continue
        returns[asset] = exit_price / entry - 1.0
    return returns


def monthly_rank_labels(
    series: dict[str, Any],
    calendar: Any,
    *,
    as_of: dt.date | None = None,
) -> dict[dt.date, dict[str, float]]:
    """Cross-sectional rank of next-month returns, purged at ``as_of``.

    For signal month ``m`` the return runs from month ``m+1``'s first open to
    month ``m+2``'s first open.  A month is included only when its exit month is
    ``<= as_of``'s month, so the label's exit is known before the decision.
    """
    del calendar  # the monthly series already carries the authoritative grid
    cutoff_key = (as_of.year, as_of.month) if as_of is not None else None
    per_asset_closed = {
        asset: list(getattr(asset_series, "closed", ())) for asset, asset_series in series.items()
    }
    month_keys = sorted(
        {(bar.month.year, bar.month.month) for bars in per_asset_closed.values() for bar in bars}
    )
    labels: dict[dt.date, dict[str, float]] = {}
    for index, key in enumerate(month_keys):
        if index + 2 >= len(month_keys):
            break
        exit_key = month_keys[index + 2]
        if cutoff_key is not None and exit_key > cutoff_key:
            break
        returns = _forward_returns(per_asset_closed, month_keys[index + 1], exit_key)
        if len(returns) < MIN_RANK_SAMPLE:
            continue
        labels[dt.date(key[0], key[1], 1)] = _average_ranks(returns)
    return labels


def _bar_for(bars: list[Any], key: tuple[int, int]) -> Any | None:
    for bar in bars:
        if (bar.month.year, bar.month.month) == key:
            return bar
    return None


def _average_ranks(returns: dict[str, float]) -> dict[str, float]:
    """Rank returns in [0, 1]; ties share the average rank."""
    ordered = sorted(returns.items(), key=lambda item: (item[1], item[0]))
    count = len(ordered)
    ranks: dict[str, float] = {}
    index = 0
    while index < count:
        end = index
        while end + 1 < count and ordered[end + 1][1] == ordered[index][1]:
            end += 1
        # Average of the 1-based positions spanned by the tie group.
        average = (index + 1 + end + 1) / 2.0
        normalised = (average - 1.0) / (count - 1) if count > 1 else 0.5
        for position in range(index, end + 1):
            ranks[ordered[position][0]] = normalised
        index = end + 1
    return ranks


def label_frame(labels: dict[dt.date, dict[str, float]]) -> pl.DataFrame:
    """Flatten labels into ``(month, asset, rank)`` rows for inspection."""
    rows = [
        {"month": month, "asset": asset, "rank": rank}
        for month, ranks in sorted(labels.items())
        for asset, rank in sorted(ranks.items())
    ]
    return (
        pl.DataFrame(rows)
        if rows
        else pl.DataFrame(
            {"month": [], "asset": [], "rank": []},
            schema={"month": pl.Date, "asset": pl.Utf8, "rank": pl.Float64},
        )
    )


def monthly_identity(broker: Any, config: dict[str, Any]) -> tuple[str, str]:
    """Return (lifecycle, account_id) shared by every monthly strategy."""
    kind = getattr(broker, "kind", "")
    kind_value = str(getattr(kind, "value", kind))
    lifecycle = str(
        config.get("lifecycle")
        or {"bt": "backtest", "sim": "paper", "qmt": "live"}.get(kind_value, "unknown")
    )
    account_id = str(config.get("account_id") or getattr(broker, "portfolio_id", ""))
    return lifecycle, account_id


async def submit_monthly_intent(strategy: Any, intent: dict[str, Any], day: dt.date) -> None:
    """Submit one durable monthly intent and complete it once the broker accepts."""
    from quantide.service.monthly_intents import execute_intent, position_shares

    sold_out = position_shares(strategy.broker, str(intent["asset"])) <= 0
    if intent["direction"] == "sell" and sold_out:
        strategy._store.complete(str(intent["key"]))
        return
    execute_date = max(dt.date.fromisoformat(str(intent["execute_date"])), day)
    order_time = dt.datetime.combine(execute_date, dt.time(9, 30), tzinfo=_tz())
    try:
        result = await execute_intent(strategy.broker, intent, order_time=order_time)
    except Exception as exc:
        strategy.log(f"monthly intent {intent.get('key')} failed: {exc}", level="WARNING")
        return
    if result is None or not getattr(result, "qt_oid", ""):
        return
    strategy._store.complete(str(intent["key"]))


def _tz() -> Any:
    from quantide.config.settings import get_timezone

    return get_timezone()


def monthly_intent_payload(
    strategy: Any,
    *,
    key: str,
    order_id: str,
    asset: str,
    signal_date: dt.date,
    execute_date: dt.date,
    direction: str,
    amount: float,
    shares: int,
) -> dict[str, Any]:
    """Build the durable intent dict shared by the monthly strategies."""
    return {
        "key": key,
        "order_id": order_id,
        "namespace": strategy.namespace,
        "account_id": strategy.account_id,
        "lifecycle": strategy.lifecycle,
        "strategy_id": strategy.strategy_id,
        "strategy_version": strategy.VERSION,
        "params": strategy.params,
        "asset": asset,
        "signal_date": signal_date.isoformat(),
        "execute_date": execute_date.isoformat(),
        "direction": direction,
        "amount": amount,
        "shares": shares,
        "strategy": strategy.__class__.__name__,
    }
