"""The installer receipts are parsed strictly, never trusted by exit code alone.

``check_verdict`` gates the CURRENT fast-path switch; ``backup_verdict`` gates
whether a candidate bundle may feed ``migrate apply``. Both must reject empty,
corrupt, self-inconsistent or mismatched receipts even when the child process
exited ``0``.
"""

from __future__ import annotations

import json

from quantide.service.installer_apply_receipt import backup_verdict, check_verdict


def _check(**overrides) -> bytes:
    payload = {
        "command": "migrate.check",
        "ok": True,
        "status": "CURRENT",
        "exit_code": 0,
        "data": {"db_schema": 1, "target_db_schema": 1, "pending": []},
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


def test_check_current_is_accepted() -> None:
    assert check_verdict(_check(), 0) == "current"


def test_check_pending_is_accepted() -> None:
    payload = {
        "command": "migrate.check",
        "ok": False,
        "status": "MIGRATION_REQUIRED",
        "exit_code": 3,
        "data": {
            "db_schema": 1,
            "target_db_schema": 2,
            "pending": [{"version": 2, "name": "v2"}],
        },
    }
    assert check_verdict(json.dumps(payload).encode(), 3) == "pending"


def test_check_empty_is_invalid() -> None:
    assert check_verdict(b"", 0) == "invalid"


def test_check_truncated_is_invalid() -> None:
    assert check_verdict(b'{"data":', 0) == "invalid"


def test_check_duplicate_field_is_invalid() -> None:
    raw = b'{"command":"migrate.check","command":"migrate.check","exit_code":0}'
    assert check_verdict(raw, 0) == "invalid"


def test_check_exit_code_mismatch_is_invalid() -> None:
    assert check_verdict(_check(), 3) == "invalid"


def test_check_current_with_pending_is_invalid() -> None:
    raw = _check(data={"db_schema": 1, "target_db_schema": 1, "pending": [{"version": 2}]})
    assert check_verdict(raw, 0) == "invalid"


def test_check_current_with_version_gap_is_invalid() -> None:
    raw = _check(data={"db_schema": 1, "target_db_schema": 2, "pending": []})
    assert check_verdict(raw, 0) == "invalid"


def _backup(output: str, **overrides) -> bytes:
    data = {
        "scope": "profile_bundle_candidate",
        "bundle_version": 3,
        "complete_backup": False,
        "restore_ready": False,
        "output": output,
        "versions": {"db_schema": 1, "config": 1, "data_layout": 1},
        "core_files": [{"role": "database"}],
        "verified": True,
    }
    data.update(overrides.pop("data", {}))
    payload = {
        "command": "backup",
        "ok": True,
        "status": "VERIFIED",
        "exit_code": 0,
        "data": data,
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


def test_backup_verified_is_accepted() -> None:
    assert backup_verdict(_backup("/tmp/bundle"), 0, "/tmp/bundle") == "verified"


def test_backup_empty_is_invalid() -> None:
    assert backup_verdict(b"", 0, "/tmp/bundle") == "invalid"


def test_backup_output_mismatch_is_invalid() -> None:
    assert backup_verdict(_backup("/tmp/other"), 0, "/tmp/bundle") == "invalid"


def test_backup_unverified_is_invalid() -> None:
    assert backup_verdict(_backup("/tmp/bundle", data={"verified": False}), 0, "/tmp/bundle") == "invalid"


def test_backup_nonzero_exit_is_invalid() -> None:
    assert backup_verdict(_backup("/tmp/bundle"), 5, "/tmp/bundle") == "invalid"


def test_backup_missing_versions_is_invalid() -> None:
    raw = _backup("/tmp/bundle", data={"versions": None})
    assert backup_verdict(raw, 0, "/tmp/bundle") == "invalid"
