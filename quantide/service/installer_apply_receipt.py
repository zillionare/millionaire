"""Classify staged migrate.apply JSON. A receipt is not an on-disk check."""

from __future__ import annotations

import json
import subprocess
import sys


def _unique(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("duplicate field")
    return result


def _invalid_constant(_: str) -> object:
    raise ValueError("non-finite JSON")


def _shape(raw: bytes) -> tuple[dict[str, object], dict[str, object], list[str], int] | None:
    """Parse and validate the receipt shape shared by every verdict.

    Returns ``(message, data, applied, to_version)`` only when the envelope and
    the core data facts are internally consistent; any malformed, duplicated,
    non-finite, truncated or self-contradictory input yields ``None``.
    """
    try:
        msg = json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(msg, dict) or msg.get("command") != "migrate.apply":
        return None
    data = msg.get("data")
    if not isinstance(data, dict):
        return None
    if data.get("backup_verified") is not True or data.get("lock_acquired") is not True:
        return None
    start, end = data.get("from_version"), data.get("to_version")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        return None
    applied = data.get("applied")
    if (
        not isinstance(applied, list)
        or len(applied) != end - start
        or not all(isinstance(x, str) and x for x in applied)
    ):
        return None
    if (
        type(data.get("db_schema")) is not int
        or data["db_schema"] != end
        or data.get("source_modified") is not bool(applied)
    ):
        return None
    return msg, data, applied, end


def _envelope(raw: bytes) -> dict[str, object] | None:
    """Parse a strict JSON object envelope, rejecting duplicate/non-finite keys."""
    try:
        msg = json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return None
    return msg if isinstance(msg, dict) else None


def _check_core(data: dict[str, object]) -> tuple[int, int, list[object]] | None:
    """Return ``(db_schema, target_db_schema, pending)`` when internally sane."""
    pending = data.get("pending")
    if not isinstance(pending, list):
        return None
    start, target = data.get("db_schema"), data.get("target_db_schema")
    if type(start) is not int or type(target) is not int or start < 1 or target < start:
        return None
    return start, target, pending


def _check_current(msg: dict[str, object], core: tuple[int, int, list[object]]) -> bool:
    start, target, pending = core
    return (
        msg.get("ok") is True
        and msg.get("status") == "CURRENT"
        and pending == []
        and start == target
    )


def _check_pending(msg: dict[str, object], core: tuple[int, int, list[object]]) -> bool:
    start, target, pending = core
    return (
        msg.get("ok") is False
        and msg.get("status") == "MIGRATION_REQUIRED"
        and bool(pending)
        and target > start
    )


def check_verdict(raw: bytes, code: int) -> str:
    """Classify a ``migrate check`` receipt without trusting the exit code alone.

    Returns ``current`` (safe fast-path switch), ``pending`` (must run
    backup+apply), or ``invalid``. A missing/empty/corrupt/self-inconsistent
    receipt is ``invalid`` even when the process exited ``0``.
    """
    msg = _envelope(raw)
    if msg is None or msg.get("command") != "migrate.check":
        return "invalid"
    if type(msg.get("exit_code")) is not int or msg["exit_code"] != code:
        return "invalid"
    data = msg.get("data")
    if not isinstance(data, dict):
        return "invalid"
    core = _check_core(data)
    if core is None:
        return "invalid"
    if code == 0 and _check_current(msg, core):
        return "current"
    if code == 3 and _check_pending(msg, core):
        return "pending"
    return "invalid"


def backup_verdict(raw: bytes, code: int, expected_output: str) -> str:
    """Classify a ``backup`` receipt before it may feed ``migrate apply``.

    Returns ``verified`` only for a complete candidate-bundle receipt whose
    declared output matches the directory the installer asked for. Anything
    short of that is ``invalid``.
    """
    msg = _envelope(raw)
    if msg is None or msg.get("command") != "backup":
        return "invalid"
    if type(msg.get("exit_code")) is not int or msg["exit_code"] != code or code != 0:
        return "invalid"
    if msg.get("ok") is not True or msg.get("status") != "VERIFIED":
        return "invalid"
    data = msg.get("data")
    if not isinstance(data, dict) or data.get("verified") is not True:
        return "invalid"
    if data.get("complete_backup") is not False or data.get("restore_ready") is not False:
        return "invalid"
    if data.get("output") != expected_output:
        return "invalid"
    versions = data.get("versions")
    if (
        not isinstance(versions, dict)
        or type(versions.get("db_schema")) is not int
        or type(versions.get("config")) is not int
        or type(versions.get("data_layout")) is not int
    ):
        return "invalid"
    if not isinstance(data.get("core_files"), list) or not data["core_files"]:
        return "invalid"
    return "verified"


def classify(raw: bytes, code: int) -> str:
    shaped = _shape(raw)
    if shaped is None:
        return "unknown"
    msg, data, applied, _end = shaped
    if type(msg.get("exit_code")) is not int or msg["exit_code"] != code:
        return "unknown"
    if (
        code == 0
        and msg.get("ok") is True
        and msg.get("status") == "MIGRATED"
        and applied
        and data.get("pending") == []
    ):
        return "migrated"
    if (
        code == 5
        and msg.get("ok") is False
        and msg.get("status") == "FAILED"
        and data.get("rolled_back") is True
    ):
        return "partial" if applied else "rolled-back"
    return "unknown"


def _doctor_confirms(program: str, expected: int) -> bool:
    """Ask the runtime that would start to inspect its effective profile."""
    try:
        result = subprocess.run(
            [program, "doctor", "--json"], capture_output=True, check=False, timeout=30
        )
        if result.returncode != 0:
            return False
        msg = json.loads(result.stdout, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        return False
    if not isinstance(msg, dict) or msg.get("command") != "doctor" or msg.get("ok") is not True:
        return False
    data = msg.get("data")
    return (
        msg.get("status") == "CURRENT"
        and type(msg.get("exit_code")) is int
        and msg["exit_code"] == 0
        and isinstance(data, dict)
        and all(
            type(data.get(k)) is int and data[k] == expected
            for k in ("db_schema", "target_db_schema")
        )
        and data.get("pending") == []
        and data.get("database_present") is True
        and data.get("data_home_resolved") is True
    )


def _rolled_back_version(raw: bytes) -> int | None:
    """Return ``from_version`` only for a well-formed clean-rollback receipt."""
    shaped = _shape(raw)
    if shaped is None:
        return None
    msg, data, applied, _end = shaped
    if (
        type(msg.get("exit_code")) is not int
        or msg["exit_code"] != 5
        or msg.get("ok") is not False
        or msg.get("status") != "FAILED"
        or data.get("rolled_back") is not True
        or applied
        or data.get("from_version") != data.get("to_version")
    ):
        return None
    start = data.get("from_version")
    return start if type(start) is int else None


def rollback_confirmed(raw: bytes, backup_dir: str, config_home: str) -> bool:
    """Prove the backup still matches the live profile before restarting old.

    A clean-rollback receipt only says the apply step rolled back; it does not
    prove the on-disk profile still equals the pre-migration backup. This
    re-runs the existing :func:`verify_migration_backup` under the profile stop
    locks, so a business row deleted after the backup (or any history/schema
    drift) is caught and the old service is *not* restarted.
    """
    start = _rolled_back_version(raw)
    if start is None:
        return False
    from pathlib import Path

    from quantide.config.paths import get_app_config_dir
    from quantide.migrations.activity import exclusive_profile
    from quantide.migrations.backup_eligibility import verify_migration_backup
    from quantide.migrations.startup import (
        DATABASE_FILE_NAME,
        StartupStorageError,
        inspect_startup_profile,
    )

    try:
        config = Path(config_home) if config_home else get_app_config_dir()
        profile = inspect_startup_profile(config, db_path=config / DATABASE_FILE_NAME)
        # Match backup/apply: saved or co-located profile facts precede the
        # market-data fallback supplied by the installer's environment.
        resolved_data = profile.data_home
        if resolved_data is None:
            return False
        with exclusive_profile(config, resolved_data):
            verify_migration_backup(
                backup_dir,
                config_home=config,
                data_home=resolved_data,
                db_path=config / DATABASE_FILE_NAME,
                expected_from=start,
            )
    except (OSError, ValueError, StartupStorageError):
        return False
    except Exception:
        return False
    return True


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode in {"--check", "--backup"}:
        raw = sys.stdin.buffer.read()
        if mode == "--check":
            result = check_verdict(raw, int(sys.argv[2]))
        else:
            result = backup_verdict(raw, int(sys.argv[2]), sys.argv[3])
        print(result)
        sys.exit(0 if result not in {"invalid"} else 1)
    raw = sys.stdin.buffer.read()
    verdict = classify(raw, int(sys.argv[1]))
    if verdict == "migrated":
        if not _doctor_confirms(sys.argv[2], json.loads(raw)["data"]["to_version"]):
            verdict = "unknown"
    elif verdict == "rolled-back":
        # A clean rollback only proves the apply step rolled back. Restarting
        # the old service additionally requires the on-disk profile to still
        # match the pre-migration backup (history, schema, business rows).
        if not _doctor_confirms(sys.argv[3], json.loads(raw)["data"]["to_version"]):
            verdict = "unknown"
        elif len(sys.argv) < 6 or not rollback_confirmed(raw, sys.argv[4], sys.argv[5]):
            verdict = "unconfirmed-rollback"
    print(verdict)
    sys.exit(int(verdict in {"unknown", "unconfirmed-rollback"}))
