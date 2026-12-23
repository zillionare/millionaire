"""CLI handlers for the provider / sample command family.

Every handler returns ``(envelope_payload, exit_code)`` and shares its service
functions with the web data-source page.
"""

from __future__ import annotations

import textwrap
from argparse import Namespace
from pathlib import Path
from typing import Any, cast

from quantide.data.datasets.errors import ErrorCode, ProviderError, classify
from quantide.data.datasets.registry import PROVIDER_ID_PATTERN, provider_dir
from quantide.data.datasets.samples import SampleSetError, install_samples
from quantide.data.datasets.schema import ALL_DATASETS, REQUIRED_DATASETS, DatasetId
from quantide.service.cli_exit import EXIT_CONTRACT, EXIT_FAIL, EXIT_INSUFFICIENT
from quantide.service.provider_service import (
    CheckOutcome,
    check_provider,
    enable_with_consistency,
    error_code_for,
    register_provider,
)
from quantide.service.research_cli import envelope

#: The template declares a plain dict so the generated file stays dependency
#: free; discovery reads the same attribute names from a dataclass or dict.
_TEMPLATE = '''"""Millionaire dataset provider: {provider_id}.

Implement all seven independent dataset methods on one provider object.  One
dataset id maps to one method; optional datasets may return a typed empty frame
and declare the reason in ``unavailable_reasons`` only when the source truly
does not provide them.
"""

from __future__ import annotations

import polars as pl

from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    ProviderPlugin,
)
from quantide.data.datasets.schema import empty_frame


class SourceProvider:
    """Seven dataset methods; fill each body with your source mapping."""

    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("calendar")

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("security_list")

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("bars:1d")

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("adj_factor")

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("limit_price")

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("st_status")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="{provider_id}",
    display_name="{provider_id}",
    version="0.1.0",
    capabilities=(
{capabilities}
    ),
    provider=SourceProvider(),
    unavailable_reasons={{
        "bars:30m": "placeholder: source does not provide 30m bars",
        "st_status": "placeholder: source has no PIT ST status",
    }},
)
'''


def _capability_lines(datasets: list[str], markets: list[str]) -> str:
    lines = []
    for dataset in datasets:
        interval = (
            ', interval="30m"'
            if dataset == "bars:30m"
            else (', interval="1d"' if dataset == "bars:1d" else "")
        )
        lines.append(
            f'        DatasetCapability(dataset="{dataset}", markets={tuple(markets)!r}{interval}),'
        )
    return "\n".join(lines)


def _datasets(values: list[str]) -> list[DatasetId]:
    chosen: list[str] = []
    for value in values:
        for item in str(value).split(","):
            text = item.strip()
            if not text:
                continue
            if text not in ALL_DATASETS:
                raise ValueError(f"未知数据集：{text}")
            chosen.append(text)
    return cast(list[DatasetId], list(dict.fromkeys(chosen)))


def _optional_reason_lines(body: str, datasets: list[DatasetId]) -> str:
    declared = set(datasets)
    reasons: list[tuple[str, str]] = []
    if "bars:30m" not in declared:
        reasons.append(("bars:30m", "source does not provide 30m bars"))
    if "st_status" not in declared:
        reasons.append(("st_status", "source has no PIT ST status"))
    if not reasons:
        return body.replace(
            "    unavailable_reasons={\n"
            '        "bars:30m": "placeholder: source does not provide 30m bars",\n'
            '        "st_status": "placeholder: source has no PIT ST status",\n'
            "    },\n",
            "",
        )
    lines = "".join(f'        "{name}": "{reason}",\n' for name, reason in reasons)
    return body.replace(
        "    unavailable_reasons={\n"
        '        "bars:30m": "placeholder: source does not provide 30m bars",\n'
        '        "st_status": "placeholder: source has no PIT ST status",\n'
        "    },\n",
        f"    unavailable_reasons={{\n{lines}    }},\n",
    )


def init_provider(args: Namespace) -> tuple[dict[str, Any], int]:
    """Write a provider template into the provider directory."""
    provider_id = str(args.provider_id)
    if not PROVIDER_ID_PATTERN.match(provider_id):
        raise ValueError("provider_id 必须匹配 ^[a-z][a-z0-9_]{2,63}$")
    datasets = _datasets(list(args.dataset or []))
    if not datasets:
        raise ValueError("至少指定一个 --dataset")
    # The scaffold always covers the five required datasets; chosen optional
    # datasets are added on top, matching the admission contract.
    datasets = list(dict.fromkeys([*REQUIRED_DATASETS, *datasets]))
    markets = [item.strip().upper() for item in str(args.market).split(",") if item.strip()]
    directory = provider_dir(args.dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{provider_id}.py"
    if target.exists():
        raise ValueError(f"{target} 已存在")
    body = _TEMPLATE.format(
        provider_id=provider_id,
        capabilities=_capability_lines(list(datasets), markets),
    )
    body = _optional_reason_lines(body, datasets)
    target.write_text(textwrap.dedent(body), encoding="utf-8")
    payload = envelope(
        "provider.init",
        ok=True,
        status="OK",
        exit_code=0,
        data={"provider_id": provider_id, "path": str(target), "datasets": datasets},
    )
    return payload, 0


def list_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """List providers with live verdicts, discovered in a controlled child.

    Discovery imports provider modules, so the CLI parent must not do it. A
    child that times out, exceeds memory or dies is reported as a structured
    diagnostic instead of an empty listing that looks like "no providers".
    """
    from quantide.data.datasets.registry import ProviderRegistryError
    from quantide.service.provider_service import list_providers_isolated

    try:
        data = list_providers_isolated(getattr(args, "dir", None))
    except ProviderRegistryError as exc:
        payload = envelope(
            "provider.list",
            ok=False,
            status="ERROR",
            exit_code=EXIT_CONTRACT,
            diagnostics=[{"code": "INVALID_REQUEST", "message": str(exc)}],
        )
        return payload, EXIT_CONTRACT
    failed = [item for item in data.get("skipped") or [] if item.get("reason") == "DiscoveryFailed"]
    if failed:
        payload = envelope(
            "provider.list",
            ok=False,
            status="INCONCLUSIVE",
            exit_code=EXIT_INSUFFICIENT,
            data=data,
            diagnostics=[
                {
                    "code": "DISCOVERY_FAILED",
                    "message": item.get("detail") or "受控发现未完成",
                    "path": item.get("path"),
                }
                for item in failed
            ],
        )
        return payload, EXIT_INSUFFICIENT
    payload = envelope("provider.list", ok=True, status="OK", exit_code=0, data=data)
    return payload, 0


def check_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Run the data wind tunnel in a controlled child and emit the report."""
    from quantide.data.datasets.registry import ProviderRegistryError

    try:
        outcome = check_provider(
            args.provider,
            directory=getattr(args, "dir", None),
            isolated=True,
        )
    except (ProviderError, ProviderRegistryError) as exc:
        if isinstance(exc, ProviderRegistryError):
            payload = envelope(
                "provider.check",
                ok=False,
                status="ERROR",
                exit_code=EXIT_CONTRACT,
                diagnostics=[{"code": "INVALID_REQUEST", "message": str(exc)}],
            )
            return payload, EXIT_CONTRACT
        return _provider_error("provider.check", exc)
    return _report_payload("provider.check", outcome), outcome.exit_code


def register_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Register a provider only when its current fingerprint is PASS."""
    from quantide.data.datasets.registry import ProviderRegistryError

    try:
        outcome = register_provider(
            args.provider_id,
            directory=getattr(args, "dir", None),
            isolated=True,
        )
    except (ProviderError, ProviderRegistryError) as exc:
        if isinstance(exc, ProviderRegistryError):
            payload = envelope(
                "provider.register",
                ok=False,
                status="ERROR",
                exit_code=EXIT_CONTRACT,
                diagnostics=[{"code": "INVALID_REQUEST", "message": str(exc)}],
            )
            return payload, EXIT_CONTRACT
        return _provider_error("provider.register", exc)
    payload = _report_payload("provider.register", outcome)
    payload["data"]["registered"] = outcome.exit_code == 0
    return payload, outcome.exit_code


def enable_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Enable a provider for one (dataset, market, interval) key."""
    try:
        key, consistency = enable_with_consistency(
            args.provider_id,
            dataset=args.dataset,
            market=args.market,
            interval=args.interval,
        )
    except (ValueError, KeyError) as exc:
        payload = envelope(
            "provider.enable",
            ok=False,
            status="ERROR",
            exit_code=EXIT_CONTRACT,
            diagnostics=[{"code": "INVALID_REQUEST", "message": str(exc)}],
        )
        return payload, EXIT_CONTRACT
    data: dict[str, Any] = {"key": key, "provider_id": args.provider_id}
    if consistency is not None:
        data["consistency"] = consistency
    payload = envelope(
        "provider.enable",
        ok=True,
        status="OK",
        exit_code=0,
        data=data,
    )
    return payload, 0


_SYNC_FAILURES: dict[str, tuple[str, str]] = {
    "timeout": (
        "SYNC_TIMEOUT",
        "同步子进程超时，已终止；可能已写入部分合法切片，重跑为幂等覆盖，不会回滚整个数据集",
    ),
    "memory": (
        "SYNC_MEMORY",
        "同步子进程超出内存预算，已终止；可能已写入部分合法切片，重跑为幂等覆盖，不会回滚整个数据集",
    ),
    "cancelled": (
        "SYNC_CANCELLED",
        "同步子进程已取消；可能已写入部分合法切片，重跑为幂等覆盖，不会回滚整个数据集",
    ),
    "failed": (
        "SYNC_FAILED",
        "同步子进程异常退出，未产生完整写入结论；可能已写入部分合法切片，重跑为幂等覆盖，不会回滚整个数据集",
    ),
}


def _sync_failure_response(outcome: Any) -> tuple[dict[str, Any], int]:
    if outcome.plan is not None and outcome.status == "not_writable":
        payload = envelope(
            "provider.sync",
            ok=False,
            status="NOT_WRITABLE",
            exit_code=EXIT_CONTRACT,
            data=outcome.plan.as_dict(),
            diagnostics=[
                {
                    "code": "NOT_WRITABLE",
                    "message": outcome.error or "未写入本地存储：仅用于验证与转发（not_writable）",
                }
            ],
        )
        return payload, EXIT_CONTRACT
    if outcome.plan is not None and outcome.status in {"partial", "failed"}:
        is_partial = outcome.status == "partial"
        payload = envelope(
            "provider.sync",
            ok=False,
            status="PARTIAL" if is_partial else "FAILED",
            exit_code=EXIT_INSUFFICIENT,
            data=outcome.plan.as_dict(),
            diagnostics=[
                {
                    "code": "SYNC_PARTIAL" if is_partial else "SYNC_FAILED",
                    "message": outcome.error,
                }
            ],
        )
        return payload, EXIT_INSUFFICIENT
    code, message = _SYNC_FAILURES.get(
        outcome.status,
        ("SYNC_FAILED", "受控同步子进程未完成，未产生写入结论"),
    )
    if outcome.error:
        message = f"{message}：{outcome.error}"
    payload = envelope(
        "provider.sync",
        ok=False,
        status="INCONCLUSIVE",
        exit_code=EXIT_INSUFFICIENT,
        diagnostics=[{"code": code, "message": message}],
    )
    return payload, EXIT_INSUFFICIENT


def _sync_success_response(plan: Any) -> tuple[dict[str, Any], int]:
    diagnostics = [{"code": item["code"], "message": item["message"]} for item in plan.refused]
    not_writable = any("not_writable" in result.skipped for result in plan.results)
    if not_writable:
        diagnostics.append(
            {
                "code": "NOT_WRITABLE",
                "message": "部分数据集不支持写入，仅用于验证与转发（not_writable）",
            }
        )
    has_refusals = bool(plan.refused)
    has_failures = bool(plan.failed_slices)
    has_problem = not_writable or has_refusals or has_failures
    # Refused ownership/contract requests are invocation errors.  A provider
    # slice that failed after execution started is evidence-incomplete and must
    # stay on the resource/data exit code, even when another slice was written.
    exit_code = (
        EXIT_CONTRACT
        if (not_writable or has_refusals)
        else EXIT_INSUFFICIENT
        if has_failures
        else 0
    )
    payload = envelope(
        "provider.sync",
        ok=not has_problem,
        status="PARTIAL" if has_problem else "OK",
        exit_code=exit_code,
        data=plan.as_dict(),
        diagnostics=diagnostics,
    )
    return payload, exit_code


def sync_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Sync a registered PASS provider in a controlled child process."""
    from quantide.config.paths import normalize_data_home
    from quantide.data.datasets.registry import ProviderRegistryError
    from quantide.service.provider_sync import SyncRefused, sync_provider_isolated

    try:
        outcome = sync_provider_isolated(
            args.provider_id,
            start=getattr(args, "start", None),
            end=getattr(args, "end", None),
            datasets=list(getattr(args, "dataset", []) or []),
            markets=list(getattr(args, "market", []) or []),
            directory=getattr(args, "dir", None),
            # The same resolution the storage writer would apply, made absolute
            # here so the child cannot drift to a different home.
            data_home=normalize_data_home(None),
        )
    except SyncRefused as exc:
        payload = envelope(
            "provider.sync",
            ok=False,
            status="INCONCLUSIVE",
            exit_code=EXIT_INSUFFICIENT,
            diagnostics=[{"code": "SYNC_REFUSED", "message": str(exc)}],
        )
        return payload, EXIT_INSUFFICIENT
    except ProviderRegistryError as exc:
        payload = envelope(
            "provider.sync",
            ok=False,
            status="ERROR",
            exit_code=EXIT_CONTRACT,
            diagnostics=[{"code": "INVALID_REQUEST", "message": str(exc)}],
        )
        return payload, EXIT_CONTRACT
    if not outcome.ok or outcome.plan is None:
        return _sync_failure_response(outcome)
    return _sync_success_response(outcome.plan)


def sample_install_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Install the verified sample set into the app config directory."""
    try:
        data = install_samples(force=bool(args.force))
    except SampleSetError as exc:
        payload = envelope(
            "sample.install",
            ok=False,
            status="ERROR",
            exit_code=EXIT_CONTRACT,
            diagnostics=[{"code": "SAMPLE_INVALID", "message": str(exc)}],
        )
        return payload, EXIT_CONTRACT
    payload = envelope("sample.install", ok=True, status="OK", exit_code=0, data=data)
    return payload, 0


def _report_payload(command: str, outcome: CheckOutcome) -> dict[str, Any]:
    report = outcome.report
    diagnostics: list[dict[str, Any]] = []
    if report.first_difference is not None:
        diagnostics.append(
            {
                "code": "SAMPLE_MISMATCH",
                "message": "样本比对存在差异",
                "first_difference": report.first_difference.as_dict(),
            }
        )
    failed = [check for check in report.checks if check.status.value == "FAIL"]
    for check in failed:
        diagnostics.append(
            {
                "code": "WIND_TUNNEL_FAIL",
                "message": f"{check.check_id} ({check.dataset}): {check.message}",
            }
        )
    payload = envelope(
        command,
        ok=outcome.exit_code == 0,
        status=report.status.value,
        exit_code=outcome.exit_code,
        fingerprints={
            "source_hash": "",
            "sample_version": report.sample_version,
            "checker_version": report.checker_version,
            "provider_fingerprint": report.fingerprint,
        },
        data={
            "provider_id": report.provider_id,
            "run_id": report.run_id,
            "coverage": report.coverage.as_dict(),
            "checks": [check.as_dict() for check in report.checks],
        },
        diagnostics=diagnostics,
    )
    return payload


def _provider_error(command: str, exc: ProviderError) -> tuple[dict[str, Any], int]:
    """Map one classified provider error onto its documented exit code.

    ``not_supported`` is a declaration-layer refusal (2) and ``schema_mismatch``
    is the provider returning the wrong table, which is a FAIL (3); every other
    class means "not enough evidence" (4).
    """
    code = classify(exc)
    if code is ErrorCode.NOT_SUPPORTED:
        exit_code = EXIT_CONTRACT
    elif code is ErrorCode.SCHEMA_MISMATCH:
        exit_code = EXIT_FAIL
    else:
        exit_code = EXIT_INSUFFICIENT
    status = {
        EXIT_CONTRACT: "ERROR",
        EXIT_FAIL: "FAIL",
        EXIT_INSUFFICIENT: "INCONCLUSIVE",
    }[exit_code]
    payload = envelope(
        command,
        ok=False,
        status=status,
        exit_code=exit_code,
        diagnostics=[{"code": error_code_for(exc), "message": str(exc)}],
    )
    return payload, exit_code


def sample_target_dir() -> Path:
    """Expose the install target for diagnostics."""
    from quantide.data.datasets.samples import installed_sample_dir

    return installed_sample_dir()
