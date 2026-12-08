"""Run the installed Millionaire web application."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from typing import Any, cast

import uvicorn

from quantide.service.cli_envelope import envelope, envelope_json


def _truthy(value: str | None) -> bool:
    """Return whether an environment flag is enabled."""
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _open_browser(url: str) -> None:
    """Open the local app after the server has had time to bind."""
    time.sleep(1.0)
    webbrowser.open(url)


def _run_web(args: argparse.Namespace) -> int:
    from quantide.config.server_address import effective_address, publish_port

    host, port = effective_address(args.host, args.port)
    publish_port(port)
    if args.open_browser:
        threading.Thread(
            target=_open_browser, args=(f"http://127.0.0.1:{port}",), daemon=True
        ).start()
    uvicorn.run("quantide.app:app", host=host, port=port, reload=args.reload)
    return 0


def _add_data_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    data = commands.add_parser("data", help="inspect the active market data")
    data_commands = data.add_subparsers(dest="data_command")
    status = data_commands.add_parser("status", help="show data coverage and schema")
    status.add_argument("--json", action="store_true")


def _add_factor_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    factor = commands.add_parser("factor", help="list, create, check and study factors")
    factor_commands = factor.add_subparsers(dest="factor_command")
    factor_list = factor_commands.add_parser("list", help="list discovered factors")
    factor_list.add_argument("--json", action="store_true")
    factor_init = factor_commands.add_parser("init", help="create a factor plugin template")
    factor_init.add_argument("factor_id")
    factor_init.add_argument("--group", default="自定义因子")
    factor_init.add_argument("--dir")
    factor_init.add_argument("--json", action="store_true")
    factor_check = factor_commands.add_parser("check", help="run the factor wind tunnel")
    factor_check.add_argument("target", metavar="PATH_OR_FACTOR_ID")
    factor_check.add_argument("--cutoff", action="append", default=[], metavar="YYYY-MM-DD")
    factor_check.add_argument("--start", metavar="YYYY-MM-DD")
    factor_check.add_argument("--end", metavar="YYYY-MM-DD")
    factor_check.add_argument("--json", action="store_true")
    factor_study = factor_commands.add_parser("study", help="run factor IC research")
    factor_study.add_argument("factor_id")
    factor_study.add_argument("--start", required=True, metavar="YYYY-MM-DD")
    factor_study.add_argument("--end", required=True, metavar="YYYY-MM-DD")
    factor_study.add_argument("--holdings", default="1,3,5")
    factor_study.add_argument("--price", choices=["open", "close"], default="open")
    factor_study.add_argument("--json", action="store_true")


def _add_preset_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    preset = commands.add_parser("preset", help="manage factor presets")
    preset_commands = preset.add_subparsers(dest="preset_command")
    preset_list = preset_commands.add_parser("list", help="list saved presets")
    preset_list.add_argument("--json", action="store_true")
    preset_save = preset_commands.add_parser("save", help="validate and save a preset")
    preset_save.add_argument("--id", required=True, dest="preset_id")
    preset_save.add_argument("--name", required=True)
    preset_save.add_argument("--features", required=True)
    preset_save.add_argument(
        "--label-kind", choices=["raw_return", "excess_mean", "cs_rank"], default="raw_return"
    )
    preset_save.add_argument("--params", default="{}")
    preset_save.add_argument("--json", action="store_true")


def _add_backtest_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    backtest = commands.add_parser("backtest", help="run research backtests")
    backtest_commands = backtest.add_subparsers(dest="backtest_command")
    backtest_run = backtest_commands.add_parser("run", help="run one strategy backtest")
    backtest_run.add_argument("--strategy", required=True)
    source = backtest_run.add_mutually_exclusive_group()
    source.add_argument("--preset")
    source.add_argument("--params")
    backtest_run.add_argument("--start", required=True, metavar="YYYY-MM-DD")
    backtest_run.add_argument("--end", required=True, metavar="YYYY-MM-DD")
    backtest_run.add_argument("--ablation-vs", metavar="BASELINE_PRESET_ID")
    backtest_run.add_argument(
        "--remove-source-interval",
        default="",
        metavar="INTERVAL",
        help="AC-6004: strict ablation removing every factor of this source interval",
    )
    backtest_run.add_argument(
        "--expected-snapshot",
        default="",
        metavar="DIGEST",
        help="require the signed market snapshot to equal this content digest",
    )
    backtest_run.add_argument("--initial-cash", type=float, default=1_000_000.0)
    backtest_run.add_argument("--benchmark", default="", metavar="CODE")
    backtest_run.add_argument("--json", action="store_true")


def _add_risk_extension_parsers(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    risk = commands.add_parser(
        "risk-extension", help="enable a persistent user risk-program extension"
    )
    risk.add_argument("action", choices=["enable", "disable", "status"])
    risk.add_argument("--copy-example", action="store_true")
    risk.add_argument("--json", action="store_true")


def _add_provider_parsers(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    sample = commands.add_parser("sample", help="install the provider acceptance sample set")
    sample_commands = sample.add_subparsers(dest="sample_command")
    sample_install = sample_commands.add_parser("install", help="verify and install the samples")
    sample_install.add_argument("--force", action="store_true")
    sample_install.add_argument("--json", action="store_true")

    provider = commands.add_parser("provider", help="manage dataset providers")
    provider_commands = provider.add_subparsers(dest="provider_command")
    listing = provider_commands.add_parser("list", help="list providers and their verdicts")
    listing.add_argument("--dir")
    listing.add_argument("--json", action="store_true")
    init = provider_commands.add_parser("init", help="create a provider template")
    init.add_argument("provider_id")
    init.add_argument("--dataset", action="append", default=[], metavar="DATASET")
    init.add_argument("--market", default="SH,SZ")
    init.add_argument("--dir")
    init.add_argument("--json", action="store_true")
    check = provider_commands.add_parser("check", help="run the data wind tunnel")
    check.add_argument("provider", metavar="PROVIDER_ID_OR_PATH")
    check.add_argument("--dir")
    check.add_argument("--json", action="store_true")
    register = provider_commands.add_parser("register", help="register a PASS provider")
    register.add_argument("provider_id")
    register.add_argument("--dir")
    register.add_argument("--json", action="store_true")
    enable = provider_commands.add_parser("enable", help="enable a provider for one key")
    enable.add_argument("provider_id")
    enable.add_argument("--dataset", required=True)
    enable.add_argument("--market", required=True)
    enable.add_argument("--interval", default=None)
    enable.add_argument("--json", action="store_true")
    sync = provider_commands.add_parser("sync", help="write provider data into local storage")
    sync.add_argument("provider_id")
    sync.add_argument("--start", metavar="YYYY-MM-DD")
    sync.add_argument("--end", metavar="YYYY-MM-DD")
    sync.add_argument("--dataset", action="append", default=[], metavar="DATASET")
    sync.add_argument("--market", action="append", default=[], metavar="MARKET")
    sync.add_argument("--dir")
    sync.add_argument("--json", action="store_true")


def _add_strategy_parsers(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    strategy = commands.add_parser("strategy", help="create, check and list strategies")
    strategy_commands = strategy.add_subparsers(dest="strategy_command")
    listing = strategy_commands.add_parser("list", help="list strategies and badges")
    listing.add_argument("--json", action="store_true")
    init = strategy_commands.add_parser("init", help="create a strategy from a template")
    init.add_argument("strategy_id")
    init.add_argument("--template", required=True)
    init.add_argument("--dir")
    init.add_argument("--json", action="store_true")
    check = strategy_commands.add_parser("check", help="run the strategy wind tunnel")
    check.add_argument("strategy", nargs="?")
    check.add_argument("--backtest", help="re-check one completed backtest by portfolio_id")
    check.add_argument("--preset")
    check.add_argument("--start", metavar="YYYY-MM-DD")
    check.add_argument("--end", metavar="YYYY-MM-DD")
    check.add_argument("--json", action="store_true")
    qualify = strategy_commands.add_parser(
        "qualify", help="report one strategy implementation's qualification"
    )
    qualify.add_argument("strategy")
    qualify.add_argument("--preset")
    qualify.add_argument("--json", action="store_true")


def _add_research_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    _add_data_parsers(commands)
    _add_factor_parsers(commands)
    _add_preset_parsers(commands)
    _add_backtest_parsers(commands)
    _add_risk_extension_parsers(commands)
    _add_provider_parsers(commands)
    _add_strategy_parsers(commands)


def _add_upgrade_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    doctor = commands.add_parser("doctor", help="run read-only application and storage checks")
    doctor.add_argument("--json", action="store_true")
    migrate = commands.add_parser(
        "migrate", help="inspect versioned storage migrations (read-only)"
    )
    migrate_commands = migrate.add_subparsers(dest="migrate_command")
    check = migrate_commands.add_parser("check", help="report pending migrations without writing")
    check.add_argument("--json", action="store_true")
    apply = migrate_commands.add_parser(
        "apply",
        help="report apply readiness; writes stay refused until verified backups are wired",
    )
    apply.add_argument("--backup-dir", metavar="PATH")
    apply.add_argument("--json", action="store_true")
    backup = commands.add_parser(
        "backup",
        help="create and verify a candidate profile bundle (default scope only)",
    )
    backup.add_argument("--output", metavar="PATH")
    backup.add_argument("--json", action="store_true")
    backup.add_argument(
        "--include-data",
        dest="include_data",
        action="store_true",
        help="unsupported: full market data is not implemented and is refused",
    )
    backup_commands = backup.add_subparsers(dest="backup_command")
    verify = backup_commands.add_parser(
        "verify", help="re-verify an existing candidate bundle read-only"
    )
    verify.add_argument("--bundle", metavar="PATH")
    verify.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    activity = backup_commands.add_parser(
        "activity", help="report whether the explicit profile is stopped (read-only)"
    )
    activity.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    restore = commands.add_parser(
        "restore",
        help="restore a verified candidate bundle into a new empty directory",
    )
    restore.add_argument("--bundle", metavar="PATH")
    restore.add_argument("--target", metavar="PATH")
    restore.add_argument("--json", action="store_true")
    skill = commands.add_parser(
        "skill", help="export the official Agent skill to an Agent directory"
    )
    skill_commands = skill.add_subparsers(dest="skill_command")
    install = skill_commands.add_parser(
        "install", help="copy the official skill into an Agent skill root"
    )
    install.add_argument("--target", metavar="PATH")
    install.add_argument("--json", action="store_true")


def _params_json(value: str | None) -> dict[str, Any]:
    if value is None:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise ValueError("--params 必须是合法 JSON 对象") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--params 必须是 JSON 对象")
    return parsed


def _date(value: str | None, *, default: dt.date | None = None) -> dt.date | None:
    if value is None:
        return default
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"非法日期: {value}") from exc


def _holdings(value: str) -> list[int]:
    try:
        holdings = [int(item) for item in value.split(",") if item.strip()]
    except ValueError as exc:
        raise ValueError("--holdings 必须是逗号分隔的整数") from exc
    if not holdings:
        raise ValueError("--holdings 不能为空")
    return holdings


def _emit_risk_extension(payload: dict[str, Any], data: dict[str, Any]) -> None:
    if not payload.get("ok"):
        diagnostics = payload.get("diagnostics") or [{}]
        print(f"{payload.get('status')}: {diagnostics[0].get('message')}")
        return
    print(f"Risk extension: {'enabled' if data.get('enabled') else 'disabled'}")
    print(f"Extension: {data.get('extension_path')}")
    print(f"State: {data.get('state_path')}")
    if data.get("copied_example"):
        print("Copied the teaching example.")
    if data.get("restart_required"):
        print("Restart the background service to apply this change.")


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(envelope_json(payload, ensure_ascii=True))
        return
    data = payload.get("data") or {}
    if str(payload.get("command", "")).startswith("risk-extension."):
        _emit_risk_extension(payload, data)
        return
    if payload.get("status") in {"PASS", "FAIL", "INCONCLUSIVE"}:
        print(f"{payload.get('status')}  {data.get('factor_id') or ''}".rstrip())
        for item in payload.get("diagnostics") or []:
            print(f"- {item.get('code')}: {item.get('message')}")
        return
    print(envelope_json(payload))


def _command_name(args: argparse.Namespace) -> str:
    if args.command == "data":
        return f"data.{args.data_command}"
    if args.command == "preset":
        return f"preset.{args.preset_command}"
    if args.command == "backtest":
        return f"backtest.{args.backtest_command}"
    if args.command == "risk-extension":
        return f"risk-extension.{args.action}"
    if args.command == "sample":
        return f"sample.{args.sample_command}"
    if args.command == "provider":
        return f"provider.{args.provider_command}"
    if args.command == "strategy":
        return f"strategy.{args.strategy_command}"
    return f"factor.{args.factor_command}"


def _data_status_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import data_status

    return (
        envelope(
            "data.status",
            ok=True,
            status="OK",
            exit_code=0,
            data=data_status(),
        ),
        0,
    )


def _factor_list_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import list_factors

    return envelope("factor.list", ok=True, status="OK", exit_code=0, data=list_factors()), 0


def _factor_init_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import init_factor

    data = init_factor(args.factor_id, group=args.group, directory=args.dir)
    return envelope("factor.init", ok=True, status="OK", exit_code=0, data=data), 0


def _factor_check_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import check_factor

    cutoffs = [value for value in map(_date, args.cutoff) if value is not None]
    return check_factor(
        args.target,
        cutoffs=cutoffs or None,
        start=_date(args.start),
        end=_date(args.end),
    )


def _factor_study_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import run_study

    return run_study(
        args.factor_id,
        start=_date(args.start) or dt.date.today(),
        end=_date(args.end) or dt.date.today(),
        holdings=_holdings(args.holdings),
        price_field=args.price,
    )


def _preset_list_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import preset_list_payload

    return envelope("preset.list", ok=True, status="OK", exit_code=0, data=preset_list_payload()), 0


def _preset_save_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import preset_save_payload

    features = [item.strip() for item in args.features.split(",") if item.strip()]
    data = preset_save_payload(
        args.preset_id,
        args.name,
        features,
        label_kind=args.label_kind,
        params=_params_json(args.params),
    )
    return envelope("preset.save", ok=True, status="OK", exit_code=0, data=data), 0


def _risk_extension_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.providers.risk_extensions import (
        configure_risk_extension,
        risk_extension_status,
    )

    data = (
        risk_extension_status()
        if args.action == "status"
        else configure_risk_extension(args.action == "enable", copy_example=bool(args.copy_example))
    )
    return (
        envelope(
            f"risk-extension.{args.action}",
            ok=True,
            status="OK",
            exit_code=0,
            data=data,
        ),
        0,
    )


def _backtest_run_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.research_cli import backtest_run_payload

    start = _date(args.start)
    end = _date(args.end)
    if start is None or end is None:
        raise ValueError("--start 与 --end 必须是有效日期")
    data = backtest_run_payload(
        args.strategy,
        start=start,
        end=end,
        preset_id=args.preset,
        params=_params_json(args.params),
        ablation_vs=args.ablation_vs,
        remove_source_interval=args.remove_source_interval,
        expected_snapshot=args.expected_snapshot,
        initial_cash=args.initial_cash,
        benchmark=args.benchmark,
    )
    return envelope("backtest.run", ok=True, status="OK", exit_code=0, data=data), 0


def _doctor_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.upgrade_cli import doctor_payload

    return doctor_payload()


def _migrate_check_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.upgrade_cli import migrate_check_payload

    return migrate_check_payload()


def _migrate_apply_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.upgrade_cli import migrate_apply_payload

    return migrate_apply_payload(backup_dir=getattr(args, "backup_dir", None))


def _skill_install_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.skill_cli import install_skill

    return install_skill(getattr(args, "target", None))


def _backup_create_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.backup_cli import backup_create

    return backup_create(args)


def _backup_verify_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.backup_cli import backup_verify

    return backup_verify(args)


def _backup_activity_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.backup_cli import activity_payload

    return activity_payload(args)


def _restore_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from quantide.service.restore_cli import restore_bundle

    return restore_bundle(args)


_COMMANDS = {
    ("data", "status"): _data_status_command,
    ("factor", "list"): _factor_list_command,
    ("factor", "init"): _factor_init_command,
    ("factor", "check"): _factor_check_command,
    ("factor", "study"): _factor_study_command,
    ("preset", "list"): _preset_list_command,
    ("preset", "save"): _preset_save_command,
    ("backtest", "run"): _backtest_run_command,
    ("risk-extension", "enable"): _risk_extension_command,
    ("risk-extension", "disable"): _risk_extension_command,
    ("risk-extension", "status"): _risk_extension_command,
    ("doctor", ""): _doctor_command,
    ("migrate", "check"): _migrate_check_command,
    ("migrate", "apply"): _migrate_apply_command,
    ("backup", ""): _backup_create_command,
    ("backup", "verify"): _backup_verify_command,
    ("backup", "activity"): _backup_activity_command,
    ("restore", ""): _restore_command,
    ("skill", "install"): _skill_install_command,
}


def _provider_handler(
    name: str,
) -> Callable[[argparse.Namespace], tuple[dict[str, Any], int]]:
    from quantide.service import provider_cli, strategy_cli

    module = strategy_cli if hasattr(strategy_cli, name) else provider_cli
    handler = getattr(module, name)
    return cast(Callable[[argparse.Namespace], tuple[dict[str, Any], int]], handler)


_STRATEGY_COMMANDS = {
    ("strategy", "list"): "list_strategies",
    ("strategy", "init"): "init_strategy",
    ("strategy", "check"): "check_strategy",
    ("strategy", "qualify"): "qualify_strategy",
}

_PROVIDER_COMMANDS = {
    ("sample", "install"): "sample_install_command",
    ("provider", "list"): "list_command",
    ("provider", "init"): "init_provider",
    ("provider", "check"): "check_command",
    ("provider", "register"): "register_command",
    ("provider", "enable"): "enable_command",
    ("provider", "sync"): "sync_command",
}


def _error_payload(command: str, exc: Exception) -> tuple[dict[str, Any], int]:
    message = str(exc)
    declared_code = str(getattr(exc, "cli_diagnostic_code", "") or "")
    insufficient = declared_code == "INSUFFICIENT_DATA" or (
        isinstance(exc, ValueError)
        and any(marker in message for marker in ("没有可用行情", "日线为空", "样本不足"))
    )
    exit_code = 4 if insufficient else 2
    payload = envelope(
        command,
        ok=False,
        status="INCONCLUSIVE" if insufficient else "ERROR",
        exit_code=exit_code,
        diagnostics=[
            {
                "code": declared_code
                or ("INSUFFICIENT_DATA" if insufficient else "INVALID_REQUEST"),
                "message": message,
            }
        ],
    )
    return payload, exit_code


def _run_upgrade(args: argparse.Namespace) -> int:
    """Run storage/backup commands before any research-runtime import."""
    subcommand = (
        getattr(args, "migrate_command", None)
        or getattr(args, "skill_command", None)
        or getattr(args, "backup_command", None)
    )
    key = (str(args.command), str(subcommand or ""))
    handler = _COMMANDS.get(key)
    if handler is None:
        print("缺少子命令", file=sys.stderr)
        return 2
    try:
        payload, exit_code = handler(args)
    except Exception as error:
        # Keep the JSON contract even when a lower-level read fails. The type
        # name is safe; exception text may contain absolute paths or secrets.
        command = key[0] if not key[1] else f"{key[0]}.{key[1]}"
        payload = envelope(
            command,
            ok=False,
            status="ERROR",
            exit_code=5,
            diagnostics=[
                {
                    "code": "EXECUTION_FAILED",
                    "message": (f"命令执行失败；错误类型：{type(error).__name__}"),
                }
            ],
        )
        exit_code = 5
    if getattr(args, "json", False):
        _emit(payload, True)
        return exit_code
    if key[0] == "backup":
        from quantide.service.backup_cli import render_text

        print(render_text(payload))
        return exit_code
    if key[0] == "restore":
        from quantide.service.restore_cli import render_text

        print(render_text(payload))
        return exit_code
    if key[0] == "skill":
        from quantide.service.skill_cli import render_install_text

        print(render_install_text(payload))
        return exit_code
    from quantide.service.upgrade_cli import render_text

    print(render_text(payload))
    return exit_code


def _run_research(args: argparse.Namespace) -> int:
    from quantide.config.paths import get_app_db_path
    from quantide.data.sqlite import db

    if not db._initialized:
        db.init(get_app_db_path())
    command = _command_name(args)
    subcommand = {
        "data": getattr(args, "data_command", None),
        "factor": getattr(args, "factor_command", None),
        "preset": getattr(args, "preset_command", None),
        "backtest": getattr(args, "backtest_command", None),
        "risk-extension": getattr(args, "action", None),
        "sample": getattr(args, "sample_command", None),
        "provider": getattr(args, "provider_command", None),
        "strategy": getattr(args, "strategy_command", None),
    }.get(args.command)
    key = (str(args.command), str(subcommand or ""))
    handler: Callable[[argparse.Namespace], tuple[dict[str, Any], int]] | None = _COMMANDS.get(key)
    if handler is None and key in _PROVIDER_COMMANDS:
        handler = _provider_handler(_PROVIDER_COMMANDS[key])
    if handler is None and key in _STRATEGY_COMMANDS:
        handler = _provider_handler(_STRATEGY_COMMANDS[key])
    if handler is None:
        print("缺少子命令", file=sys.stderr)
        return 2
    try:
        payload, exit_code = handler(args)
    except (KeyError, ValueError, FileNotFoundError) as exc:
        payload, exit_code = _error_payload(command, exc)
    except Exception as exc:
        # Domain errors that declare a CLI diagnostic code (for example a
        # missing PIT index snapshot) must surface as an error envelope instead
        # of an unhandled traceback. Everything else keeps its traceback.
        if not str(getattr(exc, "cli_diagnostic_code", "") or ""):
            raise
        payload, exit_code = _error_payload(command, exc)
    _emit(payload, getattr(args, "json", False))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    """Start Uvicorn and optionally open the local app in a browser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=None)
    parser.add_argument(
        "--port",
        type=int,
        default=None,
    )
    parser.add_argument("--reload", action="store_true")
    parser.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="open the local app in the default browser after startup",
    )
    parser.add_argument(
        "--no-browser",
        dest="open_browser",
        action="store_false",
        help="disable QUANTIDE_OPEN_BROWSER for this run",
    )
    parser.set_defaults(open_browser=_truthy(os.getenv("QUANTIDE_OPEN_BROWSER")))
    commands = parser.add_subparsers(dest="command")
    service = commands.add_parser("service", help="manage the native background service")
    service.add_argument("action", choices=["install", "start", "stop", "status", "uninstall"])
    service.add_argument("--system", action="store_true", help="use a macOS LaunchDaemon")
    service.add_argument("--user", help="non-root account for a macOS system service")
    control = commands.add_parser("control", help="open the foreground service controller")
    registration = control.add_mutually_exclusive_group()
    registration.add_argument("--install", action="store_true", help="register the macOS menu")
    registration.add_argument("--uninstall", action="store_true", help="remove the macOS menu")
    control.add_argument("--system", action="store_true", help="control a macOS system service")
    counter = commands.add_parser(
        "simulated-counter", help="run the loopback demonstration counter"
    )
    counter.add_argument("--database", required=True)
    counter.add_argument("--listen-port", type=int, default=8131)
    commands.add_parser("web-url", help="print the local web interface URL")
    provider = commands.add_parser(
        "quote-provider", help="enable a persistent user quote extension"
    )
    provider.add_argument("action", choices=["enable", "disable", "status"])
    _add_upgrade_parsers(commands)
    _add_research_parsers(commands)
    args = parser.parse_args(argv)

    # Read-only diagnostics and backup commands must run before the research
    # runtime, Web imports or any SQLite initialization. They never open a
    # writable connection to the source profile.
    if args.command in {"doctor", "migrate", "skill", "backup", "restore"}:
        return _run_upgrade(args)
    if args.command in {
        "data",
        "factor",
        "preset",
        "backtest",
        "risk-extension",
        "sample",
        "provider",
        "strategy",
    }:
        return _run_research(args)
    if args.command == "web-url":
        from quantide.config.server_address import controller_url

        print(controller_url())
        return 0
    if args.command == "quote-provider":
        from quantide.providers.extensions import manage_quote_provider

        return manage_quote_provider(args.action)
    if args.command == "service":
        from quantide.service.host_service import manage_service

        return manage_service(args.action, system=args.system, user=args.user)
    if args.command == "control":
        from quantide.service.desktop_control import main as control_main

        return int(control_main(install=args.install, uninstall=args.uninstall, system=args.system))
    if args.command == "simulated-counter":
        from quantide.service.simulated_counter_api import create_counter_app

        uvicorn.run(create_counter_app(args.database), host="127.0.0.1", port=args.listen_port)
        return 0

    return _run_web(args)


if __name__ == "__main__":
    raise SystemExit(main())
