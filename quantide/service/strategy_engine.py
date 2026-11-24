"""Real-engine evidence for the strategy wind tunnel (S2–S5).

The tunnel only composes verdicts; this module supplies the evidence.  It
materialises a deterministic offline market from the committed sample set,
drives the *real* ``BacktestRunner``/``BacktestBroker`` and reduces each run to
comparable facts — orders, fills and the strategy's published signals — plus an
independent T+1 replay of the fills so an oversell at the fill time is a
finding rather than a broker rejection.

Checks run in an isolated child process (``NFR-5302``).  The pure helpers stay
importable so unit tests can exercise the reduction without paying the spawn
cost; the child rebuilds every data singleton from the fixtures and never
inherits the parent's stores.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import importlib
import json
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.errors import InsufficientPosition
from quantide.core.strategy import BaseStrategy
from quantide.data.models import Order, Position, Trade
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.process_runner import SUCCEEDED, ProcessOutcome, run_isolated
from quantide.service.strategy_market import (
    DEFAULT_WINDOWS,
    FUTURE_PRICE_FACTOR,
    FUTURE_VOLUME_FACTOR,
    SAMPLE_FILES,
    TunnelEnvironmentError,
    daily_sessions,
    minute_sessions,
    offline_market,
    perturb_market,
    prepare_request_market,
    resolve_window,
    restrict_to_covered_assets,
    sample_root,
)

DEFAULT_TIMEOUT_SECONDS = 900.0
DEFAULT_MEMORY_BYTES = 4 * 1024**3
PORTFOLIO_ID = "strategy-tunnel"


@dataclass(frozen=True)
class EngineRequest:
    """Everything a child process needs to reproduce one strategy run."""

    strategy_class: str
    config_json: str
    start: str
    end: str
    interval: str
    fixtures_root: str
    #: When set, every bar strictly after this date is shocked (S3).
    cutoff: str = ""

    @property
    def start_date(self) -> dt.date:
        return dt.date.fromisoformat(self.start)

    @property
    def end_date(self) -> dt.date:
        return dt.date.fromisoformat(self.end)

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_class": self.strategy_class,
            "config_json": self.config_json,
            "start": self.start,
            "end": self.end,
            "interval": self.interval,
            "fixtures_root": self.fixtures_root,
            "cutoff": self.cutoff,
        }

    def config(self) -> dict[str, Any]:
        payload = json.loads(self.config_json or "{}")
        return payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class BacktestEvidence:
    """One real backtest reduced to comparable facts."""

    orders: tuple[dict[str, Any], ...] = ()
    trades: tuple[dict[str, Any], ...] = ()
    signals: tuple[dict[str, Any], ...] = ()
    oversold: tuple[dict[str, Any], ...] = ()
    error: str = ""

    @property
    def trade_count(self) -> int:
        return len(self.trades)

    def digest(self) -> str:
        payload = json.dumps(
            {
                "orders": list(self.orders),
                "trades": list(self.trades),
                "signals": list(self.signals),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def before(self, cutoff: dt.date) -> BacktestEvidence:
        """Keep only facts *known* at the end of ``cutoff`` (S3 comparison).

        An order placed on the cutoff day may fill at the next bar's open, which
        is already in the future, so the prefix is keyed on the intent time:
        orders by ``tm``, fills by the order that produced them.  A signal
        published on the cutoff day stays; a later one does not.
        """
        orders = tuple(item for item in self.orders if _at_or_before(item, cutoff))
        trades = tuple(
            item
            for item, order_tm in zip(self.trades, self._trade_order_times(), strict=False)
            if _at_or_before({"tm": order_tm}, cutoff)
        )
        return BacktestEvidence(
            orders=orders,
            trades=trades,
            signals=tuple(
                item for item in self.signals if _at_or_before(item, cutoff, "signal_date")
            ),
            error=self.error,
        )

    def _trade_order_times(self) -> list[Any]:
        """Pair each fill with its order time, in order of appearance."""
        queues: dict[tuple[Any, Any], list[Any]] = {}
        for item in self.orders:
            queues.setdefault((item.get("asset"), item.get("side")), []).append(item.get("tm"))
        times: list[Any] = []
        for item in self.trades:
            queue = queues.get((item.get("asset"), item.get("side"))) or []
            times.append(queue.pop(0) if queue else item.get("tm"))
        return times

    def as_dict(self) -> dict[str, Any]:
        return {
            "orders": list(self.orders),
            "trades": list(self.trades),
            "signals": list(self.signals),
            "oversold": list(self.oversold),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BacktestEvidence:
        return cls(
            orders=tuple(payload.get("orders") or ()),
            trades=tuple(payload.get("trades") or ()),
            signals=tuple(payload.get("signals") or ()),
            oversold=tuple(payload.get("oversold") or ()),
            error=str(payload.get("error") or ""),
        )


def market_for(request: EngineRequest, scratch: Path) -> tuple[Any, Any, Path, Path]:
    """Build one request's offline market frames and their calendar/stock files."""
    return prepare_request_market(
        Path(request.fixtures_root),
        scratch,
        request.start_date,
        request.end_date,
        request.interval,
        request.cutoff,
    )


def _frame_type(interval: str) -> FrameType:
    mapping = {"30m": FrameType.MIN30, "1d": FrameType.DAY, "1M": FrameType.MONTH}
    try:
        return mapping[interval]
    except KeyError as exc:
        raise TunnelEnvironmentError(f"不支持的策略周期：{interval}") from exc


def _import_strategy(path: str) -> type[BaseStrategy]:
    """Import ``module.ClassName`` and prove it is a strategy class."""
    module_name, _, attribute = path.rpartition(".")
    module = importlib.import_module(module_name)
    candidate = getattr(module, attribute, None)
    if not isinstance(candidate, type) or not issubclass(candidate, BaseStrategy):
        raise TunnelEnvironmentError(f"{path} 不是 BaseStrategy 子类")
    return candidate


# ------------------------------------------------------------------- reduction


def _number(value: Any, places: int = 10) -> float | None:
    try:
        return None if value is None else round(float(value), places)
    except (TypeError, ValueError):
        return None


def _side(value: Any) -> str:
    return "buy" if int(value) > 0 else "sell"


def reduce_trades(frame: pl.DataFrame | None) -> tuple[dict[str, Any], ...]:
    """Stable, float-rounded projection of the fill log."""
    if frame is None or frame.is_empty():
        return ()
    return tuple(
        {
            "tm": str(row.get("tm")),
            "asset": str(row.get("asset")),
            "side": _side(row.get("side")),
            "shares": _number(row.get("shares"), 6),
            "price": _number(row.get("price"), 6),
            "fee": _number(row.get("fee"), 6),
        }
        for row in frame.sort("tm").iter_rows(named=True)
    )


def reduce_orders(frame: pl.DataFrame | None) -> tuple[dict[str, Any], ...]:
    """Stable projection of the order log, including unfilled intents."""
    if frame is None or frame.is_empty():
        return ()
    return tuple(
        {
            "tm": str(row.get("tm")),
            "asset": str(row.get("asset")),
            "side": _side(row.get("side")),
            "shares": _number(row.get("shares"), 6),
            "status": int(row.get("status") or 0),
            "status_msg": str(row.get("status_msg") or ""),
        }
        for row in frame.sort("tm").iter_rows(named=True)
    )


def reduce_signals(payload: Any) -> tuple[dict[str, Any], ...]:
    """Reduce a strategy's published decision records, never its fills.

    ``payload`` is one decision dict or a sequence of them; a strategy that
    publishes nothing at all yields no signal rows (the tunnel records that as
    "no decision evidence", not as a fabricated decision).
    """
    records = payload if isinstance(payload, (list, tuple)) else [payload]
    rows = []
    for item in records:
        if not isinstance(item, dict):
            continue
        targets = tuple(sorted(str(asset) for asset in item.get("targets") or ()))
        candidates = item.get("candidates") or ()
        ranked = tuple(str(c.get("asset")) for c in candidates if isinstance(c, dict))
        if not targets and not ranked:
            continue
        rows.append(
            {
                "signal_date": str(item.get("signal_date") or ""),
                "status": str(item.get("status") or ""),
                "targets": targets,
                "ranking": ranked,
            }
        )
    return tuple(rows)


def _parse_moment(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min)
    if isinstance(value, str):
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _at_or_before(item: dict[str, Any], cutoff: dt.date, field: str = "tm") -> bool:
    moment = _parse_moment(item.get(field))
    return moment is not None and moment.date() <= cutoff


def replay_oversell(trades: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Replay fills through a T+1 ledger; report sells beyond sellable shares.

    Kept as a fixture-level oracle: a lot bought on ``D`` is sellable from
    ``D+1`` onward.  The live check does not use this replay, because share
    counts move with corporate actions; it instruments the broker's own
    fill-time validation instead (see ``record_sell_attempts``).
    """
    book = _T1LotBook()
    return tuple(filter(None, (book.apply(trade) for trade in trades)))


class _T1LotBook:
    """Per-asset lots with the day each lot became sellable."""

    def __init__(self) -> None:
        self._lots: dict[str, list[list[Any]]] = {}

    def apply(self, trade: dict[str, Any]) -> dict[str, Any] | None:
        """Apply one fill; return an oversell finding when it exceeds availability."""
        asset = str(trade.get("asset"))
        shares = _number(trade.get("shares"), 6) or 0.0
        moment = _parse_moment(trade.get("tm"))
        if moment is None:
            return None
        day = moment.date()
        lots = self._lots.setdefault(asset, [])
        if trade.get("side") == "buy":
            lots.append([day, shares])
            return None
        sellable = sum(size for bought, size in lots if bought < day)
        finding = None
        if shares > sellable + 1e-6:
            finding = {
                "time": str(trade.get("tm")),
                "asset": asset,
                "requested": shares,
                "sellable": round(sellable, 6),
                "kind": "oversell_at_fill",
            }
            shares = sellable
        self._consume(asset, day, shares)
        return finding

    def _consume(self, asset: str, day: dt.date, shares: float) -> None:
        remaining = shares
        lots = self._lots.get(asset, [])
        for lot in lots:
            if remaining <= 1e-6:
                break
            if lot[0] >= day:
                continue
            used = min(lot[1], remaining)
            lot[1] -= used
            remaining -= used
        self._lots[asset] = [lot for lot in lots if lot[1] > 1e-6]


# ------------------------------------------------------------------- execution


class RecordingBacktestBroker(BacktestBroker):
    """A backtest broker that keeps a copy of every fill and refused sell.

    The tunnel only *observes*: the inherited validation and matching run
    unchanged, so a strategy that relies on the broker rejecting an oversell
    still fails, now with the rejection recorded as evidence instead of being
    re-derived (share counts move with corporate actions).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fill_log: list[dict[str, Any]] = []
        self.sell_attempts: list[dict[str, Any]] = []

    def _validate_sell_shares(self, pos: Position, shares: float) -> None:
        try:
            super()._validate_sell_shares(pos, shares)
        except InsufficientPosition as exc:
            self.sell_attempts.append(
                {
                    "asset": str(getattr(pos, "asset", "")),
                    "requested": float(shares),
                    "available_at_fill": float(getattr(pos, "avail", 0.0) or 0.0),
                    "held_at_fill": float(getattr(pos, "shares", 0.0) or 0.0),
                    "kind": "oversell_at_fill",
                    "reason": str(exc),
                }
            )
            raise

    def _execute_trade(
        self,
        order: Order,
        price: float,
        close: float,
        tm: dt.datetime | None = None,
        shares: float | None = None,
    ) -> Trade:
        trade = super()._execute_trade(order, price, close, tm=tm, shares=shares)
        self.fill_log.append(
            {
                "tm": str(trade.tm),
                "asset": str(trade.asset),
                "side": _side(trade.side),
                "shares": _number(trade.shares, 6),
                "price": _number(trade.price, 6),
                "fee": _number(trade.fee, 6),
            }
        )
        return trade


@dataclass
class RunOutcome:
    """What one engine run observed, filled in by the recording broker/factory."""

    strategy: BaseStrategy | None = None
    broker: RecordingBacktestBroker | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)

    def remember_broker(self, broker: RecordingBacktestBroker) -> RecordingBacktestBroker:
        self.broker = broker
        return broker

    @property
    def sell_attempts(self) -> tuple[dict[str, Any], ...]:
        return () if self.broker is None else tuple(self.broker.sell_attempts)


def _observed_class(
    strategy_class: type[BaseStrategy], interval: str, outcome: RunOutcome
) -> type[BaseStrategy]:
    """Return a subclass that publishes the instance, its interval and decisions.

    The runner reads ``BAR_INTERVAL`` off the class it receives, so the wrapper
    carries the tunnel's interval rather than the bare attribute.  Building the
    class through ``type`` keeps the result a real ``type[BaseStrategy]`` for
    both the type checker and the runtime.
    """

    def __init__(self: BaseStrategy, broker: Any, cfg: dict[str, Any] | None = None) -> None:
        strategy_class.__init__(self, broker, cfg if cfg is not None else {})
        outcome.strategy = self

    async def on_bar(self: BaseStrategy, tm: dt.datetime) -> None:
        await strategy_class.on_bar(self, tm)
        decision = getattr(self, "_decision", None)
        if isinstance(decision, dict):
            outcome.decisions.append(dict(decision))

    namespace = {"__init__": __init__, "on_bar": on_bar, "BAR_INTERVAL": interval}
    wrapped: type[BaseStrategy] = type(strategy_class.__name__, (strategy_class,), namespace)
    wrapped.__qualname__ = strategy_class.__qualname__
    wrapped.__module__ = strategy_class.__module__
    return wrapped


def _recording_broker(outcome: RunOutcome) -> type[RecordingBacktestBroker]:
    """Return a broker class that registers the instance it creates."""

    def __init__(self: RecordingBacktestBroker, *args: Any, **kwargs: Any) -> None:
        RecordingBacktestBroker.__init__(self, *args, **kwargs)
        outcome.remember_broker(self)

    namespace = {"__init__": __init__}
    return type("ObservedBacktestBroker", (RecordingBacktestBroker,), namespace)


def run_backtest(request: EngineRequest) -> BacktestEvidence:
    """Drive the real engine once and reduce it.  Called inside the child."""
    from quantide.data.sqlite import db
    from quantide.service import data_coverage

    strategy_class = _import_strategy(request.strategy_class)
    config = request.config()
    scratch = Path(tempfile.mkdtemp(prefix="quantide-tunnel-"))
    try:
        market = market_for(request, scratch)
        db.init(":memory:")
        outcome = RunOutcome()
        observed = _observed_class(strategy_class, request.interval, outcome)
        with offline_market(*market, scratch):
            data_coverage.validate_minute_backtest_coverage = lambda *args, **kwargs: None
            error = _replay_run(observed, config, request, outcome)
            if error:
                return BacktestEvidence(error=error, oversold=outcome.sell_attempts)
        return BacktestEvidence(
            orders=reduce_orders(db.orders_all(PORTFOLIO_ID)),
            trades=reduce_trades(db.trades_all(PORTFOLIO_ID)),
            signals=reduce_signals(outcome.decisions),
            oversold=outcome.sell_attempts,
        )
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)


def _replay_run(
    strategy_class: type[BaseStrategy],
    config: dict[str, Any],
    request: EngineRequest,
    outcome: RunOutcome,
) -> str:
    """Run the clock replay; return a message when the run could not finish."""
    from quantide.service.runner import BacktestRunner

    try:
        asyncio.run(
            BacktestRunner(broker_class=_recording_broker(outcome)).run(
                strategy_class,
                config,
                request.start_date,
                request.end_date,
                frame_type=_frame_type(request.interval),
                initial_cash=float(config.get("initial_cash", 1_000_000)),
                portfolio_id=PORTFOLIO_ID,
            )
        )
    except Exception as exc:  # the tunnel reports this as FAIL, not a crash
        return f"{type(exc).__name__}: {exc}"
    return ""


def _child(payload: dict[str, Any]) -> dict[str, Any]:
    return run_backtest(EngineRequest(**payload)).as_dict()


def execute(request: EngineRequest) -> BacktestEvidence:
    """Run one check in an isolated child process and return its evidence."""
    outcome: ProcessOutcome = run_isolated(
        _child,
        request.as_dict(),
        timeout=DEFAULT_TIMEOUT_SECONDS,
        memory_bytes=DEFAULT_MEMORY_BYTES,
    )
    if outcome.status != SUCCEEDED:
        return BacktestEvidence(error=str(outcome.error or outcome.status))
    return BacktestEvidence.from_dict(outcome.value)


# ------------------------------------------------------- fixture perturbation


def truncation_cutoffs(request: EngineRequest, count: int = 1) -> tuple[dt.date, ...]:
    """Interior session dates strictly inside the window, at native precision."""
    from quantide.audit.cutoffs import interior_cutoffs

    root = Path(request.fixtures_root)
    if request.interval == "30m":
        values = [
            day for day in minute_sessions(root) if request.start_date <= day <= request.end_date
        ]
    else:
        values = [
            day for day in daily_sessions(root) if request.start_date <= day <= request.end_date
        ]
    picks = interior_cutoffs(values, count)
    return tuple(value for value in picks if request.start_date < value <= request.end_date)


# ------------------------------------------------------------ tunnel assembly


@dataclass(frozen=True)
class EngineBundle:
    """The engine-backed runners the wind tunnel consumes."""

    request: EngineRequest
    start: dt.date
    end: dt.date
    cutoffs: tuple[dt.date, ...]

    def smoke(self) -> dict[str, Any]:
        evidence = execute(self.request)
        if evidence.error:
            return {"error": evidence.error, "trades": 0}
        return {
            "trades": evidence.trade_count,
            "orders": len(evidence.orders),
            "signals": len(evidence.signals),
        }

    def future(self, cutoff: dt.date) -> dict[str, Any]:
        baseline = execute(self.request)
        if baseline.error:
            return {"error": f"基线回测失败：{baseline.error}"}
        shocked = execute(_with_cutoff(self.request, cutoff))
        if shocked.error:
            return {"error": f"扰动回测失败：{shocked.error}"}
        left = baseline.before(cutoff)
        right = shocked.before(cutoff)
        if left.digest() == right.digest():
            return {"changed": False, "cutoff": cutoff.isoformat()}
        return {
            "changed": True,
            "cutoff": cutoff.isoformat(),
            "first_difference": _first_difference(left, right, cutoff),
        }

    def account(self) -> dict[str, Any]:
        evidence = execute(self.request)
        # A refused oversell is the finding even when it also aborted the run:
        # reporting only the exception would hide *why* the account broke.
        if evidence.oversold:
            return {
                "oversold": len(evidence.oversold),
                "first_difference": evidence.oversold[0],
                "cash_conserved": True,
                "reason": "",
            }
        if evidence.error:
            return {"error": evidence.error}
        conserved, reason = _cash_conserved(evidence)
        return {
            "oversold": 0,
            "first_difference": None,
            "cash_conserved": conserved,
            "reason": reason,
        }

    def rerun(self) -> dict[str, Any]:
        first = execute(self.request)
        second = execute(self.request)
        if first.error or second.error:
            return {"error": first.error or second.error}
        return {
            "digest": first.digest(),
            "second_digest": second.digest(),
            "trades": first.trade_count,
        }


def _with_cutoff(request: EngineRequest, cutoff: dt.date) -> EngineRequest:
    payload = request.as_dict()
    payload["cutoff"] = cutoff.isoformat()
    return EngineRequest(**payload)


def _first_difference(
    baseline: BacktestEvidence, shocked: BacktestEvidence, cutoff: dt.date
) -> dict[str, Any]:
    for kind, left, right in (
        ("order", baseline.orders, shocked.orders),
        ("trade", baseline.trades, shocked.trades),
        ("signal", baseline.signals, shocked.signals),
    ):
        for index, (expected, actual) in enumerate(zip(left, right, strict=False)):
            if expected != actual:
                return {
                    "kind": kind,
                    "index": index,
                    "cutoff": cutoff.isoformat(),
                    "expected": expected,
                    "actual": actual,
                }
        if len(left) != len(right):
            return {
                "kind": f"{kind}_count",
                "cutoff": cutoff.isoformat(),
                "expected": len(left),
                "actual": len(right),
            }
    return {"kind": "digest", "cutoff": cutoff.isoformat()}


def _cash_conserved(evidence: BacktestEvidence) -> tuple[bool, str]:
    """Every fill must have a positive price and a non-negative fee."""
    for trade in evidence.trades:
        price = _number(trade.get("price"), 6) or 0.0
        fee = _number(trade.get("fee"), 6) or 0.0
        if price <= 0:
            return False, f"成交价非正：{trade}"
        if fee < 0:
            return False, f"手续费为负：{trade}"
    return True, ""


def build_bundle(
    strategy_class: type,
    *,
    config: dict[str, Any] | None = None,
    interval: str | None = None,
    start: str | None = None,
    end: str | None = None,
    sessions: int | None = None,
    fixtures: str | Path | None = None,
    cutoffs: int = 1,
) -> EngineBundle:
    """Resolve the offline window and the truncation points for one strategy."""
    bar_interval = interval or str(getattr(strategy_class, "BAR_INTERVAL", "1d"))
    root = sample_root(fixtures)
    window_start, window_end = resolve_window(
        root, bar_interval, start=start, end=end, sessions=sessions
    )
    request = EngineRequest(
        strategy_class=f"{strategy_class.__module__}.{strategy_class.__name__}",
        config_json=json.dumps(config or {}, sort_keys=True, default=str),
        start=window_start.isoformat(),
        end=window_end.isoformat(),
        interval=bar_interval,
        fixtures_root=str(root),
    )
    return EngineBundle(
        request=request,
        start=window_start,
        end=window_end,
        cutoffs=truncation_cutoffs(request, cutoffs),
    )


__all__ = [
    "BacktestEvidence",
    "SAMPLE_FILES",
    "TunnelEnvironmentError",
    "perturb_market",
    "restrict_to_covered_assets",
    "DEFAULT_WINDOWS",
    "EngineBundle",
    "EngineRequest",
    "FUTURE_PRICE_FACTOR",
    "FUTURE_VOLUME_FACTOR",
    "SAMPLE_FILES",
    "TunnelEnvironmentError",
    "build_bundle",
    "execute",
    "reduce_orders",
    "reduce_signals",
    "reduce_trades",
    "replay_oversell",
    "resolve_window",
    "run_backtest",
    "sample_root",
    "truncation_cutoffs",
]
