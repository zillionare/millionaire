"""Strategy wind tunnel: S1–S5 checks, fingerprints and the simulation gate.

The gate is deliberately stricter than the factor gate: any strategy entering
paper trading must hold a PASS for *its current fingerprint*, on the exact
preset and date range being deployed.  Backtests may still run when the verdict
is not PASS, but the report must carry the badge.

Checks are pure functions over an injected strategy/evaluator so the tunnel is
offline-testable without a full backtest engine.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from quantide.data.datasets.schema import ALL_DATASETS, DatasetId
from quantide.data.datasets.wind_tunnel import Status

CHECKER_VERSION = "1.1.0"
#: Strategy IDs follow the existing loader/preset convention: either a class
#: name (``LightGBM1DStrategy``) or a lower snake_case key (``lightgbm_1d``).
_STRATEGY_ID = re.compile(r"^(?:[A-Z][A-Za-z0-9]{2,63}|[a-z][a-z0-9_]{2,63})$")
_VALID_INTERVALS = {"1d", "30m", "1M"}
#: Source text patterns that would let a strategy cheat the contract.
FORBIDDEN_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brequests\.", "策略不得发起网络请求"),
    (r"\bhttpx\.", "策略不得发起网络请求"),
    (r"\burllib\b", "策略不得发起网络请求"),
    (r"\bdatetime\.now\(", "策略不得读取当前系统时间"),
    (r"\btime\.time\(", "策略不得读取当前系统时间"),
    (r"include_forming_bar\s*=\s*True", "策略不得使用未闭合 bar"),
    (r"\bopen\(\s*['\"]/", "策略不得直接读写本地文件"),
)


@dataclass(frozen=True)
class StrategyDeclaration:
    """What S1 reads from a strategy class or a static description of one.

    ``source`` is the text S1 scans for forbidden patterns.  ``source_hash`` is
    the identity the fingerprint signs (R-01/D-48): the hash of the whole user
    strategy source file plus any user-directory modules it imports, or the
    framework version for a built-in module.  ``source_resolved`` records that
    the source could be read; when it is ``False`` the gate is ``INCONCLUSIVE``
    rather than silently hashing an empty string.
    """

    strategy_id: str
    version: str
    display_name: str
    bar_interval: str
    params: dict[str, Any] = field(default_factory=dict)
    required_datasets: tuple[DatasetId, ...] = ()
    source: str = ""
    source_hash: str = ""
    source_resolved: bool = True
    internal_features: tuple[str, ...] = ()


@dataclass(frozen=True)
class StrategyCheck:
    check_id: str
    required: bool
    status: Status
    message: str = ""
    first_difference: dict[str, Any] | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "required": self.required,
            "status": self.status.value,
            "message": self.message,
            "first_difference": self.first_difference,
            "details": self.details,
        }


@dataclass(frozen=True)
class StrategyWindTunnelReport:
    run_id: str | None
    strategy_id: str
    preset_id: str | None
    start: str
    end: str
    fingerprint: str
    status: Status
    checks: tuple[StrategyCheck, ...]
    first_difference: dict[str, Any] | None
    generated_at: str | None
    #: The market signature the verdict was produced from; ``sample:`` evidence
    #: can never authorise a production market.
    data_hash: str = ""
    #: Implementation qualification identity (strategy implementation + external
    #: custom factor sources) this verdict was produced for.  Kept apart from the
    #: run ``fingerprint`` so ordinary run parameters do not move qualification.
    qualification_fingerprint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "preset_id": self.preset_id,
            "start": self.start,
            "end": self.end,
            "fingerprint": self.fingerprint,
            "status": self.status.value,
            "checks": [check.as_dict() for check in self.checks],
            "first_difference": self.first_difference,
            "generated_at": self.generated_at,
            "data_hash": self.data_hash,
            "qualification_fingerprint": self.qualification_fingerprint,
        }


# ----------------------------------------------------------------- S1 contract


def check_declaration(declaration: StrategyDeclaration) -> StrategyCheck:
    """S1: the declaration is complete, valid and free of forbidden patterns."""
    problems: list[str] = []
    if not _STRATEGY_ID.match(declaration.strategy_id or ""):
        problems.append(f"STRATEGY_ID 非法：{declaration.strategy_id!r}")
    if not str(declaration.version or "").strip():
        problems.append("缺少 VERSION")
    if not str(declaration.display_name or "").strip():
        problems.append("缺少 DISPLAY_NAME")
    if declaration.bar_interval not in _VALID_INTERVALS:
        problems.append(f"BAR_INTERVAL 非法：{declaration.bar_interval!r}")
    for dataset in declaration.required_datasets:
        if dataset not in ALL_DATASETS:
            problems.append(f"未知数据集：{dataset!r}")
    for pattern, reason in FORBIDDEN_PATTERNS:
        if re.search(pattern, declaration.source):
            problems.append(reason)
    if problems:
        return StrategyCheck(
            check_id="S1.contract",
            required=True,
            status=Status.FAIL,
            message="；".join(problems),
            details={"problems": problems},
        )
    if not declaration.source_resolved:
        # R-01: a class we cannot read is unverifiable, never a silent PASS.
        return StrategyCheck(
            check_id="S1.contract",
            required=True,
            status=Status.INCONCLUSIVE,
            message="无法读取策略源码，无法判断策略代码是否一致，需确认策略文件可读后重新验证",
        )
    return StrategyCheck(
        check_id="S1.contract",
        required=True,
        status=Status.PASS,
        details={"required_datasets": list(declaration.required_datasets)},
    )


# ----------------------------------------------------------------- S2–S5 hooks


class SmokeRunner(Protocol):
    def __call__(self, start: dt.date, end: dt.date) -> dict[str, Any]: ...


class FutureRunner(Protocol):
    def __call__(self, cutoff: dt.date | dt.datetime) -> dict[str, Any]: ...


class AccountRunner(Protocol):
    def __call__(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class TunnelInputs:
    """Injectables so the tunnel can run offline with deterministic fakes."""

    smoke: SmokeRunner | None = None
    future: FutureRunner | None = None
    account: AccountRunner | None = None
    rerun: Callable[[], Any] | None = None
    cutoffs: tuple[dt.date | dt.datetime, ...] = ()


def _smoke_check(inputs: TunnelInputs, start: dt.date, end: dt.date) -> StrategyCheck:
    if inputs.smoke is None:
        return StrategyCheck("S2.smoke", True, Status.NOT_APPLICABLE, "未提供回测执行器")
    try:
        outcome = inputs.smoke(start, end)
    except Exception as exc:
        return StrategyCheck("S2.smoke", True, Status.FAIL, f"回测异常：{exc}")
    trades = int(outcome.get("trades", 0) or 0)
    if outcome.get("error"):
        return StrategyCheck("S2.smoke", True, Status.FAIL, str(outcome["error"]))
    if outcome.get("inconclusive"):
        return StrategyCheck("S2.smoke", True, Status.INCONCLUSIVE, str(outcome["inconclusive"]))
    missing = outcome.get("missing_assets")
    if trades <= 0 or missing:
        details = {key: outcome[key] for key in ("orders", "signals", "trades") if key in outcome}
        message = (
            "样本区间零成交，无法判定" if trades <= 0 else f"样本成交 {trades} 笔，验证证据不足"
        )
        if missing:
            details["missing_assets"] = missing
            names = "、".join(missing[:5])
            message += (
                f"。该区间的离线样本未完整覆盖 {names}（共 {len(missing)} 只）。"
                "请使用覆盖所需标的的行情重新验证。"
            )
        return StrategyCheck("S2.smoke", True, Status.INCONCLUSIVE, message, details=details)
    return StrategyCheck("S2.smoke", True, Status.PASS, details={"trades": trades})


def _future_check(inputs: TunnelInputs) -> StrategyCheck:
    if inputs.future is None or not inputs.cutoffs:
        return StrategyCheck("S3.future", True, Status.NOT_APPLICABLE, "未提供截断扰动输入")
    for cutoff in inputs.cutoffs:
        outcome = inputs.future(cutoff)
        if outcome.get("error"):
            return StrategyCheck("S3.future", True, Status.FAIL, str(outcome["error"]))
        if outcome.get("changed"):
            return StrategyCheck(
                "S3.future",
                True,
                Status.FAIL,
                "截断点之前的信号或订单发生变化",
                first_difference=outcome.get("first_difference") or {"cutoff": cutoff.isoformat()},
            )
    return StrategyCheck("S3.future", True, Status.PASS, details={"cutoffs": len(inputs.cutoffs)})


def _account_check(inputs: TunnelInputs) -> StrategyCheck:
    if inputs.account is None:
        return StrategyCheck("S4.account", True, Status.NOT_APPLICABLE, "未提供账户账本")
    outcome = inputs.account()
    if outcome.get("error"):
        return StrategyCheck("S4.account", True, Status.FAIL, str(outcome["error"]))
    oversized = int(outcome.get("oversold", 0) or 0)
    if oversized:
        return StrategyCheck(
            "S4.account",
            True,
            Status.FAIL,
            f"成交时点超出可卖数量的卖单 {oversized} 笔",
            first_difference=outcome.get("first_difference"),
        )
    if not outcome.get("cash_conserved", True):
        return StrategyCheck("S4.account", True, Status.FAIL, "现金或持仓不守恒")
    return StrategyCheck("S4.account", True, Status.PASS)


def _determinism_check(inputs: TunnelInputs) -> StrategyCheck:
    if inputs.rerun is None:
        return StrategyCheck("S5.determinism", True, Status.NOT_APPLICABLE, "未提供重跑入口")
    first, second = inputs.rerun(), inputs.rerun()
    if first != second:
        return StrategyCheck(
            "S5.determinism", True, Status.FAIL, "两次运行结果不一致，需固定种子与单线程"
        )
    return StrategyCheck("S5.determinism", True, Status.PASS)


def compose_status(checks: Iterable[StrategyCheck]) -> Status:
    """Any required FAIL fails; otherwise unresolved required checks are inconclusive."""
    items = list(checks)
    if any(check.required and check.status is Status.FAIL for check in items):
        return Status.FAIL
    required = [check for check in items if check.required]
    if not required:
        return Status.INCONCLUSIVE
    if any(check.status in {Status.INCONCLUSIVE, Status.NOT_APPLICABLE} for check in required):
        return Status.INCONCLUSIVE
    return Status.PASS


# ----------------------------------------------------------------- fingerprint


def strategy_fingerprint(
    *,
    declaration: StrategyDeclaration,
    preset_id: str | None,
    start: str,
    end: str,
    data_hash: str,
    feature_ids: Iterable[str] = (),
    feature_intervals: dict[str, str] | None = None,
    feature_source_hashes: dict[str, str] | None = None,
    label_spec: dict[str, Any] | None = None,
    alignment_rules: dict[str, str] | None = None,
    execution_spec: dict[str, Any] | None = None,
) -> str:
    """Fingerprint everything a verdict depends on."""
    payload = {
        # R-01: the identity is the whole user source file (or the framework
        # version for a built-in), not just the class body.
        "source_hash": declaration.source_hash,
        "params": declaration.params,
        "version": declaration.version,
        "bar_interval": declaration.bar_interval,
        "required_datasets": list(declaration.required_datasets),
        "feature_ids": sorted(feature_ids),
        "feature_intervals": dict(sorted((feature_intervals or {}).items())),
        "feature_source_hashes": dict(sorted((feature_source_hashes or {}).items())),
        "label_spec": label_spec or {},
        "alignment_rules": dict(sorted((alignment_rules or {}).items())),
        "execution_spec": execution_spec or {},
        "preset_id": preset_id,
        "start": start,
        "end": end,
        "data_hash": data_hash,
        "checker_version": CHECKER_VERSION,
        # R-01: a framework upgrade invalidates an old PASS even for user code.
        "framework_version": _framework_version(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ----------------------------------------------------------------- reports


@dataclass(frozen=True)
class TunnelScope:
    """The preset and range a verdict covers; part of the fingerprint."""

    start: dt.date
    end: dt.date
    preset_id: str | None = None
    data_hash: str = ""
    feature_ids: tuple[str, ...] = ()
    feature_intervals: dict[str, str] = field(default_factory=dict)
    #: R-01: source hash of each external (user-authored) factor plugin, so
    #: editing a plugin body invalidates an old PASS.  Built-in factors are
    #: excluded (they are framework code, D-48).
    feature_source_hashes: dict[str, str] = field(default_factory=dict)
    label_spec: dict[str, Any] = field(default_factory=dict)
    alignment_rules: dict[str, str] = field(default_factory=dict)
    execution_spec: dict[str, Any] = field(default_factory=dict)


def scope_fingerprint(declaration: StrategyDeclaration, scope: TunnelScope) -> str:
    """Fingerprint one declaration over one scope; shared by verdicts and the gate."""
    return strategy_fingerprint(
        declaration=declaration,
        preset_id=scope.preset_id,
        start=scope.start.isoformat(),
        end=scope.end.isoformat(),
        data_hash=scope.data_hash,
        feature_ids=scope.feature_ids,
        feature_intervals=scope.feature_intervals,
        feature_source_hashes=scope.feature_source_hashes,
        label_spec=scope.label_spec,
        alignment_rules=scope.alignment_rules,
        execution_spec=scope.execution_spec,
    )


def evaluate_strategy(
    *,
    declaration: StrategyDeclaration,
    inputs: TunnelInputs,
    scope: TunnelScope,
    now: dt.datetime | None = None,
) -> StrategyWindTunnelReport:
    """Run S1–S5, fingerprint the inputs and compose the verdict."""
    checks = [
        check_declaration(declaration),
        _smoke_check(inputs, scope.start, scope.end),
        _future_check(inputs),
        _account_check(inputs),
        _determinism_check(inputs),
    ]
    fingerprint = scope_fingerprint(declaration, scope)
    digest = hashlib.sha256((declaration.strategy_id + fingerprint).encode()).hexdigest()
    return StrategyWindTunnelReport(
        run_id=f"strategy-{digest[:16]}",
        strategy_id=declaration.strategy_id,
        preset_id=scope.preset_id,
        start=scope.start.isoformat(),
        end=scope.end.isoformat(),
        fingerprint=fingerprint,
        status=compose_status(checks),
        checks=tuple(checks),
        first_difference=next(
            (check.first_difference for check in checks if check.status is Status.FAIL), None
        ),
        generated_at=(now or dt.datetime.now(dt.UTC)).isoformat(),
        data_hash=scope.data_hash,
        qualification_fingerprint=qualification_fingerprint_for(declaration, scope.feature_ids),
    )


def qualification_fingerprint_for(
    declaration: StrategyDeclaration, feature_ids: Iterable[str]
) -> str:
    """Return the implementation qualification identity for one checked run.

    A verdict records both its run fingerprint and this narrower identity, so a
    later parameter, date, capital or data change does not invalidate the
    implementation's qualification.  An unreadable or unresolved factor source
    yields an empty identity, which qualification treats as ``UNRESOLVED``.
    """
    from quantide.service.strategy_qualification import (
        external_factor_identity,
        qualification_fingerprint,
    )

    external, unresolved = external_factor_identity(
        feature_ids, internal_features=declaration.internal_features
    )
    if unresolved:
        return ""
    return qualification_fingerprint(declaration, external_factors=external)


def unverified_report(
    strategy_id: str, *, start: str = "", end: str = ""
) -> StrategyWindTunnelReport:
    return StrategyWindTunnelReport(
        run_id=None,
        strategy_id=strategy_id,
        preset_id=None,
        start=start,
        end=end,
        fingerprint="",
        status=Status.UNVERIFIED,
        checks=(),
        first_difference=None,
        generated_at=None,
    )


def badge_for(
    report: StrategyWindTunnelReport | None,
    *,
    current_fingerprint: str,
) -> Status:
    """Recompute the badge from a stored report and the current fingerprint."""
    if report is None:
        return Status.UNVERIFIED
    if report.fingerprint != current_fingerprint:
        return Status.STALE
    return report.status


def may_enter_paper(badge: Status) -> bool:
    """Only a current PASS clears the simulation gate."""
    return badge is Status.PASS


class SimulationGateError(RuntimeError):
    """Raised when a non-PASS strategy is about to enter paper trading."""


def require_paper_eligible(strategy_id: str, badge: Status, *, hint: str = "") -> None:
    if may_enter_paper(badge):
        return
    action = hint or "请先运行 millionaire strategy check"
    raise SimulationGateError(
        f"策略「{strategy_id}」当前不能转入仿真（状态：{badge_label(badge)}，{badge.value}）。"
        f"请先取得与当前策略匹配的验证通过结果（PASS）。{action}"
    )


def declaration_from_class(strategy_class: type) -> StrategyDeclaration:
    """Read a live strategy class into the static declaration S1 checks.

    ``source`` is the class body for the forbidden-pattern scan.  ``source_hash``
    is the framework version for a ``quantide/`` module (R-01/D-48: the framework
    is trusted and not fingerprinted), or the hash of the whole user source file
    plus the user-directory modules it imports.  When the source cannot be read,
    ``source_resolved`` is ``False`` so S1 turns ``INCONCLUSIVE`` instead of
    hashing an empty string.
    """
    module_name = str(getattr(strategy_class, "__module__", "") or "")
    source, resolved = _read_source_text(strategy_class)
    if _is_framework_module(module_name):
        source_hash = _framework_version()
    else:
        source_hash = _user_source_hash(strategy_class, resolved)
    from quantide.service.strategy_origin import is_builtin_strategy

    internal = getattr(strategy_class, "INTERNAL_FEATURES", ())
    return StrategyDeclaration(
        internal_features=tuple(internal)
        if internal and is_builtin_strategy(strategy_class)
        else (),
        strategy_id=str(getattr(strategy_class, "STRATEGY_ID", "")),
        version=str(getattr(strategy_class, "VERSION", "")),
        display_name=str(getattr(strategy_class, "DISPLAY_NAME", "")),
        bar_interval=str(getattr(strategy_class, "BAR_INTERVAL", "")),
        params=dict(getattr(strategy_class, "PARAMS", {}) or {}),
        required_datasets=tuple(getattr(strategy_class, "REQUIRED_DATASETS", ()) or ()),
        source=source,
        source_hash=source_hash,
        source_resolved=resolved,
    )


def _is_framework_module(module_name: str) -> bool:
    """Return whether ``module_name`` lives inside the ``quantide`` framework."""
    return module_name == "quantide" or module_name.startswith("quantide.")


def _framework_version() -> str:
    """Return a stable identity for framework code: the package version (R-01)."""
    from quantide import __version__

    return f"framework:{__version__}"


def _read_source_text(strategy_class: type) -> tuple[str, bool]:
    """Return ``(class_source, resolved)``; ``resolved`` is False when unreadable."""
    import inspect

    try:
        return inspect.getsource(strategy_class), True
    except (OSError, TypeError):
        return "", False


def _user_source_hash(strategy_class: type, resolved: bool) -> str:
    """Hash the user strategy file plus the user-directory modules it imports.

    A class whose source cannot be read yields ``""`` so the fingerprint never
    silently collapses to a constant (R-01).  Only user code is hashed; anything
    under ``quantide/`` is framework and excluded (D-48).
    """
    import inspect

    if not resolved:
        return ""
    try:
        path = Path(inspect.getfile(strategy_class))
    except (OSError, TypeError):
        return ""
    digests: list[str] = []
    for source_path in _user_source_files(path):
        try:
            digests.append(hashlib.sha256(source_path.read_bytes()).hexdigest())
        except OSError:
            return ""
    return "user:" + hashlib.sha256("\n".join(sorted(digests)).encode("utf-8")).hexdigest()


def _user_source_files(entry: Path) -> list[Path]:
    """List the entry file plus user modules/packages it imports, framework excluded.

    Imports are parsed with ``ast`` (no execution), covering ``import a, b``,
    ``import pkg.sub as alias``, and relative imports (``.``, ``..``), while
    excluding any ``quantide`` import.
    """
    entry = entry.resolve()
    root = _strategy_package_root(entry)
    seen: set[Path] = set()
    queue = [entry]
    while queue:
        current = queue.pop()
        if current in seen or not current.is_file():
            continue
        seen.add(current)
        for target in _local_import_paths(current, root):
            resolved = target.resolve()
            if resolved not in seen:
                queue.append(resolved)
    return sorted(seen)


def _strategy_package_root(entry: Path) -> Path:
    """Return the outermost package directory containing ``entry``."""
    root = entry.parent
    while (root / "__init__.py").is_file():
        parent = root.parent
        if parent == root:
            break
        root = parent
    return root


def _module_candidates(base_dir: Path, parts: list[str]) -> list[Path]:
    """Collect existing ``__init__.py`` and leaf ``.py`` files along ``parts``."""
    if not parts:
        return []
    targets: list[Path] = []
    cursor = base_dir
    for idx, part in enumerate(parts):
        cursor = cursor / part
        if cursor.is_dir():
            init_file = cursor / "__init__.py"
            if init_file.is_file():
                targets.append(init_file)
        if idx == len(parts) - 1:
            py_file = cursor.with_suffix(".py")
            if py_file.is_file():
                targets.append(py_file)
    return targets


def _resolve_relative_import(
    current: Path, root: Path, level: int, module: str, imported: list[str]
) -> list[Path]:
    base_dir = current.parent
    for _ in range(level - 1):
        base_dir = base_dir.parent
    try:
        base_dir.resolve().relative_to(root.resolve())
    except ValueError:
        return []
    targets: list[Path] = []
    init_file = base_dir / "__init__.py"
    if init_file.is_file():
        targets.append(init_file)
    parts = [part for part in module.split(".") if part]
    if parts:
        targets.extend(_module_candidates(base_dir, parts))
    for item in imported:
        if item != "*":
            targets.extend(_module_candidates(base_dir, [*parts, item]))
    return targets


def _local_import_paths(path: Path, root: Path) -> list[Path]:
    """Resolve user-tree local imports (relative, multi-import, packages) via AST."""
    import ast

    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return []
    paths: list[Path] = []
    search_bases = (path.parent, root) if root != path.parent else (path.parent,)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _collect_dotted(alias.name, [], search_bases, paths)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported = [alias.name for alias in node.names]
            if node.level > 0:
                paths.extend(_resolve_relative_import(path, root, node.level, module, imported))
            else:
                _collect_dotted(module, imported, search_bases, paths)
    return paths


def _collect_dotted(
    module: str, imported: list[str], search_bases: tuple[Path, ...], paths: list[Path]
) -> None:
    if not module or module == "quantide" or module.startswith("quantide."):
        return
    parts = module.split(".")
    for base in search_bases:
        paths.extend(_module_candidates(base, parts))
        for item in imported:
            if item != "*":
                paths.extend(_module_candidates(base, [*parts, item]))


def real_engine_inputs(
    strategy_class: type,
    *,
    config: dict[str, Any] | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
    fixtures: str | Path | None = None,
    preset_id: str | None = None,
) -> tuple[TunnelInputs, TunnelScope]:
    """Build S2–S5 runners backed by the real backtest engine, offline.

    The window defaults to the tail of the committed sample set for the
    strategy's own interval.  Data that cannot serve a run is reported as the
    engine's own error, which the tunnel turns into ``FAIL``/``INCONCLUSIVE``
    rather than a silent PASS.
    """
    from quantide.service.strategy_engine import build_bundle

    bundle = build_bundle(
        strategy_class,
        config=config,
        start=start.isoformat() if start else None,
        end=end.isoformat() if end else None,
        fixtures=fixtures,
    )
    inputs = TunnelInputs(
        smoke=lambda _start, _end: bundle.smoke(),
        future=lambda cutoff: bundle.future(cutoff),
        account=bundle.account,
        rerun=bundle.rerun,
        cutoffs=bundle.cutoffs,
    )
    from quantide.service import strategy_gate as sg

    effective = sg.canonical_backtest_config(strategy_class, config)
    features = sg.selected_features(strategy_class, effective)
    intervals = sg.feature_intervals(features)
    scope = TunnelScope(
        start=bundle.start,
        end=bundle.end,
        preset_id=preset_id,
        data_hash=sample_data_hash(fixtures),
        feature_ids=features,
        feature_intervals=intervals,
        feature_source_hashes=sg.feature_source_hashes(features),
        label_spec=sg.label_spec_for(strategy_class, effective),
        alignment_rules=sg.alignment_rules_for(strategy_class, bundle.cutoffs, intervals),
        execution_spec=sg.execution_spec_for(strategy_class, effective),
    )
    return inputs, scope


def sample_data_hash(fixtures: str | Path | None = None) -> str:
    """Return the sample set's content fingerprint, or a stable marker when absent.

    The verdict depends on the sample *content*, so editing a sample file must
    make an old PASS ``STALE`` (``AC-5317``/``NFR-5303``).
    """
    try:
        from quantide.data.datasets.samples import load_manifest

        root = Path(fixtures) if fixtures is not None else None
        return f"sample:{load_manifest(root).fingerprint}"
    except Exception as exc:
        return f"unavailable:{type(exc).__name__}: {exc}"


def badge_label(status: Status) -> str:
    return {
        Status.PASS: "通过",
        Status.FAIL: "未通过",
        Status.INCONCLUSIVE: "证据不足",
        Status.STALE: "已过期",
        Status.UNVERIFIED: "未检验",
        Status.WARN: "警告",
        Status.NOT_APPLICABLE: "不适用",
    }.get(status, "未检验")


BadgeStatus = Literal["PASS", "FAIL", "INCONCLUSIVE", "STALE", "UNVERIFIED"]
