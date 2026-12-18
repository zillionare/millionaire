"""Input identities and native-period panel dispatch for factor tracking."""

from __future__ import annotations

import datetime
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
import polars as pl

from quantide.factors.plugins import discover_factor_plugins
from quantide.factors.registry import factor_version
from quantide.factors.research import (
    STATISTICS_VERSION,
    HorizonRequest,
    HorizonResult,
    summarize_pairs,
)
from quantide.factors.universe import UniverseFilterConfig, attach_universe_eligibility
from quantide.service.factor_profiles import TrackingProfile
from quantide.service.factor_profiles import profile_hash as _profile_hash
from quantide.service.factor_sources import SOURCE_FIELDS
from quantide.service.factor_study import _study_horizons, compact_universe
from quantide.service.factor_tracking_dates import lookback_start


@dataclass(frozen=True)
class _Labels:
    forward: pl.Series
    exclusions: dict[str, int]
    last_mature: datetime.date | None


class TrackingPanel:
    """Reuse one eligibility mask and its daily labels within one worker batch."""

    def __init__(self, raw: pl.DataFrame, cutoff: datetime.date, days: tuple[datetime.date, ...]):
        self.raw = raw
        self.cutoff = cutoff
        self.days = tuple(sorted({day for day in days if day <= cutoff}))
        self._key: tuple[UniverseFilterConfig, str, str] | None = None
        self._labels: dict[int, _Labels] = {}

    def prepare(self, profile: TrackingProfile) -> None:
        config = UniverseFilterConfig.from_mapping(profile.universe_filter)
        key = (config, profile.price_field, profile.lookback)
        if key == self._key:
            return
        self._key = None
        self._labels.clear()
        self.start = lookback_start(self.cutoff, profile.lookback)
        self.panel, self.diagnostics = attach_universe_eligibility(
            self.raw,
            config,
            fill_timing="next_open" if profile.price_field == "open" else "auction_close",
        )
        compact_universe(self.diagnostics)
        self.data_hash = _panel_fingerprint(self.panel)
        self.universe_hash = _universe_hash(self.panel)
        self._prices = self._daily_prices(profile.price_field)
        self._key = key

    def _daily_prices(self, price: str) -> pl.DataFrame | None:
        # Timestamped signals need the complete exchange-time availability checks.
        if "available_at" in self.panel.columns or price not in self.panel.columns:
            return None
        if not self.panel.schema[price].is_numeric() or self.panel.schema["date"] != pl.Date:
            return None
        calendar = pl.DataFrame({"date": self.days}, schema={"date": pl.Date}).with_row_index(
            "slot"
        )
        prices = self.panel.select(
            "asset", "date", "_eligible", pl.col(price).cast(pl.Float64).alias("price")
        )
        prices = prices.with_row_index().join(calendar, on="date", how="left").sort("asset", "date")
        if prices["slot"].null_count() or prices.select("asset", "date").is_duplicated().any():
            raise ValueError("duplicate asset/date or panel date absent from calendar")
        self.selected = self.panel["date"].is_between(self.start, self.cutoff)
        self.actual = self.panel["date"].filter(self.selected).unique().sort().to_list()
        return prices

    def _forward(self, holding: int) -> _Labels:
        if holding not in self._labels:
            assert self._prices is not None
            self._labels[holding] = self._daily_labels(self._prices, holding + 1)
        return self._labels[holding]

    def _daily_labels(self, prices: pl.DataFrame, distance: int) -> _Labels:
        # With unique, sorted (asset, slot) keys an exact slot distance proves
        # every intervening session exists, including through suspensions.
        slot = prices["slot"].cast(pl.Int64)
        eligible = prices["_eligible"]
        mature = slot + distance < len(self.days)
        path = (prices["asset"] == prices["asset"].shift(-distance)) & (
            slot.shift(-distance) == slot + distance
        )
        entry, exit_price = prices["price"].shift(-1), prices["price"].shift(-distance)
        valid = (
            eligible
            & mature
            & path
            & entry.is_finite()
            & exit_price.is_finite()
            & (entry > 0)
            & (exit_price > 0)
        ).fill_null(False)
        # Preserve original row order, including ties, before the statistical reducers.
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            returns = exit_price.to_numpy() / entry.to_numpy() - 1.0
        forward = pl.Series("forward", returns).set(~valid, None).gather(prices["index"].arg_sort())
        selected = prices["date"].is_between(self.start, self.cutoff)
        counts = {
            "unmatured": int((selected & eligible & ~mature).sum()),
            "missing_price_or_calendar": int((selected & eligible & mature & ~valid).sum()),
            "unavailable_factor": 0,
            "late_factor": 0,
            "unavailable_price": 0,
            "invalid_factor": 0,
            "ineligible_universe": int((selected & ~eligible).sum()),
        }
        last = prices["date"].filter(selected & valid).max()
        return _Labels(forward, counts, last if isinstance(last, datetime.date) else None)

    def horizons(self, profile: TrackingProfile) -> list[HorizonResult]:
        factor = profile.factor_id
        if (
            self._prices is None
            or factor not in self.panel.columns
            or not self.panel.schema[factor].is_numeric()
        ):
            return _study_horizons(
                factor,
                self.start,
                self.cutoff,
                profile.effective_holding_days,
                self.panel,
                self.cutoff,
                self.days,
                profile.price_field,
                None,
            )
        values = self.panel[factor].cast(pl.Float64)
        finite = values.is_finite().fill_null(False)
        dates = self.panel["date"]
        coverage = dates.filter(finite & (dates <= self.cutoff)).unique().sort().to_list()
        results = []
        for holding in profile.effective_holding_days:
            labels = self._forward(holding)
            counts = labels.exclusions.copy()
            valid = self.selected & labels.forward.is_not_null()
            counts["invalid_factor"] = int((valid & ~finite).sum())
            valid &= finite
            counts["missing_price_or_calendar"] += int((valid & ~labels.forward.is_finite()).sum())
            pairs = pl.DataFrame([dates, values, labels.forward]).filter(
                valid & labels.forward.is_finite()
            )
            request = HorizonRequest(
                factor,
                holding,
                self.start,
                self.cutoff,
                self.cutoff,
                price=profile.price_field,
                calendar=self.days,
            )
            results.append(
                summarize_pairs(
                    request,
                    pairs,
                    self.actual,
                    int(self.selected.sum()),
                    [labels.last_mature] if labels.last_mature else [],
                    coverage,
                    counts,
                )
            )
        return results


def _panel_fingerprint(panel: Any) -> str:
    digest = hashlib.sha256()
    digest.update(",".join(panel.columns).encode())
    digest.update(str(panel.shape).encode())
    digest.update(panel.hash_rows(seed=0).to_numpy().tobytes())
    return digest.hexdigest()


def _universe_hash(panel: Any) -> str:
    assets = sorted({str(asset) for asset in panel["asset"].to_list()})
    return hashlib.sha256("\n".join(assets).encode()).hexdigest()


def _idempotency_key(factor_id: str, profile: TrackingProfile, snapshot: dict[str, Any]) -> str:
    payload = {
        "factor_id": factor_id,
        "factor_version": factor_version(factor_id),
        "statistics_version": STATISTICS_VERSION,
        "dependency_hash": snapshot.get("dependency_hash"),
        "profile_revision": profile.revision,
        "profile_hash": _profile_hash(profile),
        "panel_start": snapshot.get("panel_start"),
        "evaluation_start": snapshot.get("evaluation_start"),
        "data_hash": snapshot.get("data_hash"),
        "universe_hash": snapshot.get("universe_hash"),
        "calendar_version": snapshot.get("calendar_version"),
        "data_cutoff": snapshot.get("data_cutoff"),
        "source_token": snapshot.get("source_token"),
    }
    payload.update({field: snapshot.get(field) for field in SOURCE_FIELDS})
    return hashlib.sha1(  # noqa: S324
        json.dumps(payload, sort_keys=True).encode()
    ).hexdigest()


def dispatch_panel_groups(
    factor_ids: list[str],
    lookback: str,
    refresh: Callable[..., Any],
    **options: Any,
) -> bool:
    """Keep native signals on their own panels while daily factors share raw prices."""
    discovery = discover_factor_plugins()
    groups: dict[str, list[str]] = {}
    for factor_id in factor_ids:
        plugin = discovery.by_id(factor_id)
        key = factor_id if plugin is not None and plugin.bar_interval != "1d" else "1d"
        groups.setdefault(key, []).append(factor_id)
    if len(groups) <= 1:
        return False
    # Deterministic order keeps a retried batch stable; ``dict`` insertion
    # order follows the caller's selection, which is not stable across runs.
    for key in sorted(groups):
        refresh(groups[key], lookback, **options)
    return True


def latest_source_day(source: dict[str, Any]) -> datetime.date | None:
    """Return the last stored session from a tracked source snapshot."""
    token = source.get("source_token")
    if not isinstance(token, (list, tuple)) or len(token) < 2:
        return None
    try:
        return datetime.date.fromisoformat(token[1])
    except (TypeError, ValueError):
        return None


def is_current(profile: TrackingProfile, source: dict[str, Any], revision: int) -> bool:
    """Whether the stored snapshot already matches the current inputs.

    An automatic/resume run skips a factor whose snapshot is successful, not
    stale and built from the same profile, factor, statistics and raw sources.
    """
    from quantide.service import factor_tracking as ft

    state = ft._load_summary_state(profile.factor_id)
    current = state.get("current")
    if not isinstance(current, dict) or current.get("status") != "ok":
        return False
    if ft._attempt_status(state.get("last_attempt")) in {"failed", "interrupted", "running"}:
        return False
    if ft._config_changed(profile, current):
        return False
    return ft._data_stale(current, source, latest_source_day(source), revision) is False


def refresh_order(profiles: list[TrackingProfile]) -> list[TrackingProfile]:
    """Factors without a result first, then the rest, deterministically."""
    from quantide.service import factor_tracking as ft

    def _has_current(profile: TrackingProfile) -> bool:
        current = ft._load_summary_state(profile.factor_id).get("current")
        return isinstance(current, dict) and current.get("status") == "ok"

    return sorted(profiles, key=lambda profile: (_has_current(profile), profile.factor_id))
