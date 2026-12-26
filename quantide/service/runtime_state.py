"""Durable runtime specifications and restart restoration."""

from __future__ import annotations

import datetime
import json
import uuid
from _thread import RLock
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from loguru import logger

from quantide.config.features import (
    is_live_mode,
    require_live_trading,
    supports_live_trading,
)
from quantide.config.paths import get_strategy_runtime_state_path
from quantide.core.atomic_files import write_json
from quantide.core.enums import BrokerKind
from quantide.core.intervals import normalize_interval
from quantide.service.backtest_params import resolve_fee_config
from quantide.service.data_gaps import ADJUSTMENT_GAP_EVENT_TARGET
from quantide.service.runtime_models import StrategyRuntime

if TYPE_CHECKING:
    from quantide.service.registry import BrokerRegistry


def _is_legacy_adjustment_gap_event(event: dict[str, Any]) -> bool:
    """Identify old per-asset daily_bars missing_adj_factor risk events."""
    if str(event.get("scope") or "") != "system":
        return False
    target_id = str(event.get("target_id") or "")
    parts = target_id.split(":")
    if len(parts) != 6 or parts[:3] != ["data", "gap", "daily_bars"] or not parts[5]:
        return False
    try:
        datetime.date.fromisoformat(parts[3])
        datetime.date.fromisoformat(parts[4])
    except ValueError:
        return False
    return "missing_adj_factor" in str(event.get("message") or "")


def _resolve_runtime_account(
    self: RuntimeStatePersistence, spec: dict[str, Any]
) -> tuple[str, str, Any]:
    """Validate the edition and resolve the persisted runtime account."""
    if is_live_mode(spec.get("mode")):
        require_live_trading()
    if self._registry is None:
        raise RuntimeError("registry 未初始化")
    account_kind = str(spec.get("account_kind") or "")
    portfolio_id = str(spec.get("portfolio_id") or "")
    broker = None
    if account_kind == "gateway":
        broker = self._gateway_broker
    if broker is None:
        broker = self._registry.get(account_kind, portfolio_id)
    if broker is None:
        raise RuntimeError(f"账户不存在: {account_kind}:{portfolio_id}")
    if "interval" not in spec or not str(spec.get("interval") or "").strip():
        raise RuntimeError("持久化运行时缺少不可变策略周期")
    return account_kind, portfolio_id, broker


def _restore_paper_fees(account_kind: str, broker: Any, spec: dict[str, Any]) -> None:
    """Restore paper fees from the unified fee resolver (N-6, R-04)."""
    if account_kind == BrokerKind.SIMULATION.value:
        port = getattr(broker, "port", None)
        apply_fee_config = getattr(port, "apply_fee_config", None)
        if callable(apply_fee_config):
            fees = resolve_fee_config(dict(spec.get("config") or {}))
            apply_fee_config(
                commission=fees["commission"],
                stamp_tax=fees["stamp_duty"],
                transfer_fee=fees["transfer_fee"],
                min_commission=fees["min_commission"],
                slippage=fees["slippage"],
            )


def _compute_live_gate_fingerprint(
    strategy_name: str,
    config: dict[str, Any],
) -> tuple[str, str]:
    """Return the current structural implementation identity for a restart.

    This is the qualification fingerprint (strategy implementation + external
    custom factor sources only), not the run identity.  It is independent of the
    chosen range, capital, fees, ordinary parameters and refreshed data, so a
    deploy-time snapshot remains comparable across those legal changes.
    """
    from quantide.service import strategy_gate as sg
    from quantide.service.strategy_qualification import qualification_for
    from quantide.service.strategy_wind_tunnel import SimulationGateError

    try:
        strategy_cls = sg.resolve_strategy(strategy_name)
    except ValueError as exc:
        logger.warning("restart gate: strategy not found {}: {}", strategy_name, exc)
        raise SimulationGateError(
            f"找不到策略「{strategy_name}」，无法启动这个仿真。请确认策略文件还在，然后重新扫描策略。"
        ) from exc
    verdict = qualification_for(strategy_cls, config=config)
    return verdict.fingerprint, verdict.strategy_id


def _gate_refusal(message: str, detail: str) -> NoReturn:
    """Log the technical reason for operators and raise the user-facing refusal."""
    from quantide.service.strategy_wind_tunnel import SimulationGateError

    logger.warning("restart gate refused: {} ({})", detail, message)
    raise SimulationGateError(message)


def _is_release_builtin(strategy_cls: Any, verdict: Any) -> bool:
    """Whether release trust, not a run-time record, qualifies this implementation.

    A shipped built-in strategy using only built-in factors is qualified by the
    release/CI gate, never by a particular local run.  When the framework is
    upgraded its qualification fingerprint changes (the framework version is
    part of it), so matching the deploy-time fingerprint would wrongly block a
    strategy the release still guarantees.  User strategies and built-ins that
    pull in external custom factors keep the strict fingerprint comparison.
    """
    from quantide.service.strategy_origin import classify_origin
    from quantide.service.strategy_qualification import RELEASE_QUALIFIED

    return (
        bool(getattr(verdict, "qualified", False))
        and str(getattr(verdict, "status", "")) == RELEASE_QUALIFIED
        and not tuple(getattr(verdict, "external_factors", ()) or ())
        and classify_origin(strategy_cls).builtin
    )


def _check_gate_record(
    *,
    strategy_cls: Any,
    verdict: Any,
    release_builtin: bool,
    gate_fingerprint: str,
    gate_snapshot: Any,
) -> None:
    """Refuse when the persisted record is inconsistent or missing (user code)."""
    from quantide.service import strategy_gate as sg

    recorded = str(gate_fingerprint or "").strip()
    snapshot = gate_snapshot if isinstance(gate_snapshot, dict) else {}
    snapshot_fp = str(snapshot.get("fingerprint") or "").strip()
    expected_id = sg._strategy_id(strategy_cls)
    snapshot_id = str(snapshot.get("strategy_id") or "").strip()
    if snapshot_id and snapshot_id != expected_id:
        _gate_refusal(
            "这个仿真对应的策略和之前不一样了，暂时不能启动。请在「交易(仿真)」页面重新转入仿真。",
            f"snapshot strategy_id {snapshot_id!r} != {expected_id!r}",
        )
    if recorded and snapshot_fp and snapshot_fp != recorded:
        _gate_refusal(
            "这个仿真记录的启动信息和之前保存的不一致，暂时不能启动。请在策略列表重新转入仿真。",
            f"snapshot/record mismatch recorded={recorded!r} snapshot={snapshot_fp!r}",
        )
    if release_builtin:
        return
    if not recorded or not snapshot_fp:
        _gate_refusal(
            "这个仿真记录的信息不完整，暂时不能启动。请在策略列表重新做一次策略验证后再试。",
            f"missing gate record recorded={recorded!r} snapshot={snapshot_fp!r}",
        )
    if verdict.fingerprint != recorded:
        _gate_refusal(
            "策略或自定义因子的内容和上次验证时不一样了，需要重新做一次策略验证后才能继续。",
            f"fingerprint changed recorded={recorded} current={verdict.fingerprint}",
        )


def _verify_deployed_gate_fast(
    *,
    strategy_name: str,
    config: dict[str, Any],
    gate_fingerprint: str,
    gate_snapshot: dict[str, Any],
) -> None:
    """Re-verify qualification, persisted structural identity and execution legality.

    Restart is gated by the implementation's qualification (never an exact-run
    S1–S5 report), a structural-identity checksum that must agree with both the
    saved ``gate_fingerprint`` and the persisted snapshot, and the *same*
    execution-legality check the deploy path applies.  The strict snapshot check
    is kept for user strategies and for built-ins that use external custom
    factors; a release-qualified built-in using only built-in factors is trusted
    by release, so a framework upgrade or a legacy spec without a recorded
    snapshot does not block it.  Changing a legal range, capital, fees, ordinary
    parameters or refreshing market data is still allowed.
    """
    from quantide.service import strategy_gate as sg
    from quantide.service.strategy_qualification import qualification_for
    from quantide.service.strategy_wind_tunnel import SimulationGateError

    try:
        strategy_cls = sg.resolve_strategy(strategy_name)
    except ValueError as exc:
        logger.warning("restart gate: strategy not found {}: {}", strategy_name, exc)
        raise SimulationGateError(
            f"找不到策略「{strategy_name}」，无法启动这个仿真。请确认策略文件还在，然后重新扫描策略。"
        ) from exc
    verdict = qualification_for(strategy_cls, config=config)
    release_builtin = _is_release_builtin(strategy_cls, verdict)
    _check_gate_record(
        strategy_cls=strategy_cls,
        verdict=verdict,
        release_builtin=release_builtin,
        gate_fingerprint=gate_fingerprint,
        gate_snapshot=gate_snapshot,
    )
    if not verdict.qualified:
        _gate_refusal(
            f"策略「{verdict.strategy_id}」还没有通过策略验证，暂时不能启动仿真。{verdict.reason}",
            f"qualification status={verdict.status} reason={verdict.reason}",
        )
    gap = sg.paper_execution_gap(strategy_cls, config)
    if gap is not None:
        _gate_refusal(
            f"策略的回测成交方式和仿真不一致，暂时不能启动：{gap}",
            f"paper_execution_gap: {gap}",
        )


def _runtime_from_spec(spec: dict[str, Any]) -> StrategyRuntime:
    """Build the in-memory row shown for a persisted non-running spec."""
    reason = str(spec.get("block_reason") or spec.get("error") or "")
    return StrategyRuntime(
        runtime_id=str(spec.get("runtime_id") or ""),
        mode=str(spec.get("mode") or ""),
        strategy_name=str(spec.get("strategy_name") or ""),
        strategy_id=str(spec.get("strategy_id") or ""),
        portfolio_id=str(spec.get("portfolio_id") or ""),
        account_kind=str(spec.get("account_kind") or ""),
        status=str(spec.get("status") or "blocked"),
        config=dict(spec.get("config") or {}),
        interval=str(spec.get("interval") or "1d"),
        source_backtest_portfolio_id=str(spec.get("source_backtest_portfolio_id") or ""),
        symbols=list(spec.get("symbols") or []),
        principal=float(spec.get("principal") or 0.0),
        error=reason,
    )


class RuntimeStatePersistence:
    """Durable runtime specifications and restart restoration."""

    if TYPE_CHECKING:
        _lock: RLock
        _registry: BrokerRegistry | None
        _gateway_broker: Any
        _market_data: Any
        _strategy_runtimes: dict[str, StrategyRuntime]
        _runtime_specs: dict[str, dict[str, Any]]
        _blocked_accounts: dict[str, dict[str, Any]]
        _blocked_strategies: dict[str, dict[str, Any]]
        _risk_events: list[dict[str, Any]]
        _data_missing_alarms: set[str]
        _deploy_locks: dict[tuple[str, str], Any]

        def get_backtest_run_or_resolve(self, portfolio_id: str) -> Any: ...

        def _require_simulation_gate(self, run: Any, config: dict[str, Any] | None) -> Any: ...

        def record_system_event(
            self,
            *,
            title: str,
            message: str,
            severity: str = "warning",
            blocked: bool = True,
            target_id: str = "system",
        ) -> None: ...
        def _start_strategy_runtime(
            self,
            mode: str,
            strategy_name: str,
            config: dict[str, Any],
            broker: Any,
            portfolio_id: str,
            source_backtest_portfolio_id: str,
            account_kind: str,
            interval: str,
            market_data: Any,
            principal: float = 0.0,
            runtime_id: str | None = None,
            strategy_id: str | None = None,
            persist: bool = True,
            **gate_meta: Any,
        ) -> StrategyRuntime: ...

    def _state_file(self) -> Path:
        return get_strategy_runtime_state_path()

    def _save_specs(self) -> None:
        with self._lock:
            file_path = self._state_file()
            file_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "strategy_runtimes": list(self._runtime_specs.values()),
                "blocked_accounts": list(self._blocked_accounts.values()),
                "blocked_strategies": list(self._blocked_strategies.values()),
                "risk_events": self._risk_events[:100],
            }
            write_json(file_path, payload)

    def _load_specs(self) -> None:
        file_path = self._state_file()
        if not file_path.exists():
            return
        try:
            payload = json.loads(file_path.read_text(encoding="utf-8"))
            items = payload.get("strategy_runtimes") or []
            mapping: dict[str, dict[str, Any]] = {}
            for item in items:
                runtime_id = str(item.get("runtime_id") or "")
                if runtime_id:
                    mapping[runtime_id] = item
            self._runtime_specs = mapping
            self._blocked_accounts = {
                str(item.get("target_id") or ""): item
                for item in payload.get("blocked_accounts") or []
                if str(item.get("target_id") or "")
            }
            self._blocked_strategies = {
                str(item.get("target_id") or ""): item
                for item in payload.get("blocked_strategies") or []
                if str(item.get("target_id") or "")
            }
            self._risk_events = [
                item for item in (payload.get("risk_events") or []) if isinstance(item, dict)
            ]
        except Exception as exc:
            raise RuntimeError(f"运行状态损坏，已阻止自动恢复；请检查并恢复 {file_path}") from exc

    def _restore_persisted_runtimes(self) -> None:
        for spec in list(self._runtime_specs.values()):
            status = str(spec.get("status") or "").lower()
            if status == "running":
                self._restore_one_runtime(spec)
            elif status in {"blocked", "stopped", "failed"}:
                self._ensure_persisted_row(spec)

    def _ensure_persisted_row(self, spec: dict[str, Any]) -> None:
        """Keep a non-running persisted spec visible in the runtime table.

        Without an in-memory row a blocked paper strategy disappears from the
        UI after restart, leaving no place to see its reason or restart it.
        """
        runtime_id = str(spec.get("runtime_id") or "")
        mode = str(spec.get("mode") or "")
        if mode == "backtest" or not runtime_id or runtime_id in self._strategy_runtimes:
            return
        self._strategy_runtimes[runtime_id] = _runtime_from_spec(spec)

    def _refuse_restoration(
        self, spec: dict[str, Any], block_scope: str, reason: str, event: dict[str, str]
    ) -> None:
        spec.update(status="blocked", block_scope=block_scope, block_reason=reason)
        if event["severity"] == "critical":
            spec["error"] = reason
        self._save_specs()
        self._record_risk_event(**event, blocked=True)

    def _edition_prevents_restoration(self, spec: dict[str, Any], runtime_id: str) -> bool:
        if not is_live_mode(spec.get("mode")) or supports_live_trading():
            return False
        reason = "CE edition 暂不支持实盘交易，未恢复该实盘运行时"
        self._refuse_restoration(
            spec,
            "edition",
            reason,
            {
                "scope": "system",
                "target_id": runtime_id,
                "title": "仿真未能自动恢复运行：实盘功能不可用",
                "message": reason,
                "severity": "critical",
            },
        )
        return True

    def _risk_prevents_restoration(self, spec: dict[str, Any], runtime_id: str) -> bool:
        from quantide.service.risk_programs import unavailable_risk_program_ids

        unavailable = unavailable_risk_program_ids(
            (spec.get("config") or {}).get("risk_programs") or [],
            frame_type=str(spec.get("interval") or "1d"),
        )
        if not unavailable:
            return False
        reason = "这个仿真用到的风控程序当前不可用：" + ", ".join(unavailable)
        self._refuse_restoration(
            spec,
            "strategy",
            reason,
            {
                "scope": "strategy",
                "target_id": runtime_id,
                "title": "仿真未能自动恢复运行：风控程序不可用",
                "message": f"这条仿真在程序重启后没有自动恢复运行。原因：{reason}",
                "severity": "critical",
            },
        )
        return True

    def _existing_block_prevents_restoration(self, spec: dict[str, Any], runtime_id: str) -> bool:
        account_key = self._account_key(
            str(spec.get("mode") or ""), str(spec.get("portfolio_id") or "")
        )
        account = self._blocked_accounts.get(account_key)
        strategy = self._blocked_strategies.get(runtime_id)
        if account is None and strategy is None:
            return False
        scope = "account" if account is not None else "strategy"
        reason = str((account if account is not None else strategy or {}).get("reason") or "")
        self._refuse_restoration(
            spec,
            scope,
            reason,
            {
                "scope": scope,
                "target_id": account_key if scope == "account" else runtime_id,
                "title": "仿真未能自动恢复运行：仍在风控封锁中",
                "message": (
                    "这条仿真在程序重启后没有自动恢复运行，因为账户或策略仍处于风控封锁："
                    f"{reason or '请到「运行保障」确认解除'}"
                ),
                "severity": "warning",
            },
        )
        return True

    def _handle_restore_failure(
        self, spec: dict[str, Any], runtime_id: str, exc: Exception
    ) -> None:
        from quantide.service.strategy_wind_tunnel import SimulationGateError

        if isinstance(exc, SimulationGateError):
            self._refuse_restoration(
                spec,
                "gate",
                str(exc),
                {
                    "scope": "strategy",
                    "target_id": runtime_id,
                    "title": "仿真未能自动恢复运行",
                    "message": f"这条仿真在程序重启后没有自动恢复运行。原因：{exc}",
                    "severity": "critical",
                },
            )
        else:
            spec.update(status="failed", error=str(exc))
            self._save_specs()
            self._record_risk_event(
                scope="system",
                target_id=runtime_id,
                title="重启恢复失败",
                message=f"运行时 {runtime_id} 在重启恢复时失败：{exc}",
                severity="critical",
                blocked=False,
            )
        self._ensure_persisted_row(spec)

    def _restore_one_runtime(self, spec: dict[str, Any]) -> None:
        runtime_id = str(spec.get("runtime_id") or "")
        if spec.get("mode") == "backtest":
            if spec.get("status") in {"pending", "running", "stopping"}:
                spec.update(status="interrupted", error="服务重启中断回测，请重新运行")
                self._save_specs()
            return
        checks = (
            self._edition_prevents_restoration,
            self._risk_prevents_restoration,
            self._existing_block_prevents_restoration,
        )
        for check in checks:
            if check(spec, runtime_id):
                self._ensure_persisted_row(spec)
                return
        try:
            self._start_from_spec(spec)
        except Exception as exc:
            self._handle_restore_failure(spec, runtime_id, exc)
            return
        self._record_risk_event(
            scope="system",
            target_id=runtime_id,
            title="重启恢复完成",
            message=f"重启恢复已重新启动运行时 {runtime_id}。",
            severity="info",
            blocked=False,
        )

    def _account_key(self, mode: str, portfolio_id: str) -> str:
        return f"{'live' if is_live_mode(mode) else mode}:{portfolio_id}"

    def _account_key_for_runtime(self, runtime: StrategyRuntime) -> str:
        return self._account_key(runtime.mode, runtime.portfolio_id)

    def _apply_runtime_block(self, runtime: StrategyRuntime, reason: str) -> None:
        if runtime.stop_event is not None:
            runtime.stop_event.set()
        runtime.status = "blocked"
        runtime.error = reason
        runtime.updated_at = datetime.datetime.now()
        getattr(self, "_data_missing_alarms", set()).discard(f"strategy_data:{runtime.runtime_id}")
        try:
            from quantide.service.strategy_tasks import strategy_task_manager

            strategy_task_manager.detach(runtime.runtime_id)
        except Exception:
            pass

    def _sync_strategy_data_alarm(self, runtime: StrategyRuntime, missing: bool) -> None:
        """策略行情缺失/恢复时写系统风险事件（避免静默跳过选股）。"""
        target = f"strategy_data:{runtime.runtime_id}"
        if missing and target not in self._data_missing_alarms:
            self._data_missing_alarms.add(target)
            self.record_system_event(
                title="策略行情缺失",
                message=(
                    f"{runtime.strategy_name or runtime.runtime_id} 今日行情/覆盖不足，已跳过选股。"
                ),
                severity="critical",
                blocked=True,
                target_id=target,
            )
        elif not missing and target in self._data_missing_alarms:
            self._data_missing_alarms.discard(target)
            self.record_system_event(
                title="策略行情恢复",
                message=f"{runtime.strategy_name or runtime.runtime_id} 行情已恢复。",
                severity="info",
                blocked=False,
                target_id=target,
            )

    def _record_risk_event(
        self,
        *,
        scope: str,
        target_id: str,
        title: str,
        message: str,
        severity: str,
        blocked: bool,
        action_href: str = "",
    ) -> None:
        now = datetime.datetime.now().isoformat(timespec="seconds")
        event: dict[str, Any] = {
            "event_id": uuid.uuid4().hex[:8],
            "scope": scope,
            "target_id": target_id,
            "title": title,
            "message": message,
            "severity": severity,
            "blocked": blocked,
            "created_at": now,
        }
        if action_href:
            event["action_href"] = action_href
        is_adjustment_summary = scope == "system" and target_id == ADJUSTMENT_GAP_EVENT_TARGET
        if is_adjustment_summary and not blocked:
            event["resolved_at"] = now
        with self._lock:
            if is_adjustment_summary:
                self._risk_events = [
                    item
                    for item in self._risk_events
                    if not (
                        str(item.get("scope") or "") == "system"
                        and str(item.get("target_id") or "") == target_id
                    )
                    and not _is_legacy_adjustment_gap_event(item)
                ]
            self._risk_events.insert(0, event)
            self._risk_events = self._risk_events[:100]
            self._save_specs()

    def _prepare_runtime_start(self, runtime_id: str) -> StrategyRuntime | dict[str, Any]:
        """Validate blocks and read spec snapshot under lock for ``start_strategy_runtime``."""
        with self._lock:
            current = self._strategy_runtimes.get(runtime_id)
            if current is not None and current.status in {"running", "stopping"}:
                return current
            block = self._blocked_strategies.get(runtime_id)
            if block is not None:
                self._record_risk_event(
                    scope="strategy",
                    target_id=runtime_id,
                    title="仿真未能启动：仍在风控封锁中",
                    message=(
                        "这条仿真当前处于风控封锁，没有启动："
                        f"{block.get('reason') or '请到「运行保障」确认解除'}"
                    ),
                    severity="critical",
                    blocked=True,
                )
                raise RuntimeError(f"策略运行时已被封锁: {runtime_id}")
            spec = self._runtime_specs.get(runtime_id)
            if spec is None:
                raise RuntimeError(f"策略运行时配置不存在: {runtime_id}")
            account_key = self._account_key(
                str(spec.get("mode") or ""), str(spec.get("portfolio_id") or "")
            )
            account_block = self._blocked_accounts.get(account_key)
            if account_block is not None:
                self._record_risk_event(
                    scope="account",
                    target_id=account_key,
                    title="仿真未能启动：账户仍在风控封锁中",
                    message=(
                        "这个仿真账户当前处于风控封锁，仿真没有启动："
                        f"{account_block.get('reason') or '请到「运行保障」确认解除'}"
                    ),
                    severity="critical",
                    blocked=True,
                )
                raise RuntimeError(f"账户已被封锁: {account_key}")
            return dict(spec)

    def _mark_runtime_status(
        self,
        runtime_id: str,
        *,
        status: str,
        block_scope: str = "",
        block_reason: str = "",
    ) -> None:
        with self._lock:
            spec = self._runtime_specs.get(runtime_id)
            if spec is not None:
                spec["status"] = status
                if block_scope:
                    spec["block_scope"] = block_scope
                    spec["block_reason"] = block_reason
                else:
                    spec.pop("block_scope", None)
                    spec.pop("block_reason", None)
                self._save_specs()
            runtime = self._strategy_runtimes.get(runtime_id)
            if runtime is not None:
                runtime.status = status
                runtime.error = block_reason if status == "blocked" else ""
                runtime.updated_at = datetime.datetime.now()

    @staticmethod
    def _gate_snapshot_from_verdict(verdict: Any, run: Any) -> dict[str, Any] | None:
        """Persist the structural identity verified at deploy, for restart integrity.

        The fingerprint is the implementation/qualification identity, not the run
        identity, so a restart re-verifies the same structural contract without an
        exact-run report.  The run's own range/preset are recorded as provenance.
        """
        fp = str(getattr(verdict, "fingerprint", "") or "")
        if not fp:
            return None
        return {
            "fingerprint": fp,
            "strategy_id": str(getattr(verdict, "strategy_id", "") or run.strategy_name),
            "preset_id": getattr(verdict, "preset_id", None) or (run.preset_id or None),
            "start": str(getattr(verdict, "start", "") or run.start_date),
            "end": str(getattr(verdict, "end", "") or run.end_date),
        }

    def _start_from_spec(self, spec: dict[str, Any]) -> StrategyRuntime:
        account_kind, portfolio_id, broker = _resolve_runtime_account(self, spec)
        interval = normalize_interval(spec["interval"])
        _restore_paper_fees(account_kind, broker, spec)
        return self._start_strategy_runtime(
            mode=str(spec.get("mode") or ""),
            strategy_name=str(spec.get("strategy_name") or ""),
            config=dict(spec.get("config") or {}),
            broker=broker,
            portfolio_id=portfolio_id,
            source_backtest_portfolio_id=str(spec.get("source_backtest_portfolio_id") or ""),
            account_kind=account_kind,
            interval=interval,
            market_data=self._market_data,
            principal=float(spec.get("principal") or 0),
            runtime_id=str(spec.get("runtime_id") or ""),
            strategy_id=str(spec.get("strategy_id") or ""),
            persist=False,
            gate_fingerprint=str(spec.get("gate_fingerprint") or ""),
            gate_snapshot=spec.get("gate_snapshot"),
        )

    def _store_runtime_entry(
        self,
        runtime: StrategyRuntime,
        persist: bool,
        gate_meta: dict[str, Any],
    ) -> None:
        with self._lock:
            self._strategy_runtimes[runtime.runtime_id] = runtime
            if not persist:
                return
            spec: dict[str, Any] = {
                "runtime_id": runtime.runtime_id,
                "mode": runtime.mode,
                "strategy_name": runtime.strategy_name,
                "strategy_id": runtime.strategy_id,
                "portfolio_id": runtime.portfolio_id,
                "source_backtest_portfolio_id": runtime.source_backtest_portfolio_id,
                "account_kind": runtime.account_kind,
                "status": "running",
                "config": runtime.config,
                "symbols": runtime.symbols,
                "principal": runtime.principal,
                "interval": runtime.interval,
            }
            if gate_meta.get("gate_fingerprint"):
                spec["gate_fingerprint"] = gate_meta["gate_fingerprint"]
            if gate_meta.get("gate_snapshot") is not None:
                spec["gate_snapshot"] = gate_meta["gate_snapshot"]
            self._runtime_specs[runtime.runtime_id] = spec
            self._save_specs()

    def _build_quotes(self, symbols: list[str], market_data: Any) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        if not symbols:
            symbols = ["000001.SZ"]
        if market_data is None:
            return result
        snaps = market_data.snapshot(symbols)
        for symbol in symbols:
            snap = snaps.get(symbol)
            if snap is None:
                continue
            result[symbol] = {
                "lastPrice": float(snap.price or 0),
                "open": float(snap.open or 0),
                "high": float(snap.high or 0),
                "low": float(snap.low or 0),
                "volume": float(snap.volume or 0),
                "amount": float(snap.amount or 0),
            }
        return result

    def _deploy_lock(self, mode: str, portfolio_id: str) -> Any:
        """Return the lock for one (mode, portfolio/runtime) pair (R-06, N-5)."""
        import threading

        with self._lock:
            locks = getattr(self, "_deploy_locks", None)
            if locks is None:
                locks = {}
                self._deploy_locks = locks
            return locks.setdefault((mode, portfolio_id), threading.Lock())

    def _require_restart_gate(
        self,
        mode: str,
        source_backtest_portfolio_id: str,
        config: dict[str, Any],
        *,
        strategy_name: str = "",
        strategy_id: str = "",
        interval: str = "",
        principal: float = 0.0,
        gate_fingerprint: str = "",
        gate_snapshot: dict[str, Any] | None = None,
    ) -> None:
        """Re-verify paper gate identity before start/resume without full wind tunnel (R-05)."""
        if mode != "paper":
            # CE refuses live trading via require_live_trading(); live gate deferred to v0.6.
            return
        from quantide.service.strategy_wind_tunnel import SimulationGateError

        source_id = str(source_backtest_portfolio_id or "").strip()
        try:
            self._verify_paper_restart_inputs(
                source_id=source_id,
                config=config,
                strategy_name=strategy_name,
                principal=principal,
                gate_fingerprint=gate_fingerprint,
                gate_snapshot=gate_snapshot,
            )
        except SimulationGateError as exc:
            self._record_risk_event(
                scope="strategy",
                target_id=f"paper:{source_id or strategy_id or strategy_name or 'unknown'}",
                title="仿真未能启动",
                message=str(exc),
                severity="critical",
                blocked=False,
            )
            raise

    def _verify_paper_restart_inputs(
        self,
        *,
        source_id: str,
        config: dict[str, Any],
        strategy_name: str,
        principal: float,
        gate_fingerprint: str,
        gate_snapshot: dict[str, Any] | None,
    ) -> None:
        from quantide.service.strategy_wind_tunnel import SimulationGateError

        if not source_id:
            raise SimulationGateError(
                "这个仿真缺少源回测记录，暂时不能启动。请先完成一次回测，再从回测报告转入仿真。"
            )
        if not str(gate_fingerprint or "").strip() or not isinstance(gate_snapshot, dict):
            # Legacy paper specs may predate the recorded gate data.  A shipped
            # built-in strategy is still release-qualified, so the fast verifier
            # accepts it; user and external-factor strategies keep refusing.
            logger.warning(
                "restart gate: legacy paper spec lacks gate record source_backtest={}",
                source_id,
            )
            gate_snapshot = gate_snapshot if isinstance(gate_snapshot, dict) else {}
        effective = dict(config or {})
        if "initial_cash" not in effective and principal > 0:
            effective["initial_cash"] = float(principal)
        resolved = strategy_name or str(gate_snapshot.get("strategy_id") or "")
        if not resolved:
            backtest = self.get_backtest_run_or_resolve(source_id)
            resolved = str(getattr(backtest, "strategy_name", "") or "")
        _verify_deployed_gate_fast(
            strategy_name=resolved,
            config=effective,
            gate_fingerprint=gate_fingerprint,
            gate_snapshot=gate_snapshot,
        )
