"""Canonical dataset identifiers, schemas and missing-value semantics.

Every dataset in the minimum quant dataset has one canonical column layout.
Unknown values are represented by ``NULL``; readers must never substitute
``0``/``1.0``/``False`` for an unknown value.  The old ``*_status`` provenance
columns are not part of the minimum market dataset.

The module is the single source of truth for column names, dtypes and the
market-code mapping used by the data wind tunnel.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

import polars as pl

if TYPE_CHECKING:
    from quantide.data.datasets.ports import DatasetRequest

DatasetId = Literal[
    "calendar",
    "security_list",
    "bars:1d",
    "bars:30m",
    "st_status",
    "limit_price",
    "adj_factor",
    "security_history",
]

#: The five mandatory admission datasets: a provider that cannot deliver every
#: one of them is refused outright (no partial onboarding in this release).
REQUIRED_DATASETS: tuple[DatasetId, ...] = (
    "calendar",
    "security_list",
    "bars:1d",
    "adj_factor",
    "limit_price",
)
CORE_DATASETS: tuple[DatasetId, ...] = REQUIRED_DATASETS
#: Optional admission datasets: their interface methods are still mandatory,
#: but a source that does not provide them may return a typed empty frame and
#: declare the reason in ``ProviderPlugin.unavailable_reasons``.
OPTIONAL_DATASETS: tuple[DatasetId, ...] = ("bars:30m", "st_status")
#: ``security_history`` keeps its schema for existing built-in checks but is not
#: one of the seven admission interfaces and never blocks onboarding.
ALL_DATASETS: tuple[DatasetId, ...] = (*REQUIRED_DATASETS, *OPTIONAL_DATASETS, "security_history")

STATUS_OK = "ok"
STATUS_SUSPENDED = "suspended"
STATUS_NO_PERMISSION = "no_permission"
STATUS_UNPUBLISHED = "unpublished"
STATUS_NOT_APPLICABLE = "not_applicable"

STATUS_VALUES: frozenset[str] = frozenset(
    {STATUS_OK, STATUS_SUSPENDED, STATUS_NO_PERMISSION, STATUS_UNPUBLISHED, STATUS_NOT_APPLICABLE}
)

MARKET_TO_EXCHANGE: dict[str, str] = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}
EXCHANGE_TO_MARKET: dict[str, str] = {value: key for key, value in MARKET_TO_EXCHANGE.items()}

SHANGHAI_TZ = "Asia/Shanghai"
MINUTE_TIME_DTYPE = pl.Datetime("us", SHANGHAI_TZ)


@dataclass(frozen=True)
class DatasetSchema:
    """One dataset's canonical columns, primary key and value columns."""

    dataset: DatasetId
    columns: dict[str, pl.DataType | type[pl.DataType]]
    primary_key: tuple[str, ...]
    status_column: str | None = None
    value_columns: tuple[str, ...] = ()
    optional_columns: tuple[str, ...] = ()

    def empty(self) -> pl.DataFrame:
        """Return an empty frame carrying every standard column."""
        return pl.DataFrame(schema=dict(self.columns))

    def required_columns(self) -> tuple[str, ...]:
        return tuple(name for name in self.columns if name not in self.optional_columns)


def _schema(
    dataset: DatasetId,
    columns: dict[str, pl.DataType | type[pl.DataType]],
    primary_key: tuple[str, ...],
    *,
    status_column: str | None = None,
    value_columns: tuple[str, ...] = (),
    optional_columns: tuple[str, ...] = (),
) -> DatasetSchema:
    return DatasetSchema(
        dataset=dataset,
        columns=columns,
        primary_key=primary_key,
        status_column=status_column,
        value_columns=value_columns,
        optional_columns=optional_columns,
    )


CALENDAR_SCHEMA = _schema(
    "calendar",
    {
        "exchange": pl.Utf8,
        "date": pl.Date,
        "is_open": pl.Boolean,
        "prev_trade_date": pl.Date,
        "next_trade_date": pl.Date,
        "close_time": pl.Utf8,
        "is_early_close": pl.Boolean,
    },
    ("exchange", "date"),
    # Trade-day relationships are required; only early-close metadata is optional.
    optional_columns=("close_time", "is_early_close"),
)

SECURITY_LIST_SCHEMA = _schema(
    "security_list",
    {
        "asset": pl.Utf8,
        "exchange": pl.Utf8,
        "sec_type": pl.Utf8,
        "list_date": pl.Date,
        "delist_date": pl.Date,
        "list_status": pl.Utf8,
        "name": pl.Utf8,
        "pinyin": pl.Utf8,
    },
    ("asset",),
    optional_columns=("delist_date", "name", "pinyin"),
)

_OHLCV = {
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}

#: Pure unadjusted daily bars: OHLCVA only.  Adjustment factors, limit prices
#: and ST status are independent datasets; the storage layer joins them into
#: the fixed 12-column wide table at write time.
BARS_1D_SCHEMA = _schema(
    "bars:1d",
    {
        "date": pl.Date,
        "asset": pl.Utf8,
        **_OHLCV,
    },
    ("date", "asset"),
)

#: Physical fixed column set of every ``data/bars/daily`` partition (12 columns).
DAILY_STORAGE_SCHEMA: dict[str, pl.DataType | type[pl.DataType]] = {
    "date": pl.Date,
    "asset": pl.Utf8,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "adjust": pl.Float64,
    "is_st": pl.Boolean,
    "up_limit": pl.Float64,
    "down_limit": pl.Float64,
}

BARS_30M_SCHEMA = _schema(
    "bars:30m",
    {
        "date": MINUTE_TIME_DTYPE,
        "asset": pl.Utf8,
        **_OHLCV,
    },
    ("date", "asset"),
)

ST_STATUS_SCHEMA = _schema(
    "st_status",
    {
        "date": pl.Date,
        "asset": pl.Utf8,
        "is_st": pl.Boolean,
        "status": pl.Utf8,
        "reason": pl.Utf8,
        "effective_date": pl.Date,
    },
    ("date", "asset"),
    status_column="status",
    value_columns=("is_st",),
    optional_columns=("reason", "effective_date"),
)

LIMIT_PRICE_SCHEMA = _schema(
    "limit_price",
    {
        "date": pl.Date,
        "asset": pl.Utf8,
        "up_limit": pl.Float64,
        "down_limit": pl.Float64,
        "status": pl.Utf8,
        "limit_type": pl.Utf8,
        "source": pl.Utf8,
    },
    ("date", "asset"),
    status_column="status",
    value_columns=("up_limit", "down_limit"),
    optional_columns=("limit_type", "source"),
)

ADJ_FACTOR_SCHEMA = _schema(
    "adj_factor",
    {
        "date": pl.Date,
        "asset": pl.Utf8,
        "adjust": pl.Float64,
        "status": pl.Utf8,
        "factor_type": pl.Utf8,
        "anchor_date": pl.Date,
    },
    ("date", "asset"),
    status_column="status",
    value_columns=("adjust",),
    optional_columns=("factor_type", "anchor_date"),
)

SECURITY_HISTORY_SCHEMA = _schema(
    "security_history",
    {
        "asset": pl.Utf8,
        "valid_from": pl.Date,
        "valid_to": pl.Date,
        "name": pl.Utf8,
        "status": pl.Utf8,
        "ann_date": pl.Date,
        "change_reason": pl.Utf8,
        "successor": pl.Utf8,
    },
    ("asset", "valid_from"),
    optional_columns=("valid_to", "name", "ann_date", "change_reason", "successor"),
)

#: Dataset id -> the one independent method a provider must expose for it.
DATASET_METHODS: dict[DatasetId, str] = {
    "calendar": "read_calendar",
    "security_list": "read_security_list",
    "bars:1d": "read_bars_1d",
    "adj_factor": "read_adj_factor",
    "limit_price": "read_limit_price",
    "bars:30m": "read_bars_30m",
    "st_status": "read_st_status",
}


class CalendarProviderPort(Protocol):
    """Independent calendar dataset method."""

    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame: ...


class SecurityListProviderPort(Protocol):
    """Independent security master dataset method."""

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame: ...


class Bars1DProviderPort(Protocol):
    """Independent pure-OHLCVA daily bars method."""

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame: ...


class AdjustFactorProviderPort(Protocol):
    """Independent cumulative multiplicative adjustment factor method."""

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame: ...


class LimitPriceProviderPort(Protocol):
    """Independent authoritative limit price method."""

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame: ...


class Bars30MProviderPort(Protocol):
    """Independent 30-minute pure-OHLCVA bars method."""

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame: ...


class StStatusProviderPort(Protocol):
    """Independent PIT historical ST status method."""

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame: ...


class DatasetProviderInterface(
    CalendarProviderPort,
    SecurityListProviderPort,
    Bars1DProviderPort,
    AdjustFactorProviderPort,
    LimitPriceProviderPort,
    Bars30MProviderPort,
    StStatusProviderPort,
    Protocol,
):
    """The seven independent dataset methods every provider implements."""


def missing_provider_methods(provider: object) -> tuple[str, ...]:
    """Return the DATASET_METHODS names not exposed as callables on ``provider``."""
    return tuple(
        method
        for method in DATASET_METHODS.values()
        if not callable(getattr(provider, method, None))
    )


SCHEMAS: dict[DatasetId, DatasetSchema] = {
    schema.dataset: schema
    for schema in (
        CALENDAR_SCHEMA,
        SECURITY_LIST_SCHEMA,
        BARS_1D_SCHEMA,
        BARS_30M_SCHEMA,
        ST_STATUS_SCHEMA,
        LIMIT_PRICE_SCHEMA,
        ADJ_FACTOR_SCHEMA,
        SECURITY_HISTORY_SCHEMA,
    )
}


def schema_for(dataset: DatasetId) -> DatasetSchema:
    """Return the canonical schema, rejecting unknown dataset identifiers."""
    try:
        return SCHEMAS[dataset]
    except KeyError as exc:
        raise ValueError(f"unknown dataset id: {dataset}") from exc


def empty_frame(dataset: DatasetId) -> pl.DataFrame:
    """Return a typed empty frame so "no data" never means ``None``."""
    return schema_for(dataset).empty()


def normalize_market(market: str) -> str:
    """Return ``SH``/``SZ``/``BJ`` from either a market or exchange code."""
    text = str(market or "").strip().upper()
    if text in MARKET_TO_EXCHANGE:
        return text
    if text in EXCHANGE_TO_MARKET:
        return EXCHANGE_TO_MARKET[text]
    raise ValueError(f"unknown market or exchange code: {market}")


def exchange_for_market(market: str) -> str:
    """Return the calendar ``exchange`` value for a market code."""
    return MARKET_TO_EXCHANGE[normalize_market(market)]


def market_for_asset(asset: str) -> str:
    """Return the market code implied by a security's suffix."""
    suffix = str(asset or "").strip().upper().rsplit(".", 1)[-1]
    if suffix not in MARKET_TO_EXCHANGE:
        raise ValueError(f"asset has no recognised market suffix: {asset}")
    return suffix
