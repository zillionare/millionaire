"""Data-source request budgets and error classification.

Quota support is deliberately optional.  A source without a native quota must
still expose a budget implementation so callers have one scheduling contract,
but the implementation should report ``UNKNOWN`` instead of pretending that
every failure is a quota exhaustion.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, cast


class DataSourceErrorKind(StrEnum):
    """Stable failure classes shared by backfill scheduling and alerting."""

    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMITED = "rate_limited"
    AUTH_ERROR = "auth_error"
    PERMISSION_DENIED = "permission_denied"
    TRANSIENT = "transient"
    INVALID_REQUEST = "invalid_request"
    EMPTY_DATA = "empty_data"
    UNKNOWN = "unknown"


#: Failures that will repeat for every remaining date in a batch.
BATCH_FATAL_KINDS = frozenset(
    {
        DataSourceErrorKind.AUTH_ERROR,
        DataSourceErrorKind.PERMISSION_DENIED,
        DataSourceErrorKind.QUOTA_EXHAUSTED,
    }
)

#: Stable, non-sensitive labels for user-facing summaries and logs.
SOURCE_ERROR_LABELS = {
    DataSourceErrorKind.RATE_LIMITED: "请求受限",
    DataSourceErrorKind.QUOTA_EXHAUSTED: "额度不足",
    DataSourceErrorKind.AUTH_ERROR: "密钥无效",
    DataSourceErrorKind.PERMISSION_DENIED: "权限不足",
    DataSourceErrorKind.TRANSIENT: "连接异常",
    DataSourceErrorKind.INVALID_REQUEST: "参数无效",
    DataSourceErrorKind.EMPTY_DATA: "返回空数据",
    DataSourceErrorKind.UNKNOWN: "未知错误",
}


class SourceErrorMessage(str):
    """Error text that retains its classification without re-parsing prose."""

    kind: DataSourceErrorKind

    def __new__(cls, text: str, kind: DataSourceErrorKind) -> SourceErrorMessage:
        message = super().__new__(cls, text)
        message.kind = kind
        return message


class SourceSyncError(RuntimeError):
    """Aggregate fetch failure carrying a classification for stop decisions."""

    def __init__(
        self,
        message: str,
        *,
        kind: DataSourceErrorKind,
        failures: tuple[tuple[DataSourceErrorKind, int], ...] = (),
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.failures = failures

    @property
    def needs_user_action(self) -> bool:
        return self.kind in BATCH_FATAL_KINDS


@dataclass(frozen=True)
class QuotaSnapshot:
    """A source-reported or locally estimated quota state."""

    source: str
    limit: int | None = None
    used: int | None = None
    remaining: int | None = None
    reset_at: datetime.datetime | None = None
    unit: str = "request"


class BudgetDecision(StrEnum):
    """Scheduler decision before issuing one request or batch."""

    ALLOW = "allow"
    DELAY = "delay"
    EXHAUSTED = "exhausted"
    UNKNOWN = "unknown"


class DataSourceBudget(Protocol):
    """Required scheduling interface for every historical data adapter."""

    source: str

    def snapshot(self) -> QuotaSnapshot | None:
        """Return native quota information when the source exposes it."""
        ...

    def acquire(self, cost: int = 1) -> BudgetDecision:
        """Reserve budget before a request; never refund a crashed reservation."""
        ...

    def observe(self, error: BaseException | None = None) -> None:
        """Update local accounting after a request completes."""
        ...

    def classify(self, error: BaseException | str) -> DataSourceErrorKind:
        """Map a source response to the shared error taxonomy."""
        ...


DAILY_TRIAL_KEYWORDS = (
    "每天最多",
    "每日最多",
    "今天最多",
    "今日最多",
    "本日最多",
    "每天只能",
    "每日只能",
    "试用次数",
    "试用",
    "per day",
    "daily limit",
    "daily quota",
    "daily trial",
    "daily cap",
)
_QUOTA_WORDS = (
    "额度不足",
    "额度已用尽",
    "quota exceeded",
    "quota exhausted",
    "daily limit",
    "daily quota",
    "daily trial",
    "daily cap",
    "per day",
    "今日调用次数",
    "超过每日",
    "每天最多",
    "每日最多",
    "今天最多",
    "今日最多",
    "本日最多",
    "每天只能",
    "每日只能",
    "试用次数",
    "次数已用完",
)
_RATE_WORDS = (
    "baostock 黑名单",
    "频率",
    "频次",
    "限流",
    "最多访问",
    "rate limit",
    "too many",
    "429",
)
_AUTH_WORDS = (
    "token不对",
    "token无效",
    "token 无效",
    "token失效",
    "token 失效",
    "token过期",
    "token 过期",
    "invalid token",
    "unauthorized",
)
#: HTTP 401 is an auth signal only as a status token.  A bare substring match
#: misreads stock codes such as ``600401.SH`` as authentication failures.
_HTTP_401_RE = re.compile(r"(?<![\d.])401(?![\d.])")
_HTTP_AUTH_CONTEXT = (
    "http",
    "status",
    "code",
    "error",
    "unauthor",
    "auth",
    "forbidden",
    "denied",
)
_PERMISSION_WORDS = (
    "权限",
    "积分",
    "permission",
    "not authorized",
    "无权",
    "forbidden",
)
_TRANSIENT_WORDS = (
    "timeout",
    "timed out",
    "超时",
    "connection",
    "连接失败",
    "network",
    "网络",
    "502",
    "503",
    "504",
    "temporarily",
    "不可用",
)
_EMPTY_WORDS = ("无数据", "没有数据", "no data", "empty", "返回空")

#: Structured HTTP statuses that are unambiguous without consulting provider text.
_HTTP_STATUS_KINDS = {
    401: DataSourceErrorKind.AUTH_ERROR,
    403: DataSourceErrorKind.PERMISSION_DENIED,
    429: DataSourceErrorKind.RATE_LIMITED,
}
#: Prose fallbacks in priority order; auth is handled separately and first.
_WORD_RULES = (
    (_QUOTA_WORDS, DataSourceErrorKind.QUOTA_EXHAUSTED),
    (_RATE_WORDS, DataSourceErrorKind.RATE_LIMITED),
    (_PERMISSION_WORDS, DataSourceErrorKind.PERMISSION_DENIED),
    (_TRANSIENT_WORDS, DataSourceErrorKind.TRANSIENT),
    (_EMPTY_WORDS, DataSourceErrorKind.EMPTY_DATA),
    (("invalid", "参数", "字段"), DataSourceErrorKind.INVALID_REQUEST),
)


def _http_status(error: object) -> int | None:
    """Read a structured HTTP status from a requests/httpx-style exception."""
    response = getattr(error, "response", None)
    for holder in (response, error):
        code = getattr(holder, "status_code", None)
        if code is None and holder is error:
            code = getattr(holder, "status", None)
        try:
            if code is not None:
                return int(code)
        except (TypeError, ValueError):
            continue
    return None


def _has_http_auth_status(text: str) -> bool:
    """Match an explicit HTTP 401/403 status token, never a stock code fragment."""
    for match in _HTTP_401_RE.finditer(text):
        window = text[max(0, match.start() - 24) : match.end() + 24]
        if any(word in window for word in _HTTP_AUTH_CONTEXT):
            return True
    return False


def _status_kind(status: int | None) -> DataSourceErrorKind | None:
    """Map an HTTP status to a stable kind; unknown statuses fall back to text."""
    if status is None:
        return None
    kind = _HTTP_STATUS_KINDS.get(status)
    if kind is not None:
        return kind
    if 500 <= status <= 599:
        return DataSourceErrorKind.TRANSIENT
    return None


def _text_kind(text: str) -> DataSourceErrorKind | None:
    """Match provider prose in a fixed priority so auth outranks quota/trial."""
    if any(word in text for word in _AUTH_WORDS) or _has_http_auth_status(text):
        return DataSourceErrorKind.AUTH_ERROR
    for words, kind in _WORD_RULES:
        if any(word in text for word in words):
            return kind
    return None


def classify_source_error(error: BaseException | str) -> DataSourceErrorKind:
    """Classify without turning unrelated failures into quota exhaustion."""
    if isinstance(error, (TimeoutError, ConnectionError)):
        return DataSourceErrorKind.TRANSIENT
    if isinstance(error, BaseException):
        kind = _status_kind(_http_status(error))
        if kind is not None:
            return kind
    text = str(error).casefold()
    return _text_kind(text) or DataSourceErrorKind.UNKNOWN


def source_error_kind(error: object) -> DataSourceErrorKind:
    """Read a structured kind, falling back to classification of foreign errors."""
    kind = getattr(error, "kind", None)
    if isinstance(kind, DataSourceErrorKind):
        return kind
    if isinstance(error, (BaseException, str)):
        return classify_source_error(error)
    return classify_source_error(str(error))


def primary_error_kind(kinds: list[DataSourceErrorKind]) -> DataSourceErrorKind:
    """Pick the most actionable kind so a summary never hides a hard failure."""
    for kind in (
        DataSourceErrorKind.AUTH_ERROR,
        DataSourceErrorKind.PERMISSION_DENIED,
        DataSourceErrorKind.QUOTA_EXHAUSTED,
        DataSourceErrorKind.RATE_LIMITED,
        DataSourceErrorKind.INVALID_REQUEST,
        DataSourceErrorKind.TRANSIENT,
        DataSourceErrorKind.UNKNOWN,
        DataSourceErrorKind.EMPTY_DATA,
    ):
        if kind in kinds:
            return kind
    return DataSourceErrorKind.UNKNOWN


def describe_source_error(label: str, error: BaseException | str) -> SourceErrorMessage:
    """Build a safe message: provider text is never copied into records or logs."""
    kind = classify_source_error(error)
    detail = SOURCE_ERROR_LABELS[kind]
    if kind is DataSourceErrorKind.UNKNOWN and isinstance(error, BaseException):
        detail = f"{detail}（{type(error).__name__}）"
    return SourceErrorMessage(f"{label}: {detail}", kind)


def raise_if_auth_exception(label: str, exc: BaseException) -> None:
    """Raise a redacted auth failure without chaining the provider exception.

    ``from None`` suppresses the implicit context so a provider message that
    embeds a token cannot resurface through a logged traceback.
    """
    if classify_source_error(exc) is DataSourceErrorKind.AUTH_ERROR:
        message = describe_source_error(label, exc)
        raise SourceSyncError(
            f"停牌状态查询中止（账户鉴权失败）：{message}",
            kind=DataSourceErrorKind.AUTH_ERROR,
        ) from None


def empty_source_message(label: str, identifier: object) -> SourceErrorMessage:
    """Record an empty response as data absence, not as a rate or auth failure."""
    return SourceErrorMessage(
        f"{label} 获取 {identifier} 数据为空",
        DataSourceErrorKind.EMPTY_DATA,
    )


def fatal_for_batch(error: BaseException | str) -> bool:
    """Whether continuing with the next date would repeat the same failure."""
    return source_error_kind(error) in BATCH_FATAL_KINDS


def retryable(kind: DataSourceErrorKind) -> bool:
    """Return whether the same gap should be retried automatically."""
    return kind in {
        DataSourceErrorKind.QUOTA_EXHAUSTED,
        DataSourceErrorKind.RATE_LIMITED,
        DataSourceErrorKind.TRANSIENT,
        DataSourceErrorKind.UNKNOWN,
    }


def budget_for_fetcher(fetcher: object) -> DataSourceBudget:
    """Read an adapter budget or fall back to an explicit unknown-quota policy."""
    factory = getattr(fetcher, "budget", None)
    if callable(factory):
        budget = cast(DataSourceBudget | None, factory())
        if budget is not None:
            return budget
    source = str(getattr(fetcher, "source_name", "") or "unknown")
    return NoQuotaBudget(source)


@dataclass
class NoQuotaBudget:
    """Default implementation for sources without a queryable quota."""

    source: str
    requests_seen: int = 0

    def snapshot(self) -> QuotaSnapshot | None:
        return None

    def acquire(self, cost: int = 1) -> BudgetDecision:
        self.requests_seen += max(0, int(cost))
        return BudgetDecision.UNKNOWN

    def observe(self, error: BaseException | None = None) -> None:
        _ = error

    def classify(self, error: BaseException | str) -> DataSourceErrorKind:
        return classify_source_error(error)


__all__ = [
    "BATCH_FATAL_KINDS",
    "SOURCE_ERROR_LABELS",
    "BudgetDecision",
    "DataSourceBudget",
    "DataSourceErrorKind",
    "NoQuotaBudget",
    "QuotaSnapshot",
    "SourceErrorMessage",
    "SourceSyncError",
    "budget_for_fetcher",
    "classify_source_error",
    "describe_source_error",
    "empty_source_message",
    "fatal_for_batch",
    "primary_error_kind",
    "raise_if_auth_exception",
    "retryable",
    "source_error_kind",
]
