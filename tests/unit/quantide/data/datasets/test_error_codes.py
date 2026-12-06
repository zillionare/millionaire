"""The nine provider error classes map to fixed diagnostics and exit codes.

`AC-5226` fixes the mapping, and the contract is only useful if it is pinned:
a permission error must not look like "no data", an empty response must not
look like a pass, and the small-input timeout is a `FAIL` rather than
"not enough evidence".
"""

from __future__ import annotations

import pytest

from quantide.data.datasets.errors import (
    BudgetExceededError,
    EmptyResponseError,
    ErrorCode,
    InvalidCredentialError,
    NetworkError,
    NoPermissionError,
    NotSupportedError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitedError,
    SchemaMismatchError,
    classify,
)

#: code -> (wind-tunnel status, CLI exit code) for the non-timeout classes.
_EXPECTED = {
    ErrorCode.NO_PERMISSION: ("INCONCLUSIVE", 4),
    ErrorCode.INVALID_CREDENTIAL: ("INCONCLUSIVE", 4),
    ErrorCode.RATE_LIMITED: ("INCONCLUSIVE", 4),
    ErrorCode.NETWORK_ERROR: ("INCONCLUSIVE", 4),
    ErrorCode.EMPTY_RESPONSE: ("INCONCLUSIVE", 4),
    ErrorCode.BUDGET_EXCEEDED: ("INCONCLUSIVE", 4),
    ErrorCode.SCHEMA_MISMATCH: ("FAIL", 3),
    ErrorCode.NOT_SUPPORTED: ("INCONCLUSIVE", 2),
}

_INSTANCES = {
    ErrorCode.NO_PERMISSION: NoPermissionError("积分不足"),
    ErrorCode.INVALID_CREDENTIAL: InvalidCredentialError("token 无效"),
    ErrorCode.RATE_LIMITED: RateLimitedError("每分钟最多 200 次"),
    ErrorCode.NETWORK_ERROR: NetworkError("连接被重置"),
    ErrorCode.EMPTY_RESPONSE: EmptyResponseError("返回为空"),
    ErrorCode.BUDGET_EXCEEDED: BudgetExceededError("超出内存预算"),
    ErrorCode.SCHEMA_MISMATCH: SchemaMismatchError("列不匹配"),
    ErrorCode.NOT_SUPPORTED: NotSupportedError("未声明该数据集"),
}


def test_every_documented_code_is_classified_from_its_exception():
    assert set(_INSTANCES) | {ErrorCode.TIMEOUT} == set(ErrorCode)
    for expected, exc in _INSTANCES.items():
        assert classify(exc) is expected
    assert classify(ProviderTimeoutError("超时")) is ErrorCode.TIMEOUT


def test_builtin_exceptions_are_classified_too():
    assert classify(PermissionError("x")) is ErrorCode.NO_PERMISSION
    assert classify(ConnectionError("x")) is ErrorCode.NETWORK_ERROR
    assert classify(TimeoutError("x")) is ErrorCode.TIMEOUT
    assert classify(RuntimeError("x")) is ErrorCode.SCHEMA_MISMATCH


@pytest.mark.parametrize(("code", "expected"), sorted(_EXPECTED.items(), key=lambda kv: kv[0].value))
def test_wind_tunnel_status_and_exit_code_per_class(code, expected):
    from quantide.service.provider_cli import _provider_error

    status, exit_code = expected
    payload, got = _provider_error("provider.check", _INSTANCES[code])
    assert payload["diagnostics"][0]["code"] == code.value
    assert got == exit_code
    # `not_supported` is a declaration refusal, so its envelope status is ERROR
    # rather than a wind-tunnel verdict; the other classes keep the verdict name.
    assert payload["status"] == ("ERROR" if code is ErrorCode.NOT_SUPPORTED else status)


def test_no_permission_never_produces_an_empty_frame_pass():
    from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
    from quantide.data.datasets.samples import load_manifest
    from quantide.data.datasets.wind_tunnel import Status, compose_verdict, evaluate_provider

    def denied(request: DatasetRequest):
        raise NoPermissionError("积分不足")

    checks, _, _ = evaluate_provider(
        provider_id="probe",
        capability=DatasetCapability(dataset="st_status", markets=("SH",)),
        request=DatasetRequest(dataset="st_status"),
        read=denied,
        samples=load_manifest(),
        sample_frames={},
    )
    assert compose_verdict(checks) is Status.INCONCLUSIVE
    assert checks[0].details["code"] == "no_permission"


def test_empty_response_is_never_a_pass():
    from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
    from quantide.data.datasets.samples import load_manifest
    from quantide.data.datasets.schema import empty_frame
    from quantide.data.datasets.wind_tunnel import Status, compose_verdict, evaluate_provider

    checks, _, _ = evaluate_provider(
        provider_id="probe",
        capability=DatasetCapability(dataset="st_status", markets=("SH",)),
        request=DatasetRequest(dataset="st_status"),
        read=lambda request: empty_frame("st_status"),
        samples=load_manifest(),
        sample_frames={"st_status": empty_frame("st_status")},
    )
    assert compose_verdict(checks) is not Status.PASS


def test_credential_errors_are_masked_in_messages():
    from quantide.service.ai_assistant import redact_secrets

    exc = InvalidCredentialError("token sk-live-abcdef123456 被拒绝")
    assert "sk-live-abcdef123456" not in redact_secrets(str(exc), "sk-live-abcdef123456")


def test_provider_error_codes_are_stable_strings():
    assert {code.value for code in ErrorCode} == {
        "no_permission",
        "invalid_credential",
        "rate_limited",
        "network_error",
        "empty_response",
        "schema_mismatch",
        "not_supported",
        "timeout",
        "budget_exceeded",
    }
    assert isinstance(ProviderError("x").code, ErrorCode)
