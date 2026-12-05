import asyncio
import datetime
import threading
import uuid
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from quantide.config.features import require_live_trading
from quantide.config.paths import get_backtest_log_path
from quantide.core.enums import BrokerKind, FrameType
from quantide.core.intervals import normalize_interval
from quantide.core.market_time import market_now
from quantide.core.ports.broker import BrokerPort
from quantide.core.runtime import RuntimeContext
from quantide.core.runtime.registration import register_port_backed_broker
from quantide.core.strategy import BaseStrategy, RiskStrategy, Strategy
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.sqlite import db
from quantide.service.backtest_options import resolve_execution_for_interval
from quantide.service.backtest_params import normalize_fee_keys
from quantide.service.backtest_restore import (
    new_backtest_run,
    persisted_backtest_interval,
    restored_backtest_config,
)
from quantide.service.discovery import strategy_loader
from quantide.service.factor_audit import feature_audit_binding
from quantide.service.registry import BrokerRegistry
from quantide.service.risk_programs import build_live_risk_strategies
from quantide.service.runtime_intents import RuntimeIntentExecution
from quantide.service.runtime_models import BacktestRun, StrategyRuntime, build_backtest_spec
from quantide.service.runtime_proxies import (
    NextOpenBarBrokerProxy,
    NextOpenBrokerProxy,
    StrategyBrokerProxy,
)
from quantide.service.runtime_risk import RuntimeRiskControls
from quantide.service.runtime_state import RuntimeStatePersistence
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_tracking import TrackingStore, tracking_store

if TYPE_CHECKING:
    from quantide.service.strategy_session import StrategySession


def _independent_strategy(strategy_cls: type[Strategy]) -> type[BaseStrategy]:
    """Only independent strategies have the on-bar lifecycle used by a runtime."""
    if isinstance(strategy_cls, type) and issubclass(strategy_cls, RiskStrategy):
        raise ValueError("风控策略不能作为独立策略运行")
    # Discovery admits independent BaseStrategy classes and risk classes;
    # callable test/extension factories are also supported at this boundary.
    return cast(type[BaseStrategy], strategy_cls)


def _validate_runtime_start(
    self: "StrategyRuntimeManager",
    strategy_name: str,
    config: dict[str, Any],
    interval: str,
    mode: str,
    portfolio_id: str,
    runtime_id: str,
    *,
    plan: Any | None = None,
) -> None:
    """Validate runtime start."""
    strategy_cls = strategy_loader.load_from_cache().get(strategy_name)
    if strategy_cls is not None:
        from quantide.service.runner import BacktestRunner

        BacktestRunner.validate_strategy_interval(strategy_cls, config, interval)
    if plan is None:
        resolve_execution_for_interval(config, strategy_cls, interval)
    account_key = self._account_key(mode, portfolio_id)
    account_block = self._blocked_accounts.get(account_key)
    if account_block is not None:
        self._record_risk_event(
            scope="account",
            target_id=account_key,
            title="运行时启动被阻止",
            message=f"账户 {account_key} 已被封锁，阻止启动运行时 {runtime_id}。",
            severity="critical",
            blocked=True,
        )
        raise RuntimeError(f"账户已被封锁: {account_key}")
    strategy_block = self._blocked_strategies.get(runtime_id)
    if strategy_block is not None:
        self._record_risk_event(
            scope="strategy",
            target_id=runtime_id,
            title="运行时启动被阻止",
            message=f"策略运行时 {runtime_id} 已被封锁，无法启动。",
            severity="critical",
            blocked=True,
        )
        raise RuntimeError(f"策略运行时已被封锁: {runtime_id}")


def _runtime_block_reason(
    account_block: dict[str, Any] | None,
    block_reason: str,
    blocked_scope: str,
    strategy_block: dict[str, Any] | None,
) -> tuple[str, str]:
    """Resolve the effective block scope and reason for one runtime row."""
    if account_block is not None:
        blocked_scope = "account"
        block_reason = str(account_block.get("reason") or "")
    elif strategy_block is not None:
        blocked_scope = "strategy"
        block_reason = str(strategy_block.get("reason") or "")
    return block_reason, blocked_scope


def _runtime_account_totals(portfolio_id: str) -> tuple[float, float, float, int, int]:
    """Read one runtime row's account numbers, defaulting to zero on any gap."""
    cash = mv = total = 0.0
    positions = orders = 0
    try:
        asset = db.get_asset(portfolio_id=portfolio_id)
        if asset is not None:
            cash = float(asset.cash)
            mv = float(asset.market_value)
            total = float(asset.total)
    except Exception:
        pass
    try:
        positions = db.get_positions(portfolio_id=portfolio_id).height
    except Exception:
        positions = 0
    try:
        orders = db.get_orders(portfolio_id=portfolio_id).height
    except Exception:
        orders = 0
    return cash, mv, total, positions, orders


class StrategyRuntimeManager(RuntimeRiskControls, RuntimeStatePersistence, RuntimeIntentExecution):
    def __init__(self, tracking: TrackingStore | None = None) -> None:
        self._tracking_store = tracking
        self._lock = threading.RLock()
        self._shutting_down = False
        self._account_runtimes: dict[str, StrategyRuntime] = {}
        self._strategy_runtimes: dict[str, StrategyRuntime] = {}
        self._backtest_runtimes: dict[str, BacktestRun] = {}
        self._backtest_history: dict[str, BacktestRun] = {}
        self._runtime_specs: dict[str, dict[str, Any]] = {}
        self._blocked_accounts: dict[str, dict[str, Any]] = {}
        self._blocked_strategies: dict[str, dict[str, Any]] = {}
        self._risk_events: list[dict[str, Any]] = []
        #: R-06: one deployment at a time per (mode, portfolio); the gate is slow
        #: enough that a double-click or retry could otherwise create two accounts.
        self._deploy_locks: dict[tuple[str, str], threading.Lock] = {}
        #: 已发出“策略行情缺失”告警的 runtime，用于恢复时消警
        self._data_missing_alarms: set[str] = set()
        self._runtime: RuntimeContext | None = None
        self._registry: BrokerRegistry | None = None
        self._adapters: Any = None
        self._market_data: Any = None
        self._gateway_broker: Any = None

    @property
    def tracking_store(self) -> TrackingStore:
        """Durable signal repository, injectable by SDK users and deterministic tests."""
        injected: TrackingStore | None = getattr(self, "_tracking_store", None)
        if injected is not None:
            return injected
        return cast(TrackingStore, tracking_store)

    def bootstrap_from_runtime(self, runtime: RuntimeContext) -> None:
        """使用正式 RuntimeContext 初始化运行时管理器。"""
        self._shutting_down = False
        self._runtime = runtime
        self._registry = runtime.registry
        self._adapters = runtime.adapters
        self._market_data = runtime.market_data
        self._gateway_broker = runtime.registry.get(BrokerKind.QMT, "gateway")
        registry = runtime.registry
        with self._lock:
            self._account_runtimes = {}
            for item in registry.list():
                kind = item["kind"]
                portfolio_id = item["id"]
                mode = "live" if kind == BrokerKind.QMT.value else "paper"
                runtime_id = f"{mode}:{portfolio_id}"
                self._account_runtimes[runtime_id] = StrategyRuntime(
                    runtime_id=runtime_id,
                    mode=mode,
                    strategy_name="",
                    strategy_id="",
                    portfolio_id=portfolio_id,
                    account_kind=kind,
                    status="idle",
                    config={},
                    broker=registry.get(kind, portfolio_id),
                )
        self._load_specs()
        self._restore_persisted_runtimes()

    def shutdown(self) -> None:
        """Quiesce workers while retaining running specifications for restart."""
        self._shutting_down = True
        workers = list(self._strategy_runtimes.values())
        for runtime in workers:
            if runtime.stop_event is not None:
                runtime.stop_event.set()
        for runtime in workers:
            if runtime.thread is not None and runtime.thread is not threading.current_thread():
                runtime.thread.join()
        self._save_specs()

    def create_backtest_runtime(
        self,
        portfolio_id: str,
        strategy_name: str,
        config: dict[str, Any],
        interval: str,
        start_date: str,
        end_date: str,
        initial_cash: float,
        save_logs: bool = False,
        benchmark: str = "",
        preset_id: str = "",
    ) -> None:
        interval = normalize_interval(interval)
        if interval not in {"1d", "30m", "1M"}:
            raise ValueError(f"不支持的策略周期: {interval!r}")
        config = self._validate_backtest_config(strategy_name, dict(config or {}), interval)
        run = new_backtest_run(
            portfolio_id,
            strategy_name,
            config,
            interval,
            start_date,
            end_date,
            initial_cash,
            save_logs=save_logs,
            benchmark=benchmark,
            preset_id=preset_id,
        )
        audit = feature_audit_binding(
            config,
            interval,
            strategy_name=strategy_name,
            start_date=start_date,
            end_date=end_date,
            run_id=run.runtime_id,
        )
        with self._lock:
            self._backtest_runtimes[portfolio_id] = run
            self._backtest_history[portfolio_id] = run
            self._runtime_specs[run.runtime_id] = build_backtest_spec(run, audit)
            self._save_specs()

    @staticmethod
    def _validate_backtest_config(
        strategy_name: str, config: dict[str, Any], interval: str
    ) -> dict[str, Any]:
        config = normalize_fee_keys(config)
        strategy_cls = strategy_loader.load_from_cache().get(strategy_name)
        if strategy_cls is not None:
            strategy_cls = _independent_strategy(strategy_cls)
        if "risk_programs" in config:
            from quantide.service.risk_programs import normalize_risk_programs

            config["risk_programs"] = normalize_risk_programs(
                config["risk_programs"], host_strategy_cls=strategy_cls, frame_type=interval
            )
        if strategy_cls is not None:
            from quantide.service.runner import BacktestRunner

            BacktestRunner.validate_strategy_interval(strategy_cls, config, interval)
        resolve_execution_for_interval(config, strategy_cls, interval)
        return config

    def complete_backtest_runtime(self, portfolio_id: str, error: str = "") -> None:
        with self._lock:
            run = self._backtest_history.get(portfolio_id)
            if run is not None:
                run.status = "failed" if error else "finished"
                run.error = error
                run.updated_at = datetime.datetime.now()
                spec = self._runtime_specs.get(run.runtime_id)
                if spec is not None:
                    spec["status"] = run.status
                    spec["error"] = run.error
                    self._save_specs()
            if portfolio_id in self._backtest_runtimes:
                del self._backtest_runtimes[portfolio_id]
        if error:
            self.record_system_event(
                title="回测运行失败",
                message=f"回测 {portfolio_id} 失败：{error}",
                severity="critical",
                blocked=True,
                target_id=f"backtest:{portfolio_id}",
            )

    def get_backtest_run(self, portfolio_id: str) -> BacktestRun | None:
        with self._lock:
            return self._backtest_history.get(portfolio_id)

    def get_backtest_run_or_resolve(self, portfolio_id: str) -> BacktestRun | None:
        """优先 in-memory history, 缺失时回退 _resolve_backtest_run (持久化恢复).

        #47/#49 followup2: 进程重启后 _backtest_history 为空, 报告页 / deploy modal
        仍需拿到恢复后的 run 才能正常渲染. 回退失败 (portfolio 不存在) 时返 None.
        """
        run = self.get_backtest_run(portfolio_id)
        if run is not None:
            return run
        try:
            return self._resolve_backtest_run(portfolio_id)
        except Exception:
            return None

    def remove_backtest_run(self, portfolio_id: str) -> None:
        """从内存中移除指定回测的运行记录。

        Args:
            portfolio_id: 组合 ID。
        """
        with self._lock:
            self._backtest_history.pop(portfolio_id, None)
            self._backtest_runtimes.pop(portfolio_id, None)

    def deploy_to_paper(
        self,
        portfolio_id: str,
        principal: float,
        registry: BrokerRegistry,
        market_data: Any,
        config: dict[str, Any] | None = None,
    ) -> StrategyRuntime:
        if not str(portfolio_id or "").strip():
            from quantide.service.strategy_wind_tunnel import SimulationGateError

            raise SimulationGateError("缺少源回测 ID，拒绝在无有效回测 PASS 时转入仿真")
        with self._deploy_lock("paper", portfolio_id):
            return self._deploy_to_paper_locked(
                portfolio_id, principal, registry, market_data, config
            )

    def _deploy_to_paper_locked(
        self,
        portfolio_id: str,
        principal: float,
        registry: BrokerRegistry,
        market_data: Any,
        config: dict[str, Any] | None,
    ) -> StrategyRuntime:
        run = self._resolve_backtest_run(portfolio_id)
        if run.status == "failed":
            raise RuntimeError(f"回测不可投放：{run.error or '回测已失败'}")
        existing = self.get_active_backtest_deployment(run.portfolio_id, "paper")
        if existing is not None:
            return existing
        effective_config = normalize_fee_keys(config if config is not None else run.config)
        self._validate_config_interval(effective_config, run.interval)
        verdict = self._require_simulation_gate(
            run, {**effective_config, "initial_cash": float(principal)}
        )
        account_id, handle = self._create_paper_handle(
            run.strategy_name, principal, effective_config, market_data
        )
        return self._start_strategy_runtime(
            mode="paper",
            strategy_name=run.strategy_name,
            config=effective_config,
            broker=handle,
            portfolio_id=account_id,
            source_backtest_portfolio_id=run.portfolio_id,
            account_kind=BrokerKind.SIMULATION.value,
            interval=run.interval,
            market_data=market_data,
            principal=principal,
            gate_verified=True,
            gate_fingerprint=str(getattr(verdict, "fingerprint", "") or ""),
            gate_snapshot=self._gate_snapshot_from_verdict(verdict, run),
        )

    def _create_paper_handle(
        self,
        strategy_name: str,
        principal: float,
        config: dict[str, Any],
        market_data: Any,
    ) -> tuple[str, Any]:
        from quantide.service.backtest_params import resolve_fee_config

        if self._runtime is None:
            raise RuntimeError("runtime 未初始化")
        account_id = f"paper-{strategy_name}-{uuid.uuid4().hex[:8]}"
        fees = resolve_fee_config(config)
        broker = PaperBroker.create(
            portfolio_id=account_id,
            portfolio_name=f"{strategy_name}-paper",
            principal=principal,
            commission=fees["commission"],
            stamp_tax=fees["stamp_duty"],
            transfer_fee=fees["transfer_fee"],
            min_commission=fees["min_commission"],
            slippage=fees["slippage"],
            auction_epsilon=fees["auction_epsilon"],
            market_data=market_data,
        )
        handle = register_port_backed_broker(
            registry=self._runtime.registry,
            adapters=self._runtime.adapters,
            port=cast(BrokerPort, broker),
            portfolio_id=account_id,
            kind=BrokerKind.SIMULATION,
            portfolio_name=f"{strategy_name}-paper",
            status=True,
            is_connected=True,
        )
        return account_id, handle

    def deploy_to_live(
        self,
        portfolio_id: str,
        account_id: str,
        registry: BrokerRegistry,
        market_data: Any,
        config: dict[str, Any] | None = None,
    ) -> StrategyRuntime:
        require_live_trading()  # CE refuses live trading; live gate deferred to v0.6.
        with self._deploy_lock("live", portfolio_id):
            run = self._resolve_backtest_run(portfolio_id)
            if run.status == "failed":
                raise RuntimeError(f"回测不可投放：{run.error or '回测已失败'}")
            existing = self.get_active_backtest_deployment(run.portfolio_id, "live")
            if existing is not None:
                return existing
            effective_config = normalize_fee_keys(config if config is not None else run.config)
            self._validate_config_interval(effective_config, run.interval)
            broker = self._gateway_broker
            if broker is None:
                raise RuntimeError("gateway broker 未初始化")
            return self._start_strategy_runtime(
                mode="live",
                strategy_name=run.strategy_name,
                config=effective_config,
                broker=broker,
                portfolio_id="gateway",
                source_backtest_portfolio_id=run.portfolio_id,
                account_kind="gateway",
                interval=run.interval,
                market_data=market_data,
                principal=0.0,
            )

    def stop_strategy_runtime(self, runtime_id: str) -> None:
        with self._lock:
            runtime = self._strategy_runtimes.get(runtime_id)
            if runtime is None:
                raise RuntimeError(f"策略运行时不存在: {runtime_id}")
            if runtime.stop_event is not None:
                runtime.stop_event.set()
            runtime.status = "stopping"
            runtime.updated_at = datetime.datetime.now()
            spec = self._runtime_specs.get(runtime_id)
            if spec is not None:
                spec["status"] = "stopped"
                self._save_specs()
        self._data_missing_alarms.discard(f"strategy_data:{runtime_id}")
        try:
            from quantide.service.strategy_tasks import strategy_task_manager

            strategy_task_manager.detach(runtime_id)
        except Exception as exc:
            logger.warning("策略任务卸载失败 {}: {}", runtime_id, exc)

    def start_strategy_runtime(self, runtime_id: str) -> StrategyRuntime:
        """Start or resume one strategy runtime under a single critical-section lock (N-5)."""
        from quantide.service.strategy_wind_tunnel import SimulationGateError

        with self._deploy_lock("runtime", runtime_id):
            prepared = self._prepare_runtime_start(runtime_id)
            if isinstance(prepared, StrategyRuntime):
                return prepared
            try:
                runtime = self._start_from_spec(prepared)
            except SimulationGateError as exc:
                self._mark_runtime_status(
                    runtime_id, status="blocked", block_scope="gate", block_reason=str(exc)
                )
                raise
            self._mark_runtime_status(runtime_id, status="running")
            return runtime

    def backtest_deployment_modes(self, portfolio_id: str) -> dict[str, dict[str, Any]]:
        """返回某个回测当前活跃的投放模式。

        Args:
            portfolio_id: 回测组合 ID。

        Returns:
            以模式为键的运行时摘要，仅包含当前仍处于活跃状态的 paper/live 运行时。
        """
        active_statuses = {"running", "stopping", "blocked"}
        result: dict[str, dict[str, Any]] = {}
        for row in self.list_runtime_rows():
            if str(row.get("source_backtest_portfolio_id") or "") != portfolio_id:
                continue
            mode = str(row.get("mode") or "")
            if mode not in {"paper", "live"}:
                continue
            if str(row.get("status") or "") not in active_statuses:
                continue
            result[mode] = row
        return result

    def get_active_backtest_deployment(
        self,
        portfolio_id: str,
        mode: str,
    ) -> StrategyRuntime | None:
        """获取某个回测在指定模式下的活跃运行时。"""
        active_statuses = {"running", "stopping", "blocked"}
        with self._lock:
            for runtime in self._strategy_runtimes.values():
                if runtime.mode != mode:
                    continue
                if runtime.source_backtest_portfolio_id != portfolio_id:
                    continue
                if runtime.status not in active_statuses:
                    continue
                return runtime
        return None

    def _runtime_to_row(self, runtime: StrategyRuntime) -> dict[str, Any]:
        cash, mv, total, positions, orders = _runtime_account_totals(runtime.portfolio_id)
        account_key = self._account_key_for_runtime(runtime)
        account_block = self._blocked_accounts.get(account_key)
        strategy_block = (
            self._blocked_strategies.get(runtime.runtime_id) if runtime.strategy_id else None
        )
        block_reason, blocked_scope = _runtime_block_reason(account_block, "", "", strategy_block)
        status = "blocked" if blocked_scope else runtime.status
        return {
            "runtime_id": runtime.runtime_id,
            "mode": runtime.mode,
            "portfolio_id": runtime.portfolio_id,
            "source_backtest_portfolio_id": runtime.source_backtest_portfolio_id,
            "strategy_name": runtime.strategy_name,
            "strategy_id": runtime.strategy_id,
            "status": status,
            "principal": runtime.principal,
            "cash": cash,
            "market_value": mv,
            "total": total,
            "positions": positions,
            "orders": orders,
            "updated_at": runtime.updated_at.strftime("%Y-%m-%d %H:%M:%S"),
            "error": runtime.error,
            "alert_text": block_reason or runtime.error,
            "blocked_scope": blocked_scope,
            "block_target": account_key if blocked_scope == "account" else runtime.runtime_id,
            "can_stop": bool(runtime.strategy_id)
            and runtime.status in {"running", "stopping"}
            and not blocked_scope,
            "can_start": bool(runtime.strategy_id)
            and runtime.status in {"stopped", "failed"}
            and not blocked_scope,
            "can_block_account": not runtime.strategy_id and not blocked_scope,
            "can_unblock_account": not runtime.strategy_id and blocked_scope == "account",
            "can_block_strategy": bool(runtime.strategy_id) and not blocked_scope,
            "can_unblock_strategy": bool(runtime.strategy_id) and blocked_scope == "strategy",
        }

    def _load_persisted_spec(self, runtime_id: str) -> dict[str, Any] | None:
        with self._lock:
            if not self._runtime_specs and self._state_file().exists():
                self._load_specs()
            return self._runtime_specs.get(runtime_id)

    def _resolve_backtest_run(self, portfolio_id: str) -> BacktestRun:
        run = self.get_backtest_run(portfolio_id)
        if run is not None:
            return run
        portfolio = db.get_portfolio(portfolio_id)
        if portfolio is None:
            raise RuntimeError(f"回测记录不存在: {portfolio_id}")
        strategy_name = portfolio.name or ""
        if not strategy_name:
            raise RuntimeError("无法识别回测策略名")
        runtime_id = f"backtest:{portfolio_id}"
        spec = self._load_persisted_spec(runtime_id)
        config, cheat, cheat_tm, strategy_cls, cheat_lead = restored_backtest_config(
            spec,
            strategy_name,
            portfolio_info=getattr(portfolio, "info", ""),
            loader=strategy_loader,
        )
        resolved_interval = persisted_backtest_interval(strategy_name, spec, strategy_cls)
        return BacktestRun(
            runtime_id=runtime_id,
            portfolio_id=portfolio_id,
            strategy_name=strategy_name,
            config=config,
            interval=resolved_interval,
            start_date=str(portfolio.start),
            end_date=str(portfolio.end),
            initial_cash=float(spec.get("principal") or 0) if spec is not None else 0,
            status=str(spec.get("status") or "finished") if spec is not None else "finished",
            error=str(spec.get("error") or "") if spec is not None else "",
            save_logs=get_backtest_log_path(portfolio_id).exists(),
            log_path=str(get_backtest_log_path(portfolio_id)),
            cheat_on_close=cheat,
            cheat_on_close_time=cheat_tm,
            cheat_on_close_lead_minutes=cheat_lead,
            benchmark=str((spec or {}).get("benchmark") or ""),
            preset_id=str((spec or {}).get("preset_id") or ""),
        )

    def _require_simulation_gate(self, run: BacktestRun, config: dict[str, Any] | None) -> Any:
        """Refuse paper deployment unless the backtest identity holds a current PASS."""
        from quantide.service.strategy_gate import require_backtest_paper_gate

        return require_backtest_paper_gate(run, config)

    @staticmethod
    def _validate_config_interval(config: dict[str, Any] | None, interval: str) -> None:
        configured = (config or {}).get("bar_interval")
        if configured is not None and normalize_interval(configured) != normalize_interval(
            interval
        ):
            raise ValueError(
                "bar_interval override "
                f"{configured!r}"
                " conflicts with persisted strategy interval "
                f"{interval!r}"
            )

    def validate_runtime_interval(
        self, spec: dict[str, Any], strategy_cls: Any | None = None
    ) -> str:
        persisted = normalize_interval(spec.get("interval") or "")
        if persisted not in {"1d", "30m", "1M"}:
            raise ValueError(f"无法验证持久化策略周期: {persisted!r}")
        self._validate_config_interval(spec.get("config") or {}, persisted)
        if strategy_cls is not None:
            from quantide.service.runner import BacktestRunner

            declared = BacktestRunner.strategy_interval(strategy_cls)
            if declared != persisted:
                raise ValueError(
                    "persisted interval "
                    f"{persisted!r}"
                    " conflicts with strategy declaration "
                    f"{declared!r}"
                )
        return persisted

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
    ) -> StrategyRuntime:
        if mode == "live":
            require_live_trading()
        return self._start_verified_runtime(
            mode=mode,
            strategy_name=strategy_name,
            config=normalize_fee_keys(config),
            broker=broker,
            portfolio_id=portfolio_id,
            source_backtest_portfolio_id=source_backtest_portfolio_id,
            account_kind=account_kind,
            interval=interval,
            market_data=market_data,
            principal=principal,
            runtime_id=runtime_id,
            strategy_id=strategy_id,
            persist=persist,
            gate_meta=gate_meta,
        )

    def _start_verified_runtime(
        self,
        *,
        gate_meta: dict[str, Any],
        **params: Any,
    ) -> StrategyRuntime:
        from quantide.service.paper_admission import trusted_runtime_plan

        if not gate_meta.get("gate_verified"):
            self._require_restart_gate(
                params["mode"],
                params["source_backtest_portfolio_id"],
                params["config"],
                strategy_name=params["strategy_name"],
                strategy_id=params.get("strategy_id") or "",
                interval=params["interval"],
                principal=params["principal"],
                gate_fingerprint=str(gate_meta.get("gate_fingerprint") or ""),
                gate_snapshot=gate_meta.get("gate_snapshot"),
            )
        strategy_id = (
            params.get("strategy_id") or f"{params['strategy_name']}-{uuid.uuid4().hex[:8]}"
        )
        runtime_id = (
            params.get("runtime_id") or f"{params['mode']}:{params['portfolio_id']}:{strategy_id}"
        )
        plan = trusted_runtime_plan(
            params["mode"],
            params["strategy_name"],
            params["config"],
            params["interval"],
        )
        _validate_runtime_start(
            self,
            params["strategy_name"],
            params["config"],
            params["interval"],
            params["mode"],
            params["portfolio_id"],
            runtime_id,
            plan=plan,
        )
        runtime = StrategyRuntime(
            runtime_id=runtime_id,
            mode=params["mode"],
            strategy_name=params["strategy_name"],
            strategy_id=strategy_id,
            portfolio_id=params["portfolio_id"],
            source_backtest_portfolio_id=params["source_backtest_portfolio_id"],
            account_kind=params["account_kind"],
            status="running",
            config=params["config"],
            interval=params["interval"],
            symbols=self._extract_symbols(params["config"]),
            principal=params["principal"],
            stop_event=threading.Event(),
            broker=params["broker"],
            execution_plan=plan,
        )
        runtime.thread = threading.Thread(
            target=self._run_strategy_loop,
            args=(runtime, params["interval"], params["market_data"]),
            daemon=True,
            name=f"strategy-{strategy_id}",
        )
        self._store_runtime_entry(runtime, bool(params["persist"]), gate_meta)
        _attach_runtime_tasks(runtime)
        runtime.thread.start()
        return runtime

    def _run_strategy_loop(self, runtime: StrategyRuntime, interval: str, market_data: Any) -> None:
        asyncio.run(self._strategy_loop(runtime, interval, market_data))

    def _apply_live_broker_config(self, runtime: StrategyRuntime) -> None:
        """把 strategy config / 类属性中的 cheat_on_close / execution_window / slippage 注入

        broker wrapper.

        #45 followup: 原 set_strategy_runtime_config 从未被调用,
        GatewayBrokerWrapper._strategy_cheat_on_close 永远默认 True,
        导致 cheat_on_close=False 路径上的 DeferredOrderQueue 实际是死代码.
        #45 followup2: config 缺 cheat_on_close 时, 读策略类属性 (与
        BacktestRunner._resolve_cheat_on_close 对齐),
        否则把 cheat_on_close=True 类属性策略强制改成 deferred-order 路径, 违反 #46 契约.
        """
        config = runtime.config or {}
        from quantide.service.backtest_options import ExecutionPlan, resolve_execution

        # Prefer the carried, already-resolved plan every other surface reads, so
        # an admitted 30m close plan is not re-resolved through the public guard
        # (which refuses it for every caller).  A non-plan falls back unchanged.
        plan = getattr(runtime, "execution_plan", None)
        if not isinstance(plan, ExecutionPlan):
            strategy_cls = None
            try:
                strategy_cls = strategy_loader.load_from_cache().get(runtime.strategy_name)
            except Exception:
                strategy_cls = None
            plan = resolve_execution(config, strategy_cls)
        # Every order that reaches the gateway is already at its executable
        # moment: next-open orders are held by the runtime's durable intent
        # queue, and cheat-on-close orders are submitted inside the close
        # window.  The gateway's own deferred queue must not add a second delay,
        # which is exactly the inversion this flag used to cause.
        cheat_on_close = plan.queued or plan.mode == "cheat_on_close"
        live_execution_window = str(config.get("live_execution_window", "auction"))
        live_execution_slippage = float(config.get("live_execution_slippage", 0.001))
        setter = getattr(runtime.broker, "set_strategy_runtime_config", None)
        if not callable(setter):
            return
        setter(
            cheat_on_close=cheat_on_close,
            live_execution_window=live_execution_window,
            live_execution_slippage=live_execution_slippage,
        )

    def _prepare_session(self, runtime: StrategyRuntime, interval: str) -> "StrategySession":
        from quantide.service.paper_admission import (
            build_runtime_strategy,
            runtime_execution_plan,
        )
        from quantide.service.strategy_session import StrategySession, fill_timing

        strategy_cls = strategy_loader.load_from_cache().get(runtime.strategy_name)
        if strategy_cls is None:
            raise RuntimeError(f"策略不存在: {runtime.strategy_name}")
        strategy_cls = _independent_strategy(strategy_cls)
        if interval in {"1d", "30m"} or isinstance(strategy_cls, type):
            self.validate_runtime_interval(
                {"interval": interval, "config": runtime.config}, strategy_cls
            )
        if runtime.mode == "live":
            self._apply_live_broker_config(runtime)
        broker = runtime.broker
        if runtime.mode == "live":
            broker = StrategyBrokerProxy(broker, runtime.strategy_id)
        plan = runtime_execution_plan(runtime)
        strategy = build_runtime_strategy(strategy_cls, broker, runtime.config, plan)
        frame = {
            "30m": FrameType.MIN30,
            "1M": FrameType.MONTH,
        }.get(interval, FrameType.DAY)
        strategy.interval = frame.value
        risks = self._build_live_risk_strategies(
            strategy_cls, broker, runtime.config, frame_type=frame
        )
        return StrategySession(
            self,
            runtime,
            strategy,
            risks,
            broker,
            interval,
            plan.variant if plan is not None else fill_timing(strategy_cls, runtime.config),
            (NextOpenBrokerProxy, NextOpenBarBrokerProxy),
        )

    def _finish_session(self, runtime: StrategyRuntime) -> None:
        from quantide.service.strategy_tasks import strategy_task_manager

        runtime.updated_at = datetime.datetime.now()
        strategy_task_manager.detach(runtime.runtime_id)
        with self._lock:
            spec = self._runtime_specs.get(runtime.runtime_id)
            if spec is not None and not getattr(self, "_shutting_down", False):
                spec["status"] = runtime.status
                self._save_specs()

    async def _strategy_loop(
        self, runtime: StrategyRuntime, interval: str, market_data: Any
    ) -> None:
        try:
            session = self._prepare_session(runtime, interval)
        except Exception as exc:
            self._mark_runtime_failed(runtime, exc)
            logger.exception("策略启动检查失败")
            return
        try:
            await session.start()
            while runtime.stop_event is not None and not runtime.stop_event.is_set():
                self._build_quotes(runtime.symbols, market_data)
                await session.tick(market_now())
                runtime.updated_at = datetime.datetime.now()
                await asyncio.sleep(2)
            if runtime.status in {"running", "stopping"}:
                runtime.status = "stopped"
        except Exception as exc:
            self._mark_runtime_failed(runtime, exc)
            logger.exception("策略运行失败")
        finally:
            try:
                self._finish_session(runtime)
            finally:
                await session.stop()

    def _mark_runtime_failed(self, runtime: StrategyRuntime, exc: Exception) -> None:
        """Persist a runtime failure and expose it through the risk event path."""
        runtime.status = "failed"
        runtime.error = str(exc)
        runtime.updated_at = datetime.datetime.now()
        with self._lock:
            spec = self._runtime_specs.get(runtime.runtime_id)
            if spec is not None:
                spec["status"] = "failed"
                spec["error"] = runtime.error
                self._save_specs()
        missing_dependency = "requires the lightgbm package" in runtime.error
        self.record_system_event(
            title="策略运行失败",
            message=f"策略运行时 {runtime.runtime_id} 失败：{runtime.error}",
            severity="critical",
            blocked=missing_dependency,
            target_id=runtime.runtime_id,
        )

    def _next_open_decision_day(self, now: datetime.datetime) -> datetime.date | None:
        """Find today's persisted, ready daily signal day.

        A restart before the next open may process an already-persisted intent,
        but it must not recreate yesterday's signal after the next open.  The
        candidate therefore has to be today's bar and pass the post-close
        persistence gate.
        """
        from quantide.service.data_readiness import data_readiness_monitor

        try:
            candidate = daily_bars.end
        except Exception:
            candidate = None
        if not isinstance(candidate, datetime.date) or candidate != now.date():
            return None
        if not data_readiness_monitor.is_daily_ready(now, day=candidate):
            return None
        return candidate

    @staticmethod
    def _latest_completed_30m_bar(now: datetime.datetime) -> datetime.datetime | None:
        """Return the latest session bar boundary that is fully closed.

        Calendar ticks encode the split morning/afternoon sessions, so flooring
        through this API never manufactures a lunch or overnight bar.  Before
        10:00 there is no completed 30m bar for today's session.
        """
        if now.tzinfo is not None:
            now = now.replace(tzinfo=None)
        tm = now.time()
        if tm < datetime.time(10, 0):
            return None
        try:
            if not calendar.is_trade_day(now):
                return None
            candidate = calendar.floor(now, FrameType.MIN30)
        except Exception:
            return None
        if not isinstance(candidate, datetime.datetime):
            return None
        candidate = candidate.replace(tzinfo=None)
        if candidate.date() != now.date():
            return None
        return candidate if candidate <= now else None

    @staticmethod
    def _next_eligible_30m_bar(signal_bar: datetime.datetime) -> datetime.datetime:
        """Return the next real 30m boundary, crossing session gaps safely."""
        try:
            next_completed = calendar.shift(signal_bar, 1, FrameType.MIN30)
        except Exception as exc:
            raise RuntimeError("无法确定 30m next_open 的目标 bar") from exc
        if not isinstance(next_completed, datetime.datetime):
            raise RuntimeError("30m next_open 的目标 bar 无效")
        return (next_completed - datetime.timedelta(minutes=30)).replace(tzinfo=None)

    def _build_live_risk_strategy(
        self, strategy_cls: Any, broker: Any, config: dict[str, Any]
    ) -> Any:
        """Backward-compatible singular wrapper for callers outside the loop."""
        strategies = self._build_live_risk_strategies(strategy_cls, broker, config)
        return strategies[0] if strategies else None

    def _build_live_risk_strategies(
        self,
        strategy_cls: Any,
        broker: Any,
        config: dict[str, Any],
        frame_type: FrameType | str = FrameType.DAY,
    ) -> list[Any]:
        """Build only explicitly adapted selected risk programs."""
        return build_live_risk_strategies(strategy_cls, broker, config, frame_type=frame_type)

    def _extract_symbols(self, config: dict[str, Any]) -> list[str]:
        from quantide.service.shadow_support import config_symbols

        return config_symbols(config)


strategy_runtime_manager = StrategyRuntimeManager()


def _attach_runtime_tasks(runtime: StrategyRuntime) -> None:
    """Attach scheduled tracking work without preventing runtime startup on failure."""
    try:
        from quantide.service.strategy_tasks import strategy_task_manager

        strategy_task_manager.attach(runtime)
    except Exception as exc:
        logger.warning("策略任务挂载失败 {}: {}", runtime.runtime_id, exc)
