"""Rebuild a verified pre-migration backup into a controlled recovery target.

This is the data half of AC-5117 recovery. When a migrated new version fails its
health check, the old runtime must not open the migrated (intermediate) database.
Instead the installer rebuilds the *verified pre-migration backup* into a fresh,
controlled directory under the install root and proves, with existing
primitives, that the result is a readable ``CURRENT`` profile at the expected
old version whose business rows equal the backup.

It never overwrites the live profile and never accepts an arbitrary replacement
path: the recovery target must be a brand-new directory, and the backup is
re-verified by :func:`verify_profile_bundle` before the drill runs. The migrated
database stays in place as evidence; the old service is pointed at the recovered
copy instead.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from quantide.data.schema_guard import StorageState
from quantide.migrations.backup_bundle import verify_profile_bundle
from quantide.migrations.profile import inspect_production_profile
from quantide.migrations.restore_drill import restore_candidate_bundle


class RecoveryError(RuntimeError):
    """The backup could not be rebuilt into a trustworthy old profile."""

    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.stage = stage
        self.detail = detail


@dataclass(frozen=True)
class RecoveredProfile:
    config_home: Path
    data_home: Path
    db_schema: int
    orders: tuple[tuple[object, ...], ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "config_home": str(self.config_home),
            "data_home": str(self.data_home),
            "db_schema": self.db_schema,
            "orders": len(self.orders),
        }


def _orders(database: Path) -> tuple[tuple[object, ...], ...]:
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        return tuple(
            connection.execute(
                "SELECT qtoid, asset, side, shares, tm, price FROM orders ORDER BY qtoid"
            ).fetchall()
        )


def _user_version(database: Path) -> int:
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        return int(connection.execute("pragma user_version").fetchone()[0])


def recover_profile(
    backup_dir: str | Path, recovery_root: str | Path, expected_from: int
) -> RecoveredProfile:
    """Rebuild ``backup_dir`` into a new ``recovery_root`` and verify it."""
    bundle = Path(backup_dir)
    target = Path(recovery_root)
    if target.exists():
        raise RecoveryError("target", "恢复目标已存在，拒绝覆盖")
    try:
        manifest = verify_profile_bundle(bundle)
    except Exception as error:  # noqa: BLE001 - any verifier failure is a refusal
        raise RecoveryError("bundle", f"备份未通过独立验包：{type(error).__name__}") from None
    try:
        restored = restore_candidate_bundle(bundle, target)
    except Exception as error:  # noqa: BLE001 - any drill failure is a refusal
        raise RecoveryError("restore", f"重建旧 profile 失败：{type(error).__name__}") from None

    database = restored.config_home / "quantide.db"
    try:
        inspection = inspect_production_profile(
            database,
            config_manifest_path=restored.config_home / "config_manifest.json",
            data_manifest_path=restored.data_home / "data_manifest.json",
            config_dir=restored.config_home,
            data_home=restored.data_home,
        )
    except Exception as error:  # noqa: BLE001 - unreadable restore is a refusal
        raise RecoveryError("verify", f"恢复结果不可读：{type(error).__name__}") from None
    if inspection.state is not StorageState.CURRENT:
        raise RecoveryError("verify", f"恢复结果不是 CURRENT：{inspection.state}")
    if _user_version(database) != expected_from:
        raise RecoveryError("verify", "恢复结果的数据库版本与旧版本不一致")

    backup_db = manifest.root / "profile_core" / "config" / "quantide.db"
    restored_orders = _orders(database)
    if _orders(backup_db) != restored_orders:
        raise RecoveryError("verify", "恢复的业务数据与备份不一致")
    return RecoveredProfile(
        config_home=restored.config_home,
        data_home=restored.data_home,
        db_schema=expected_from,
        orders=restored_orders,
    )


if __name__ == "__main__":
    try:
        recovered = recover_profile(sys.argv[1], sys.argv[2], int(sys.argv[3]))
    except RecoveryError as error:
        print(json.dumps({"ok": False, "stage": error.stage, "detail": error.detail}))
        sys.exit(1)
    print(json.dumps({"ok": True, **recovered.as_dict()}))
