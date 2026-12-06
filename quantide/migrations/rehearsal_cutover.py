"""Internal, rehearsal-only cutover of a same-directory profile selection.

This module does not implement production ``restore``/``apply`` and never touches
the installer ``current`` pointer, a service entry point or any pre-existing
profile. It only works inside a brand-new rehearsal root created by
:func:`create_rehearsal_root` outside the source checkout:

- the root is bound to the ``(st_dev, st_ino)`` identity and canonical path read
  right after ``mkdir``, plus the identity of every canonical parent component;
  a process-local issuance table records that binding only at creation. Every
  operation re-checks it, so a copied or replaced tree, a user-controlled
  ancestor link and a hand-made handle are all refused. The owner token in JSON
  is only a secondary receipt, never the primary credential;
- slots are produced by the existing :func:`restore_candidate_bundle` drill and
  then recorded with a slot-owned metadata file; on successful verification the
  process-local issuance table also records the slot name plus the actual slot
  and profile directory identities. Only those issued slots can be selected,
  and the copyable ``.slot.json`` receipt is never treated as a credential; a
  copied slot under another name, a same-name replacement or a swapped inner
  profile directory is refused before the marker is touched;
- the layout is gated from the verified :func:`plan_rehearsal` facts *before*
  the drill writes anything: only a same-directory profile whose workspaces are
  implicit/local is accepted, so a separate layout or an external/shared
  workspace is never half-restored and then refused;
- the dedicated ``selection.json`` marker is updated under one cooperative
  kernel lock, written to a same-directory temporary file, fsynced and
  atomically replaced; the marker is re-read and the selected profile's real
  SQLite business rows are compared before success is reported;
- each publish returns a creation-time receipt from the exact temporary
  descriptor (inode plus bytes) that survives a post-replace fsync failure.
  Verification and rollback trust only that receipt: a marker that is not the
  same regular inode with the same bytes is ``marker_replaced``;
- a failure before the atomic replace leaves the previous marker bytes and its
  profile untouched (``marker_write_failed``). A failure after the replace (a
  directory fsync failure or a post-switch verification failure) triggers a
  bounded, same-process rollback to the previously verified slot under the same
  lock. The refusal always carries the actual marker read afterwards and a
  ``recovery`` state: ``confirmed`` (old marker and old rows reread), or
  ``durability_unconfirmed``, ``failed``, ``uncertain``, ``refused``. That
  diagnostic read only uses an owned, bounded regular file; a replaced root,
  link/special file, foreign content or any doubt reports ``unknown``. A missing
  old selection or unverifiable old target is refused without claiming recovery.

Only the same-directory layout with local workspaces is supported. Separate
layouts, external and shared workspaces are refused instead of being
half-switched, because this primitive never moves or rewrites multiple roots.
The identity binding is process-local: it is not a credential that can be
copied to another path or process, and it does not claim to defeat an arbitrary
adversarial race on a directory the attacker can replace. Slot issuance is
likewise process-local and cannot be reconstructed after a crash or handed to a
new process; each process creates and restores its own root. A crash is only
observed by :func:`quantide.migrations.rehearsal_crash_assessment.assess_crashed_cutover`,
which is read-only, always returns ``needs_review`` and never selects, rolls back
or rebuilds a credential. Stale-temp cleanup and crash recovery remain later.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.core.kernel_lock import HeldLock, LockBusy, LockUnavailable, hold_lock
from quantide.data.schema_guard import (
    StorageInspection,
    StorageState,
    open_read_only_database,
)
from quantide.migrations import rehearsal_marker_io as _marker_io
from quantide.migrations.backup_bundle import LAYOUT_SAME_DIRECTORY
from quantide.migrations.backup_inventory import WORKSPACE_EXTERNAL, WORKSPACE_SHARED
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
)
from quantide.migrations.profile import ProfileError, require_current_profile
from quantide.migrations.restore_drill import (
    SAME_PROFILE_DIRECTORY,
    RestoreDrillError,
    RestoreOwnership,
    _ownership_intact,
    _restore_with_ownership,
)
from quantide.migrations.restore_preflight import (
    RestorePlan,
    RestorePlanError,
    plan_rehearsal,
)

REHEARSAL_CUTOVER_SCOPE = "profile_rehearsal_selection_cutover"
REHEARSAL_ROOT_SCOPE = "profile_rehearsal_root_owner"
REHEARSAL_SLOT_SCOPE = "profile_rehearsal_slot"
OWNER_FILE = ".cutover-owner.json"
MARKER_FILE = "selection.json"
LOCK_FILE = ".cutover.lock"
SLOT_FILE = ".slot.json"
ROOT_VERSION = 1
MARKER_VERSION = 1
_SLOT_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_MARKER_KEYS = frozenset({"scope", "version", "owner", "slot", "profile_id"})
_OWNER_KEYS = frozenset({"scope", "version", "token"})
_SLOT_KEYS = frozenset({"scope", "version", "owner", "profile_id"})
_MARKER_MAX_BYTES = 4096
_JSON_MAX_BYTES = 4 * 1024 * 1024
# Process-local issuance table: token -> (identity, canonical path). This is the
# actual ownership credential. It is created only by ``create_rehearsal_root``
# and never read from disk, so copying the tree (including the owner JSON) or
# building a hand-made handle cannot register another directory under the same
# token. It is deliberately not a cross-process credential.
_ISSUED: dict[str, tuple[tuple[int, int], str]] = {}
# Process-local slot issuance: (root token, slot name) -> (slot dir identity,
# profile dir identity), recorded only after ``restore_rehearsal_slot`` fully
# verifies the slot it just created. Selection never re-derives this from the
# copyable ``.slot.json`` receipt, so a copied slot under another name, a copied
# slot under the same name and a replaced inner profile directory are refused.
_SLOT_ISSUED: dict[tuple[str, str], tuple[tuple[int, int], tuple[int, int]]] = {}


class RehearsalCutoverError(StorageGateError):
    """A rehearsal-only cutover was refused at a named stage.

    ``actual_slot`` is a best-effort raw read of the marker *after* the
    operation, never inferred from the exception name. ``recovery`` is set for
    post-publish failures and is one of ``confirmed``, ``durability_unconfirmed``,
    ``failed``, ``uncertain`` or ``refused``.
    """

    def __init__(
        self,
        state: StorageState,
        detail: str,
        *,
        stage: str,
        code: str,
        actual_slot: str | None = None,
        recovery: str | None = None,
    ):
        super().__init__(state, detail, stage=stage)
        self.code = code
        self.actual_slot = actual_slot
        self.recovery = recovery


@dataclass(frozen=True)
class RehearsalRoot:
    """A brand-new rehearsal root bound to its creation-time identity.

    ``identity`` is the root's ``(st_dev, st_ino)`` read immediately after
    ``mkdir`` and ``ancestors`` records the same pair for every canonical parent
    component. A copied or replaced tree has a different identity and is
    refused; a path swap that keeps the same directory is still checked against
    the recorded canonical path and ancestor chain, so a user-controlled
    ancestor link cannot redirect the handle.
    """

    root: Path
    token: str
    canonical: Path
    identity: tuple[int, int]
    ancestors: tuple[tuple[str, int, int], ...]


@dataclass(frozen=True)
class RehearsalSlot:
    """One fully verified same-directory profile inside a rehearsal root."""

    name: str
    root: Path
    config_home: Path
    data_home: Path
    profile_id: str
    orders: tuple[tuple[object, ...], ...]

    def summary(self) -> dict[str, object]:
        return {
            "scope": REHEARSAL_CUTOVER_SCOPE,
            "rehearsal_only": True,
            "complete_backup": False,
            "restore_ready": False,
            "production_cutover": False,
            "layout": "same_directory",
            "slot": self.name,
            "profile_id": self.profile_id,
            "orders": len(self.orders),
        }


@dataclass(frozen=True)
class CutoverSelection:
    """Result of an atomic rehearsal selection switch."""

    slot: RehearsalSlot
    previous: str | None
    marker: Path

    def summary(self) -> dict[str, object]:
        payload = self.slot.summary()
        payload["previous"] = self.previous
        return payload


def create_rehearsal_root(parent: str | Path) -> RehearsalRoot:
    """Create a new private rehearsal root under an explicit parent directory."""
    base = _parent_directory(parent)
    token = secrets.token_hex(16)
    root = base / f"rehearsal-{token[:12]}"
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        raise _error("root_exists", "演练根已存在，拒绝复用", stage="root") from None
    except OSError:
        raise _error("root_create_failed", "无法创建演练根", stage="root") from None
    created = os.lstat(root)
    identity = (created.st_dev, created.st_ino)
    canonical = root.resolve()
    ancestors = _ancestor_identities(canonical)
    owner = root / OWNER_FILE
    try:
        _atomic_write(
            owner,
            _marker_io.encode(
                {"scope": REHEARSAL_ROOT_SCOPE, "version": ROOT_VERSION, "token": token}
            ),
            token,
        )
    except _marker_io.PublishUnconfirmed:
        # The owner file may already be published but is not durable. The root
        # is still ours by identity, so remove the still-empty directory; the
        # published file, if any, stays untouched.
        _marker_io.remove_owned_dir(root, identity)
        raise _error(
            "root_durability_unconfirmed", "演练根归属凭证持久化未确认", stage="root"
        ) from None
    except BaseException:
        # The owner file is not deleted here: a failed write gives no reliable
        # proof that the path still names the file this call created. Only the
        # still-same, still-empty root directory is removed; anything else is
        # preserved rather than deleted by name.
        _marker_io.remove_owned_dir(root, identity)
        raise
    _ISSUED[token] = (identity, str(canonical))
    return RehearsalRoot(
        root=root,
        canonical=canonical,
        token=token,
        identity=identity,
        ancestors=ancestors,
    )


def restore_rehearsal_slot(
    rehearsal: RehearsalRoot, name: str, bundle_root: str | Path
) -> RehearsalSlot:
    """Restore one candidate into a new slot and record its verified identity.

    The layout is decided from the verified :func:`plan_rehearsal` facts before
    the drill writes anything: a separate profile or an external/shared
    workspace is refused up front, so nothing is ever half-restored and then
    rejected.
    """
    _require_owned_root(rehearsal)
    slot = _slot_directory(rehearsal.root, name)
    if os.path.lexists(slot):
        raise _error("slot_exists", "演练槽位已存在，拒绝覆盖", stage="slot")
    try:
        plan = plan_rehearsal(bundle_root, slot)
    except RestorePlanError as error:
        raise RehearsalCutoverError(
            StorageState(error.state), error.detail, stage=error.stage, code=error.code
        ) from None
    _require_supported_plan(plan)
    try:
        restored, ownership = _restore_with_ownership(bundle_root, slot)
    except RestoreDrillError as error:
        raise RehearsalCutoverError(
            StorageState(error.state), error.detail, stage=error.stage, code="restore_failed"
        ) from None
    same_root = restored.config_home == slot / SAME_PROFILE_DIRECTORY
    if not same_root or restored.data_home != restored.config_home:
        raise _error("slot_layout_unsupported", "只支持同目录演练槽位", stage="slot")
    # Trust only the writer's own creation receipt, never the finished path.
    _require_ownership(ownership, slot)
    try:
        _atomic_write(
            slot / SLOT_FILE,
            _marker_io.encode(
                {
                    "scope": REHEARSAL_SLOT_SCOPE,
                    "version": ROOT_VERSION,
                    "owner": rehearsal.token,
                    "profile_id": restored.profile_id,
                }
            ),
            rehearsal.token,
        )
    except _marker_io.PublishUnconfirmed:
        raise _error(
            "slot_durability_unconfirmed", "槽位元数据持久化未确认", stage="slot"
        ) from None
    except OSError:
        raise _error("slot_write_failed", "槽位元数据写入失败", stage="slot") from None
    # Re-check after the receipt is published: a swap during that write must not
    # let a different directory be adopted as this slot.
    _require_ownership(ownership, slot)
    verified = _inspect_slot(rehearsal, name)
    _require_ownership(ownership, slot)
    _SLOT_ISSUED[(rehearsal.token, name)] = (
        ownership.root_identity,
        ownership.config_identity,
    )
    return verified


def _require_ownership(ownership: RestoreOwnership, slot: Path) -> None:
    """Require the live slot to still be the exact tree the writer created."""
    profile = slot / SAME_PROFILE_DIRECTORY
    if ownership.root != slot or ownership.config_home != profile or ownership.data_home != profile:
        raise _error(
            "slot_receipt_mismatch",
            "恢复回执与目标槽位不一致，拒绝认领",
            stage="slot",
        )
    if not _ownership_intact(ownership):
        raise _error(
            "slot_replaced",
            "槽位目录或内部 profile 在恢复交接后被替换，拒绝认领",
            stage="slot",
        )


def _require_supported_plan(plan: RestorePlan) -> None:
    """Refuse layouts this rehearsal cutover cannot switch, before any write."""
    if plan.profile_layout != LAYOUT_SAME_DIRECTORY:
        raise _error(
            "layout_unsupported",
            "本片只支持同目录 profile，分离布局拒绝演练切换",
            stage="layout",
        )
    external = [
        item.name for item in plan.workspaces if item.kind in (WORKSPACE_EXTERNAL, WORKSPACE_SHARED)
    ]
    if external:
        raise _error(
            "workspace_unsupported",
            "本片只支持本地工作区，外部/共享工作区拒绝演练切换",
            stage="layout",
        )


def select_rehearsal_slot(rehearsal: RehearsalRoot, name: str) -> CutoverSelection:
    """Atomically point the rehearsal marker at one verified slot.

    The whole read-switch-verify-recover sequence runs under one cooperative
    exclusive lock. A pre-replace failure leaves the old marker untouched. A
    post-publish failure attempts a bounded, same-process rollback to the
    previously verified slot using the same marker and ownership checks; the
    result is always a structured refusal carrying the actual marker read after
    the attempt and a ``recovery`` state, never a guess from the exception name.
    """
    _require_owned_root(rehearsal)
    held = _acquire_lock(rehearsal)
    try:
        _require_owned_root(rehearsal)
        target = _verified_slot(rehearsal, name)
        previous = _read_selection(rehearsal)
        try:
            receipt = _publish_marker(rehearsal, target)
        except _marker_io.MarkerUnconfirmed as unconfirmed:
            raise _switch_failure(
                rehearsal,
                previous,
                target,
                unconfirmed.receipt,
                trigger_code="marker_durability_unconfirmed",
                trigger_detail="选择标记已原子替换但目录持久化未确认",
            ) from None
        except OSError:
            raise _error(
                "marker_write_failed", "选择标记写入失败，旧选择保留", stage="marker"
            ) from None
        try:
            written = _read_published_selection(rehearsal, receipt)
            _require_written_selection(written, target)
            if written.orders != target.orders:
                raise _error("switch_verify_failed", "业务行不一致", stage="verify")
        except RehearsalCutoverError as failure:
            raise _switch_failure(
                rehearsal,
                previous,
                target,
                receipt,
                trigger_code=failure.code,
                trigger_detail=failure.detail,
            ) from None
        return CutoverSelection(
            slot=written,
            previous=previous.name if previous is not None else None,
            marker=rehearsal.root / MARKER_FILE,
        )
    finally:
        held.release()


def read_rehearsal_selection(rehearsal: RehearsalRoot) -> RehearsalSlot | None:
    """Read and fully verify the current marker, or ``None`` when unset."""
    _require_owned_root(rehearsal)
    return _read_selection(rehearsal)


def _read_selection(rehearsal: RehearsalRoot) -> RehearsalSlot | None:
    marker = rehearsal.root / MARKER_FILE
    if not os.path.lexists(marker):
        return None
    observed = _marker_io.read_regular_file(marker, max_bytes=_MARKER_MAX_BYTES)
    if observed is None:
        raise _error("selection_foreign", "选择标记不是受控普通文件", stage="selection")
    payload = _decode_marker_payload(observed[0], owner_token=rehearsal.token)
    slot = _verified_slot(rehearsal, _marker_slot_name(payload))
    if payload.get("profile_id") != slot.profile_id:
        raise _error("selection_invalid", "选择标记与 profile 不配对", stage="selection")
    return slot


def _read_published_selection(
    rehearsal: RehearsalRoot, receipt: _marker_io.PublishedReceipt
) -> RehearsalSlot:
    """Read the marker only while it is still the exact file this run published.

    Ownership comes from the creation-time descriptor receipt, never from a
    later lstat or identical JSON.
    """
    payload = _read_receipt_payload(rehearsal, receipt)
    slot = _verified_slot(rehearsal, _marker_slot_name(payload))
    if payload.get("profile_id") != slot.profile_id:
        raise _error("selection_invalid", "选择标记与 profile 不配对", stage="verify")
    return slot


def _read_receipt_payload(
    rehearsal: RehearsalRoot, receipt: _marker_io.PublishedReceipt
) -> dict[str, object]:
    """Return the receipt payload only if the live marker is that same inode."""
    marker = rehearsal.root / MARKER_FILE
    observed = _marker_io.read_regular_file(marker, max_bytes=_MARKER_MAX_BYTES)
    if observed is None or observed[1] != receipt.identity:
        raise _error("marker_replaced", "选择标记已不是本次发布且仍受控的文件", stage="selection")
    if observed[0] != receipt.payload:
        raise _error("marker_replaced", "选择标记字节与本次发布不一致", stage="selection")
    return _decode_marker_payload(observed[0], owner_token=rehearsal.token)


def _marker_slot_name(payload: dict[str, object]) -> str:
    """Return the validated slot name from an already-decoded marker payload."""
    name = payload.get("slot")
    if not isinstance(name, str):
        raise _error("selection_foreign", "选择标记目标名非法", stage="selection")
    return name


def _decode_marker_payload(data: bytes, *, owner_token: str) -> dict[str, object]:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise _error("selection_foreign", "选择标记不是受控 JSON", stage="selection") from None
    if not isinstance(payload, dict) or set(payload) != _MARKER_KEYS:
        raise _error("selection_foreign", "选择标记字段不符合契约", stage="selection")
    if payload.get("scope") != REHEARSAL_CUTOVER_SCOPE or payload.get("version") != MARKER_VERSION:
        raise _error("selection_foreign", "选择标记不属于本演练", stage="selection")
    if payload.get("owner") != owner_token:
        raise _error("selection_foreign", "选择标记归属不匹配", stage="selection")
    name = payload.get("slot")
    if not isinstance(name, str) or _SLOT_NAME.fullmatch(name) is None:
        raise _error("selection_foreign", "选择标记目标名非法", stage="selection")
    return payload


def _require_written_selection(written: RehearsalSlot | None, target: RehearsalSlot) -> None:
    if written is None or written.name != target.name or written.profile_id != target.profile_id:
        raise _error("switch_verify_failed", "切换后标记未指向目标", stage="verify")


def _verified_slot(rehearsal: RehearsalRoot, name: str) -> RehearsalSlot:
    """Require an issued slot and unchanged identities before reading content."""
    _require_issued_slot(rehearsal, name)
    slot = _inspect_slot(rehearsal, name)
    _require_issued_slot(rehearsal, name)
    return slot


def _inspect_slot(rehearsal: RehearsalRoot, name: str) -> RehearsalSlot:
    """Read the slot's files and current profile facts without issuing it."""
    slot = _slot_directory(rehearsal.root, name)
    if not slot.is_dir() or slot.is_symlink():
        raise _error("slot_invalid", "演练槽位不存在或不是目录", stage="slot")
    metadata = _read_json(slot / SLOT_FILE, "slot_invalid", "槽位缺少受控元数据", stage="slot")
    if set(metadata) != _SLOT_KEYS:
        raise _error("slot_invalid", "槽位元数据字段不符合契约", stage="slot")
    if (
        metadata.get("scope") != REHEARSAL_SLOT_SCOPE
        or metadata.get("version") != ROOT_VERSION
        or metadata.get("owner") != rehearsal.token
    ):
        raise _error("slot_invalid", "槽位不属于本演练", stage="slot")
    profile = slot / SAME_PROFILE_DIRECTORY
    if not profile.is_dir() or profile.is_symlink():
        raise _error("slot_profile_invalid", "槽位 profile 缺失", stage="slot")
    inspection = _inspect_profile(profile)
    profile_id = _manifest_profile_id(profile / CONFIG_MANIFEST_NAME)
    if inspection.state is not StorageState.CURRENT or profile_id != metadata.get("profile_id"):
        raise _error("slot_profile_invalid", "槽位 profile 不是 CURRENT", stage="slot")
    return RehearsalSlot(
        name=name,
        root=rehearsal.root,
        config_home=profile,
        data_home=profile,
        profile_id=profile_id,
        orders=_read_orders(profile),
    )


def _slot_identities(root: Path, name: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """Read the slot directory and inner profile directory identities."""
    slot = _slot_directory(root, name)
    profile = slot / SAME_PROFILE_DIRECTORY
    try:
        slot_info = os.lstat(slot)
        profile_info = os.lstat(profile)
    except OSError:
        raise _error("slot_invalid", "演练槽位身份无法读取", stage="slot") from None
    return (
        (slot_info.st_dev, slot_info.st_ino),
        (profile_info.st_dev, profile_info.st_ino),
    )


def _require_issued_slot(rehearsal: RehearsalRoot, name: str) -> None:
    """Refuse a slot not issued at its current directory identities.

    Runs before any SQLite or manifest read. The copyable ``.slot.json`` receipt
    is not a credential. Only a slot whose name and two directory identities
    were recorded by :func:`restore_rehearsal_slot` in this process can be
    selected. A copy under another name, a same-name replacement and a swapped
    inner profile directory are all refused before the marker is touched.
    """
    slot = _slot_directory(rehearsal.root, name)
    try:
        info = os.lstat(slot)
    except OSError:
        raise _error("slot_invalid", "演练槽位不存在", stage="slot") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise _error("slot_invalid", "演练槽位不是目录", stage="slot")
    issued = _SLOT_ISSUED.get((rehearsal.token, name))
    if issued is None:
        raise _error(
            "slot_unissued",
            "槽位不是本进程恢复入口签发，拒绝切换",
            stage="slot",
        )
    observed = _slot_identities(rehearsal.root, name)
    if observed != issued:
        raise _error(
            "slot_replaced",
            "槽位目录或内部 profile 在创建后被复制/替换，拒绝切换",
            stage="slot",
        )


def _inspect_profile(profile: Path) -> StorageInspection:
    try:
        return require_current_profile(
            profile / DATABASE_FILE_NAME,
            config_manifest_path=profile / CONFIG_MANIFEST_NAME,
            data_manifest_path=profile / DATA_MANIFEST_NAME,
            config_dir=profile,
            data_home=profile,
        )
    except (ProfileError, OSError, ValueError):
        raise _error("slot_profile_invalid", "槽位 profile 无法核验", stage="slot") from None


def _manifest_profile_id(path: Path) -> str:
    payload = _read_json(path, "slot_profile_invalid", "槽位清单不可读", stage="slot")
    value = payload.get("profile_id")
    return value if isinstance(value, str) and value else ""


def _read_orders(profile: Path) -> tuple[tuple[object, ...], ...]:
    try:
        with closing(open_read_only_database(profile / DATABASE_FILE_NAME)) as connection:
            rows = connection.execute(
                "SELECT portfolio_id, asset, side, shares, qtoid FROM orders ORDER BY qtoid"
            ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        raise _error("business_rows_unreadable", "槽位业务行不可读", stage="verify") from None
    return tuple(tuple(row) for row in rows)


def _publish_marker(
    rehearsal: RehearsalRoot,
    slot: RehearsalSlot,
    *,
    before_replace: Callable[[], None] | None = None,
) -> _marker_io.PublishedReceipt:
    """Publish the marker; ``before_replace`` is a final non-atomic re-check.

    It runs after the temporary file is synced and just before the replace; on
    failure only this run's temporary file is removed.
    """
    payload = _marker_io.encode(
        {
            "scope": REHEARSAL_CUTOVER_SCOPE,
            "version": MARKER_VERSION,
            "owner": rehearsal.token,
            "slot": slot.name,
            "profile_id": slot.profile_id,
        }
    )
    try:
        identity = _atomic_write(
            rehearsal.root / MARKER_FILE,
            payload,
            rehearsal.token,
            before_replace=before_replace,
        )
    except _marker_io.PublishUnconfirmed as error:
        raise _marker_io.MarkerUnconfirmed(
            _marker_io.PublishedReceipt(error.identity, payload)
        ) from None
    return _marker_io.PublishedReceipt(identity, payload)


_ROLLBACK_RESULTS = {
    "confirmed": ("switch_rolled_back", "已恢复并重读核实旧选择 {previous}"),
    "durability_unconfirmed": (
        "rollback_durability_unconfirmed",
        "回滚标记已替换但目录持久性未确认，当前可读标记为 {actual}；不得视为已证实恢复",
    ),
    "uncertain": (
        "rollback_uncertain",
        "回滚后无法重读核实，当前可读标记为 {actual}；状态不确定",
    ),
    "failed": ("rollback_failed", "回滚标记未能发布，当前可读标记为 {actual}"),
    "refused": (
        "rollback_refused",
        "旧目标不可重新核验或现场已被替换；拒绝回滚并保留现场，当前可读标记为 {actual}",
    ),
}


def _switch_failure(
    rehearsal: RehearsalRoot,
    previous: RehearsalSlot | None,
    target: RehearsalSlot,
    receipt: _marker_io.PublishedReceipt,
    *,
    trigger_code: str,
    trigger_detail: str,
) -> RehearsalCutoverError:
    """Turn a post-publish failure into a structured refusal with recovery state."""
    prefix = f"切换后失败（{trigger_code}：{trigger_detail}），"
    if previous is None:
        actual = _observed_slot_name(rehearsal, receipt)
        return _error(
            "rollback_refused",
            prefix + f"没有已核验旧选择；拒绝回滚并保留现场，当前可读标记为 {actual}",
            stage="rollback",
            actual_slot=actual,
            recovery="refused",
        )
    outcome, after = _rollback_previous(rehearsal, previous, target, receipt)
    actual = _observed_slot_name(rehearsal, after)
    outcome = _downgrade_if_actual_disagrees(outcome, actual, previous.name)
    code, template = _ROLLBACK_RESULTS[outcome]
    detail = prefix + template.format(previous=previous.name, actual=actual)
    return _error(code, detail, stage="rollback", actual_slot=actual, recovery=outcome)


def _downgrade_if_actual_disagrees(outcome: str, actual: str, previous_name: str) -> str:
    """Never claim a recovered marker when the owned raw read differs."""
    if outcome in {"confirmed", "durability_unconfirmed"} and actual != previous_name:
        return "uncertain"
    return outcome


def _rollback_previous(
    rehearsal: RehearsalRoot,
    previous: RehearsalSlot,
    target: RehearsalSlot,
    receipt: _marker_io.PublishedReceipt,
) -> tuple[str, _marker_io.PublishedReceipt | None]:
    """Restore the old marker only while the current scene is still ours.

    Returns an outcome plus the receipt of the marker this run last published.
    A moved marker whose replacement holds identical bytes is refused because
    its inode differs; nothing outside the dedicated marker is ever written.
    """
    try:
        _require_owned_root(rehearsal)
        current = _read_receipt_payload(rehearsal, receipt)
    except RehearsalCutoverError:
        return "refused", receipt
    if current.get("slot") != target.name or current.get("profile_id") != target.profile_id:
        return "refused", receipt
    try:
        old = _verified_slot(rehearsal, previous.name)
    except RehearsalCutoverError:
        return "refused", receipt
    if old.profile_id != previous.profile_id or old.orders != previous.orders:
        return "refused", receipt

    def final_check() -> None:
        # Last look before the atomic replace: root ownership and the exact
        # marker this run published must still hold. This is a final check, not
        # an atomic compare-and-swap.
        _require_owned_root(rehearsal)
        _read_receipt_payload(rehearsal, receipt)

    try:
        old_receipt = _publish_marker(rehearsal, old, before_replace=final_check)
    except _marker_io.MarkerUnconfirmed as unconfirmed:
        return (
            "durability_unconfirmed"
            if _receipt_is_current(rehearsal, unconfirmed.receipt)
            else "uncertain"
        ), unconfirmed.receipt
    except RehearsalCutoverError:
        # The current marker or root changed during the old-slot check; the
        # temporary rollback file was removed and the foreign marker is intact.
        return "refused", receipt
    except OSError:
        return "failed", receipt
    try:
        restored = _read_published_selection(rehearsal, old_receipt)
    except RehearsalCutoverError:
        return "uncertain", old_receipt
    if (
        restored.name != previous.name
        or restored.profile_id != previous.profile_id
        or restored.orders != previous.orders
    ):
        return "uncertain", old_receipt
    return "confirmed", old_receipt


def _receipt_is_current(rehearsal: RehearsalRoot, receipt: _marker_io.PublishedReceipt) -> bool:
    try:
        _read_receipt_payload(rehearsal, receipt)
    except RehearsalCutoverError:
        return False
    return True


def _observed_slot_name(
    rehearsal: RehearsalRoot, receipt: _marker_io.PublishedReceipt | None
) -> str:
    """Best-effort slot name read only from the exact marker this run published.

    Never follows links, reads past ``_MARKER_MAX_BYTES`` or echoes a slot
    string unless the live marker is the receipt's regular inode with its exact
    bytes and a full valid contract; any doubt returns ``unknown``.
    """
    if receipt is None:
        return "unknown"
    try:
        _require_owned_root(rehearsal)
        payload = _read_receipt_payload(rehearsal, receipt)
    except RehearsalCutoverError:
        return "unknown"
    name = payload.get("slot")
    if not isinstance(name, str) or _SLOT_NAME.fullmatch(name) is None:
        return "unknown"
    return name


def _acquire_lock(rehearsal: RehearsalRoot) -> HeldLock:
    try:
        return hold_lock(rehearsal.root / LOCK_FILE, create=True)
    except LockBusy:
        raise _error("cutover_locked", "另一个切换操作持有演练锁", stage="lock") from None
    except LockUnavailable:
        raise _error("lock_unavailable", "演练锁无法安全获取", stage="lock") from None
    except ImportError:  # pragma: no cover - Windows has no fcntl in this slice
        raise _error("unsupported_platform", "当前平台没有可用的协作锁", stage="lock") from None


def _require_owned_root(rehearsal: RehearsalRoot) -> None:
    root = rehearsal.root
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise _error("root_invalid", "演练根不是显式目录", stage="root")
    try:
        external_runtime_path(root)
    except (OSError, RuntimeError, ValueError):
        raise _error("root_invalid", "演练根必须位于源码树之外", stage="root") from None
    _require_bound_identity(rehearsal)
    payload = _read_json(root / OWNER_FILE, "root_invalid", "演练根缺少归属凭证", stage="root")
    if set(payload) != _OWNER_KEYS or payload.get("scope") != REHEARSAL_ROOT_SCOPE:
        raise _error("root_invalid", "演练根归属凭证不符合契约", stage="root")
    if payload.get("version") != ROOT_VERSION or payload.get("token") != rehearsal.token:
        raise _error("root_invalid", "演练根不属于当前句柄", stage="root")


def _require_bound_identity(rehearsal: RehearsalRoot) -> None:
    """Require the root and its canonical ancestors to match creation identity.

    The process-local issuance table is the real credential: a copied tree has a
    different inode and is refused even when the copied owner JSON is
    byte-identical, and a hand-built handle was never issued a token. A replaced
    directory or a user-controlled ancestor link changes one of the recorded
    ``(path, st_dev, st_ino)`` triples and is refused instead of being re-adopted
    by path or token.
    """
    issued = _ISSUED.get(rehearsal.token)
    if issued is None:
        raise _error("root_replaced", "演练根凭证不是本进程创建的", stage="root")
    if issued != (rehearsal.identity, str(rehearsal.canonical)):
        raise _error("root_replaced", "演练根句柄与创建凭证不一致", stage="root")
    try:
        current = os.lstat(rehearsal.root)
        canonical = rehearsal.root.resolve()
    except (OSError, RuntimeError, ValueError):
        raise _error("root_replaced", "演练根身份无法重新核验", stage="root") from None
    if (current.st_dev, current.st_ino) != rehearsal.identity:
        raise _error("root_replaced", "演练根不是创建时的同一目录", stage="root")
    if canonical != rehearsal.canonical:
        raise _error("root_replaced", "演练根规范路径在创建后发生变化", stage="root")
    expected = rehearsal.ancestors
    actual = _ancestor_identities(canonical)
    if len(actual) != len(expected):
        raise _error("root_replaced", "演练根祖先链长度发生变化", stage="root")
    for recorded, observed in zip(expected, actual, strict=True):
        if recorded != observed:
            raise _error("root_replaced", "演练根祖先路径被替换或链接", stage="root")


def _ancestor_identities(root: Path) -> tuple[tuple[str, int, int], ...]:
    """Record ``(path, st_dev, st_ino)`` for every existing literal ancestor."""
    chain: list[tuple[str, int, int]] = []
    for parent in reversed(root.parents):
        try:
            info = os.lstat(parent)
        except OSError:
            raise _error("root_invalid", "演练根祖先路径无法核验", stage="root") from None
        if stat.S_ISLNK(info.st_mode) and not _is_platform_alias(parent):
            raise _error("root_invalid", "演练根祖先路径不能是用户链接", stage="root")
        chain.append((str(parent), info.st_dev, info.st_ino))
    return tuple(chain)


def _is_platform_alias(path: Path) -> bool:
    """Only privileged platform aliases may appear in the ancestor chain."""
    aliases = frozenset({"/tmp", "/var", "/etc", "/home"} if os.name != "nt" else ())
    return str(path) in aliases


def _parent_directory(value: str | Path) -> Path:
    try:
        candidate = Path(value).expanduser()
    except (RuntimeError, ValueError, OSError):
        raise _error("parent_invalid", "演练根父目录路径非法", stage="root") from None
    if "\x00" in str(value) or not candidate.is_absolute():
        raise _error("parent_invalid", "演练根父目录必须是显式绝对路径", stage="root")
    if any(part == ".." for part in candidate.parts):
        raise _error("parent_invalid", "演练根父目录不能包含 ..", stage="root")
    try:
        external_runtime_path(candidate)
    except (OSError, RuntimeError, ValueError):
        raise _error("parent_invalid", "演练根父目录必须位于源码树之外", stage="root") from None
    try:
        _ancestor_identities(candidate)
    except RehearsalCutoverError:
        raise _error("parent_invalid", "演练根祖先路径不能被用户链接替换", stage="root") from None
    if candidate.is_symlink() or not candidate.is_dir():
        raise _error("parent_invalid", "演练根父目录必须是既有目录", stage="root")
    return candidate


def _slot_directory(root: Path, name: str) -> Path:
    if not isinstance(name, str) or _SLOT_NAME.fullmatch(name) is None:
        raise _error("invalid_slot", "演练槽位名非法", stage="slot")
    candidate = root / name
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        raise _error("invalid_slot", "演练槽位路径无法解析", stage="slot") from None
    if resolved.parent != root.resolve() or candidate.is_symlink():
        raise _error("invalid_slot", "演练槽位必须位于演练根内", stage="slot")
    return candidate


def _atomic_write(
    path: Path,
    payload: bytes,
    token: str,
    *,
    before_replace: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Publish ``payload`` atomically and return the created file identity."""
    return _marker_io.atomic_write(
        path,
        payload,
        token,
        write_all=_write_all,
        fsync_directory=_fsync_directory,
        remove_owned=_marker_io.remove_owned,
        before_replace=before_replace,
    )


def _write_all(descriptor: int, data: bytes) -> None:
    """Patch seam: delegate the bounded write loop to the marker IO module."""
    _marker_io.write_all(descriptor, data)


def _fsync_directory(directory: Path) -> None:
    """Patch seam: delegate directory fsync to the marker IO module."""
    _marker_io.fsync_directory(directory)


def _read_json(path: Path, code: str, detail: str, *, stage: str) -> dict[str, object]:
    payload = _marker_io.load_json(path, max_bytes=_JSON_MAX_BYTES)
    if payload is None:
        raise _error(code, detail, stage=stage)
    return payload


def _error(
    code: str,
    detail: str,
    *,
    stage: str,
    actual_slot: str | None = None,
    recovery: str | None = None,
) -> RehearsalCutoverError:
    return RehearsalCutoverError(
        StorageState.UNKNOWN,
        detail,
        stage=stage,
        code=code,
        actual_slot=actual_slot,
        recovery=recovery,
    )


__all__ = [
    "CutoverSelection",
    "REHEARSAL_CUTOVER_SCOPE",
    "RehearsalCutoverError",
    "RehearsalRoot",
    "RehearsalSlot",
    "create_rehearsal_root",
    "read_rehearsal_selection",
    "restore_rehearsal_slot",
    "select_rehearsal_slot",
]
