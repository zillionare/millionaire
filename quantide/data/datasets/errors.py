"""Classified provider errors shared by the CLI, wind tunnel and sync paths.

Every failure must be attributable: "no permission" must never look like
"no data", and an empty response must never look like ``PASS``.
"""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """Stable diagnostic codes surfaced as ``diagnostics[].code``."""

    NO_PERMISSION = "no_permission"
    INVALID_CREDENTIAL = "invalid_credential"
    RATE_LIMITED = "rate_limited"
    NETWORK_ERROR = "network_error"
    EMPTY_RESPONSE = "empty_response"
    SCHEMA_MISMATCH = "schema_mismatch"
    NOT_SUPPORTED = "not_supported"
    TIMEOUT = "timeout"
    BUDGET_EXCEEDED = "budget_exceeded"


class ProviderError(Exception):
    """Base class for classified provider failures."""

    code: ErrorCode = ErrorCode.NETWORK_ERROR

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class NotSupportedError(ProviderError):
    """The requested (dataset, market, interval) was never declared."""

    code = ErrorCode.NOT_SUPPORTED


class SchemaMismatchError(ProviderError):
    """A returned frame does not match the canonical dataset schema."""

    code = ErrorCode.SCHEMA_MISMATCH


class NoPermissionError(ProviderError):
    """The account lacks permission for this endpoint."""

    code = ErrorCode.NO_PERMISSION


class InvalidCredentialError(ProviderError):
    """The token is missing or rejected."""

    code = ErrorCode.INVALID_CREDENTIAL


class RateLimitedError(ProviderError):
    """The provider throttled the request."""

    code = ErrorCode.RATE_LIMITED


class NetworkError(ProviderError):
    """Transport failed before a response arrived."""

    code = ErrorCode.NETWORK_ERROR


class EmptyResponseError(ProviderError):
    """The provider answered but returned nothing where data was expected."""

    code = ErrorCode.EMPTY_RESPONSE


class ProviderTimeoutError(ProviderError):
    """The provider exceeded its execution budget."""

    code = ErrorCode.TIMEOUT


class BudgetExceededError(ProviderError):
    """The provider exceeded its memory or time budget."""

    code = ErrorCode.BUDGET_EXCEEDED


#: Codes that mean "not enough evidence", not "the provider is wrong".
INCONCLUSIVE_CODES: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.NO_PERMISSION,
        ErrorCode.INVALID_CREDENTIAL,
        ErrorCode.RATE_LIMITED,
        ErrorCode.NETWORK_ERROR,
        ErrorCode.EMPTY_RESPONSE,
        ErrorCode.BUDGET_EXCEEDED,
        ErrorCode.TIMEOUT,
    }
)


def classify(error: BaseException) -> ErrorCode:
    """Map an arbitrary exception onto a stable diagnostic code."""
    code = getattr(error, "code", None)
    if isinstance(code, ErrorCode):
        return code
    if isinstance(error, TimeoutError):
        return ErrorCode.TIMEOUT
    if isinstance(error, PermissionError):
        return ErrorCode.NO_PERMISSION
    if isinstance(error, ConnectionError):
        return ErrorCode.NETWORK_ERROR
    return ErrorCode.SCHEMA_MISMATCH
