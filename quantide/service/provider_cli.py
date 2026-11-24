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
from quantide.data.datasets.schema import ALL_DATASETS, DatasetId
from quantide.service.cli_exit import EXIT_CONTRACT, EXIT_FAIL, EXIT_INSUFFICIENT
from quantide.service.provider_service import (
    CheckOutcome,
    check_provider,
    enable,
    error_code_for,
    list_providers,
    register_provider,
)
from quantide.service.research_cli import envelope

#: The template declares a plain dict so the generated file stays dependency
#: free; discovery reads the same attribute names from a dataclass or dict.
_TEMPLATE = '''"""Millionaire dataset provider: {provider_id}.

Declare what you provide in DatasetCapability and implement ``read``. Return a
frame matching the canonical schema; use NULL plus a *_status column when a
value is unknown. Never write 0/1.0/False to mean "unknown".
"""

from __future__ import annotations

import polars as pl

from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    ProviderPlugin,
)
from quantide.data.datasets.schema import empty_frame


def read(request: DatasetRequest) -> pl.DataFrame:
    """Return canonical rows for one dataset request."""
    frame = empty_frame(request.dataset)
    # TODO: map your source into the canonical columns for request.dataset.
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="{provider_id}",
    display_name="{provider_id}",
    version="0.1.0",
    capabilities=(
{capabilities}
    ),
    read=read,
)
'''


def _capability_lines(datasets: list[str], markets: list[str]) -> str:
    lines = []
    for dataset in datasets:
        interval = ', interval="1d"' if dataset.startswith("bars:") else ""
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


def init_provider(args: Namespace) -> tuple[dict[str, Any], int]:
    """Write a provider template into the provider directory."""
    provider_id = str(args.provider_id)
    if not PROVIDER_ID_PATTERN.match(provider_id):
        raise ValueError("provider_id 必须匹配 ^[a-z][a-z0-9_]{2,63}$")
    datasets = _datasets(list(args.dataset or []))
    if not datasets:
        raise ValueError("至少指定一个 --dataset")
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
    """List providers with their live verdicts and skipped files."""
    data = list_providers(getattr(args, "dir", None))
    payload = envelope("provider.list", ok=True, status="OK", exit_code=0, data=data)
    return payload, 0


def check_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Run the data wind tunnel and emit the report envelope."""
    try:
        outcome = check_provider(args.provider, directory=getattr(args, "dir", None))
    except ProviderError as exc:
        return _provider_error("provider.check", exc)
    return _report_payload("provider.check", outcome), outcome.exit_code


def register_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Register a provider only when its current fingerprint is PASS."""
    try:
        outcome = register_provider(args.provider_id, directory=getattr(args, "dir", None))
    except ProviderError as exc:
        return _provider_error("provider.register", exc)
    payload = _report_payload("provider.register", outcome)
    payload["data"]["registered"] = outcome.exit_code == 0
    return payload, outcome.exit_code


def enable_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Enable a provider for one (dataset, market, interval) key."""
    try:
        key = enable(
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
    payload = envelope(
        "provider.enable",
        ok=True,
        status="OK",
        exit_code=0,
        data={"key": key, "provider_id": args.provider_id},
    )
    return payload, 0


def sync_command(args: Namespace) -> tuple[dict[str, Any], int]:
    """Sync a registered PASS provider into the local standard storage."""
    from quantide.service.provider_sync import SyncRefused, sync_provider

    try:
        plan = sync_provider(
            args.provider_id,
            start=getattr(args, "start", None),
            end=getattr(args, "end", None),
            datasets=list(getattr(args, "dataset", []) or []),
            markets=list(getattr(args, "market", []) or []),
            directory=getattr(args, "dir", None),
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
    diagnostics = [{"code": item["code"], "message": item["message"]} for item in plan.refused]
    data = plan.as_dict()
    payload = envelope(
        "provider.sync",
        ok=not plan.refused,
        status="OK" if not plan.refused else "PARTIAL",
        exit_code=0 if not plan.refused else EXIT_CONTRACT,
        data=data,
        diagnostics=diagnostics,
    )
    return payload, 0 if not plan.refused else EXIT_CONTRACT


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
