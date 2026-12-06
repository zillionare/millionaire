"""Pair a new-install data home with the existing v1 config profile.

The web factory creates a same-directory v1 profile for a provably empty
config home. During the first onboarding save the user may choose a different
data home. This module validates that choice and, only when it is a provably
fresh external directory, publishes the matching v1 data manifest using the
already verified config manifest's ``profile_id``.

It never adopts an existing market directory, another profile's manifest or a
symlink alias. An existing, strictly valid data manifest with the same
``profile_id`` is an idempotent retry and is left byte-stable. A failure never
rewrites the config side and never deletes a file published by a concurrent
writer. Only the data manifest is written; the config manifest and SQLite
database stay untouched.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import (
    ManifestDocument,
    StorageState,
    read_manifest_document,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import fresh_directory_refusal
from quantide.migrations.manifests import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    PROFILE_ID_KEY,
    ManifestError,
    create_data_manifest,
    inspect_config_payload,
    inspect_data_payload,
)


class DataPairingError(StorageGateError):
    """A chosen new data home cannot be paired with the current profile."""


@dataclass(frozen=True)
class PairedDataHome:
    """Outcome of validating or creating one onboarding data manifest."""

    data_home: Path
    manifest_path: Path
    created: bool


def _external_root(
    value: str | Path,
    *,
    label: str,
    allow_missing: bool,
) -> Path:
    try:
        root = external_runtime_path(value)
    except ValueError as error:
        raise DataPairingError(
            StorageState.UNKNOWN,
            f"{label}必须位于源码树之外，拒绝写入",
            stage="path",
        ) from error
    if root.is_symlink():
        raise DataPairingError(
            StorageState.UNKNOWN,
            f"{label}不能是符号链接，拒绝写入",
            stage="path",
        )
    if not root.exists() and not root.is_symlink():
        if allow_missing:
            return root
        raise DataPairingError(
            StorageState.MISSING,
            f"{label}不存在，不自动创建",
            stage="path",
        )
    if not root.is_dir():
        raise DataPairingError(
            StorageState.UNKNOWN,
            f"{label}不是目录，拒绝写入",
            stage="path",
        )
    return root


def _document_profile_id(
    document: ManifestDocument,
    *,
    config: bool,
    stage: str,
) -> str:
    if document.problem is not None or document.payload is None:
        problem = document.problem
        raise DataPairingError(
            problem.state if problem is not None else StorageState.UNKNOWN,
            "清单不可用，拒绝配对数据目录",
            stage=stage,
        )
    inspection = (
        inspect_config_payload(document.payload)
        if config
        else inspect_data_payload(document.payload)
    )
    if inspection.state is not StorageState.CURRENT:
        raise DataPairingError(
            inspection.state,
            inspection.detail or "清单不是 CURRENT v1，拒绝配对数据目录",
            stage=stage,
        )
    value = document.payload.get(PROFILE_ID_KEY)
    # Both payload validators already enforce the identifier format.
    return str(value)


def _config_profile_id(config_home: Path) -> str:
    return _document_profile_id(
        read_manifest_document(config_home / CONFIG_MANIFEST_NAME),
        config=True,
        stage="config_manifest",
    )


def _data_profile_id(manifest_path: Path) -> str:
    return _document_profile_id(
        read_manifest_document(manifest_path),
        config=False,
        stage="data_manifest",
    )


def _same_directory(config_home: Path, data_home: Path) -> bool:
    try:
        return config_home.resolve() == data_home.resolve()
    except OSError as error:
        raise DataPairingError(
            StorageState.UNKNOWN,
            "无法解析 profile 目录，拒绝配对数据目录",
            stage="path",
        ) from error


def _reject_nested(config_home: Path, data_home: Path) -> None:
    if _same_directory(config_home, data_home):
        return
    try:
        config_resolved = config_home.resolve()
        data_resolved = data_home.resolve()
    except OSError as error:
        raise DataPairingError(
            StorageState.UNKNOWN,
            "无法解析 profile 目录，拒绝配对数据目录",
            stage="path",
        ) from error
    if config_resolved.is_relative_to(data_resolved) or data_resolved.is_relative_to(
        config_resolved
    ):
        raise DataPairingError(
            StorageState.UNKNOWN,
            "数据目录与配置目录不能相互嵌套，拒绝配对",
            stage="path",
        )


def _matching_manifest(config_root: Path, manifest_path: Path) -> bool:
    if manifest_path.is_symlink():
        raise DataPairingError(
            StorageState.UNKNOWN,
            "数据清单不能是符号链接，拒绝配对",
            stage="data_manifest",
        )
    if not manifest_path.exists():
        return False
    if not manifest_path.is_file():
        raise DataPairingError(
            StorageState.UNKNOWN,
            "数据清单路径不是普通文件，拒绝配对",
            stage="data_manifest",
        )
    if _data_profile_id(manifest_path) != _config_profile_id(config_root):
        raise DataPairingError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "目标数据清单属于其他 profile，拒绝配对",
            stage="data_manifest",
        )
    return True


def preflight_data_home(
    config_home: str | Path,
    data_home: str | Path,
) -> None:
    """Reject an unsafe onboarding target before creating or probing it.

    A target that already carries this profile's valid data manifest is a
    retry and is accepted even when it now holds market data. Any other
    existing content is unknown user data and is refused before a write probe
    touches it. A missing directory is allowed; creation happens later.
    """
    config_root = Path(config_home)
    data_root = _external_root(data_home, label="数据存储目录", allow_missing=True)
    _reject_nested(config_root, data_root)
    if _matching_manifest(config_root, data_root / DATA_MANIFEST_NAME):
        return
    if _same_directory(config_root, data_root):
        return
    if not data_root.exists():
        return
    problem = fresh_directory_refusal(data_root)
    if problem is not None:
        raise DataPairingError(StorageState.UNKNOWN, problem, stage="freshness")


def pair_new_data_home(
    config_home: str | Path,
    data_home: str | Path,
    *,
    allow_create: bool = True,
) -> PairedDataHome:
    """Validate or create the v1 data manifest for one onboarding data home.

    The config manifest is verified read-only and only its ``profile_id`` is
    copied. A new data manifest is written only into a fresh external directory
    and only when ``allow_create`` is true. An existing strictly valid manifest
    is accepted only when its identifier matches this config profile, and is
    never rewritten.
    """
    config_root = Path(config_home)
    data_root = _external_root(data_home, label="数据存储目录", allow_missing=False)
    _reject_nested(config_root, data_root)
    manifest_path = data_root / DATA_MANIFEST_NAME

    if _matching_manifest(config_root, manifest_path):
        return PairedDataHome(data_root, manifest_path, False)

    if _same_directory(config_root, data_root):
        raise DataPairingError(
            StorageState.UNKNOWN,
            "同目录 profile 缺少数据清单，拒绝补写",
            stage="data_manifest",
        )

    if not allow_create:
        raise DataPairingError(
            StorageState.UNKNOWN,
            "已完成初始化的 profile 不支持自动迁移或新建数据清单；"
            "请先把已有配对的数据目录完整移到新位置",
            stage="data_manifest",
        )

    problem = fresh_directory_refusal(data_root)
    if problem is not None:
        raise DataPairingError(
            StorageState.UNKNOWN,
            problem,
            stage="freshness",
        )

    config_id = _config_profile_id(config_root)
    try:
        create_data_manifest(manifest_path, profile_id=config_id)
    except ManifestError as error:
        raise DataPairingError(error.state, error.detail, stage="data_manifest") from error

    if _data_profile_id(manifest_path) != config_id:
        raise DataPairingError(
            StorageState.UNKNOWN,
            "配对数据清单复核不一致，拒绝保存该数据目录",
            stage="verify",
        )
    return PairedDataHome(data_root, manifest_path, True)


__all__ = [
    "DataPairingError",
    "PairedDataHome",
    "pair_new_data_home",
    "preflight_data_home",
]
