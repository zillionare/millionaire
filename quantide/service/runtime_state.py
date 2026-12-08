"""Durable runtime specifications and restart restoration."""

from __future__ import annotations

import datetime
import json
import uuid
from _thread import RLock
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from quantide.service.runtime_models import StrategyRuntime

if TYPE_CHECKING:
    from quantide.service.registry import BrokerRegistry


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


def _parse_snapshot_cutoffs(raw: Any) -> tuple[datetime.date | datetime.datetime, ...]:
    parsed: list[datetime.date | datetime.datetime] = []
    for item in raw or ():
        text = str(item or "").strip()
        if not text:
            continue
        if "T" in text or " " in text or len(text) > 10:
            parsed.append(datetime.datetime.fromisoformat(text))
        else:
            parsed.append(datetime.date.fromisoformat(text))
    return tuple(parsed)


def _parse_gate_snapshot_fields(
    gate_snapshot: dict[str, Any],
) -> tuple[
    datetime.date,
    datetime.date,
    tuple[datetime.date | datetime.datetime, ...],
    str,
    str | None,
]:
    from quantide.service.strategy_wind_tunnel import SimulationGateError

    start_text = str(gate_snapshot.get("start") or "")
    end_text = str(gate_snapshot.get("end") or "")
    data_hash = str(gate_snapshot.get("data_hash") or "")
    if not start_text or not end_text or not data_hash:
        raise SimulationGateError("门禁快照缺少起止日期或行情签名，请重新检验后再启动仿真")
    try:
        start = datetime.date.fromisoformat(start_text)
        end = datetime.date.fromisoformat(end_text)
        cutoffs = _parse_snapshot_cutoffs(gate_snapshot.get("cutoffs"))
    except ValueError as exc:
        raise SimulationGateError(f"门禁快照格式无效：{exc}") from exc
    preset_raw = gate_snapshot.get("preset_id")
    return start, end, cutoffs, data_hash, (str(preset_raw) if preset_raw else None)


def _compute_live_gate_fingerprint(
    strategy_name: str,
    config: dict[str, Any],
    gate_snapshot: dict[str, Any],
) -> tuple[str, str, str | None, str, str]:
    from quantide.service import strategy_gate as sg
    from quantide.service import strategy_wind_tunnel as swt

    snap = _parse_gate_snapshot_fields(gate_snapshot)
    try:
        strategy_cls = sg.resolve_strategy(strategy_name)
    except ValueError as exc:
        raise swt.SimulationGateError(
            f"找不到策略 {strategy_name}，无法核对仿真门禁：{exc}"
        ) from exc
    effective = sg.canonical_backtest_config(strategy_cls, config)
    features = sg.selected_features(strategy_cls, effective)
    intervals = sg.feature_intervals(features)
    scope = swt.TunnelScope(
        start=snap[0],
        end=snap[1],
        preset_id=snap[4],
        data_hash=snap[3],
        feature_ids=features,
        feature_intervals=intervals,
        feature_source_hashes=sg.feature_source_hashes(features),
        label_spec=sg.label_spec_for(strategy_cls, effective),
        alignment_rules=sg.alignment_rules_for(strategy_cls, snap[2], intervals),
        execution_spec=sg.execution_spec_for(strategy_cls, effective),
    )
    return (
        swt.scope_fingerprint(sg.declaration_for_config(strategy_cls, effective), scope),
        str(getattr(strategy_cls, "STRATEGY_ID", "") or strategy_cls.__name__),
        snap[4],
        snap[3],
        f"{snap[0].isoformat()}|{snap[1].isoformat()}",
    )


def _verify_deployed_gate_fast(
    *,
    strategy_name: str,
    config: dict[str, Any],
    gate_fingerprint: str,
    gate_snapshot: dict[str, Any],
) -> None:
    """Re-verify persisted gate fingerprint and PASS report without market replay (R-05).

    The implementation qualification is re-checked first as its own gate: a
    source/version/external-factor change blocks the restart even if the old run
    pointer still resolves.  The exact run identity then still has to hold its
    own current PASS report; qualification never stands in for that.
    """
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service.strategy_reports import load_report
    from quantide.service.strategy_wind_tunnel import SimulationGateError

    _verify_restart_qualification(strategy_name, config)
    live_fp, strategy_id, preset_id, data_hash, span = _compute_live_gate_fingerprint(
        strategy_name, config, gate_snapshot
    )
    if live_fp != gate_fingerprint:
        raise SimulationGateError(
            "策略源码、参数配置、外部因子或框架版本已变化，门禁指纹与部署时不一致；"
            "请重新运行 millionaire strategy check 后再启动仿真"
        )
    start_text, end_text = span.split("|", 1)
    report = load_report(
        strategy_id,
        preset_id=preset_id,
        start=start_text,
        end=end_text,
        fingerprint=live_fp,
    )
    if (
        report is None
        or str(report.get("fingerprint") or "") != live_fp
        or str(report.get("status") or "") != Status.PASS.value
        or str(report.get("data_hash") or "") != data_hash
    ):
        raise SimulationGateError(
            f"{strategy_id} 当前指纹缺少有效的 PASS 风洞报告，请重新完成风洞检验后再启动仿真"
        )


def _verify_restart_qualification(strategy_name: str, config: dict[str, Any]) -> None:
    """Re-check implementation qualification on restart; separate from the run PASS."""
    from quantide.service import strategy_gate as sg

    strategy_cls = sg.resolve_strategy(strategy_name)
    sg.require_implementation_qualified(strategy_cls, config)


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
            if str(spec.get("status") or "").lower() == "running":
                self._restore_one_runtime(spec)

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
                "title": "重启恢复阻止：实盘功能不可用",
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
        reason = "风险程序不可用/已阻止：" + ", ".join(unavailable)
        self._refuse_restoration(
            spec,
            "strategy",
            reason,
            {
                "scope": "strategy",
                "target_id": runtime_id,
                "title": "重启恢复阻止：风险程序不可用",
                "message": f"运行时 {runtime_id} 未恢复：{reason}",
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
                "title": "重启恢复跳过封锁运行时",
                "message": (
                    f"重启恢复时跳过运行时 {runtime_id}，因为{scope}仍被封锁："
                    f"{reason or '待确认解除'}"
                ),
                "severity": "warning",
            },
        )
        return True

    def _restore_one_runtime(self, spec: dict[str, Any]) -> None:
        from quantide.service.strategy_wind_tunnel import SimulationGateError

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
        if any(check(spec, runtime_id) for check in checks):
            return
        try:
            self._start_from_spec(spec)
            self._record_risk_event(
                scope="system",
                target_id=runtime_id,
                title="重启恢复完成",
                message=f"重启恢复已重新启动运行时 {runtime_id}。",
                severity="info",
                blocked=False,
            )
        except SimulationGateError as exc:
            self._refuse_restoration(
                spec,
                "gate",
                str(exc),
                {
                    "scope": "strategy",
                    "target_id": runtime_id,
                    "title": "重启恢复被门禁阻止",
                    "message": f"运行时 {runtime_id} 未自动恢复：{exc}",
                    "severity": "critical",
                },
            )
        except Exception as exc:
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
    ) -> None:
        event = {
            "event_id": uuid.uuid4().hex[:8],
            "scope": scope,
            "target_id": target_id,
            "title": title,
            "message": message,
            "severity": severity,
            "blocked": blocked,
            "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }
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
                    title="策略启动被阻止",
                    message=(
                        f"策略运行时 {runtime_id} 仍处于风控封锁："
                        f"{block.get('reason') or '待确认解除'}"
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
                    title="账户启动被阻止",
                    message=(
                        f"账户 {account_key} 仍处于风控封锁，无法恢复策略 {runtime_id}："
                        f"{account_block.get('reason') or '待确认解除'}"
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
            if spec is None:
                return
            spec["status"] = status
            if block_scope:
                spec["block_scope"] = block_scope
                spec["block_reason"] = block_reason
            else:
                spec.pop("block_scope", None)
                spec.pop("block_reason", None)
            self._save_specs()

    @staticmethod
    def _gate_snapshot_from_verdict(verdict: Any, run: Any) -> dict[str, Any] | None:
        fp = str(getattr(verdict, "fingerprint", "") or "")
        if not fp:
            return None
        return {
            "fingerprint": fp,
            "strategy_id": str(getattr(verdict, "strategy_id", "") or run.strategy_name),
            "preset_id": getattr(verdict, "preset_id", None) or (run.preset_id or None),
            "start": str(getattr(verdict, "start", "") or run.start_date),
            "end": str(getattr(verdict, "end", "") or run.end_date),
            "data_hash": str(getattr(verdict, "data_hash", "") or ""),
            "cutoffs": list(getattr(verdict, "cutoffs", ()) or ()),
            # Qualification identity is recorded as evidence but never replaces
            # the run fingerprint that the exact deploy identity still requires.
            "qualification_fingerprint": str(
                getattr(verdict, "qualification_fingerprint", "") or ""
            ),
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
                title="仿真启动被门禁阻止",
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
                "无法核对仿真门禁：缺少源回测 ID，请先完成回测与风洞检验后再启动"
            )
        if not str(gate_fingerprint or "").strip() or not isinstance(gate_snapshot, dict):
            raise SimulationGateError(
                "旧版仿真配置缺少门禁指纹，拒绝自动启动；请重新完成风洞检验并从回测转入仿真"
            )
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
