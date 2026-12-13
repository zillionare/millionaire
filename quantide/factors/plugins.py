"""External factor plugin discovery and deterministic panel computation."""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, cast

import polars as pl
from loguru import logger

from quantide.config.output_paths import external_runtime_path
from quantide.core.bar_schema import STANDARD_BAR_COLUMNS
from quantide.factors.alpha import FEATURE_COLS
from quantide.storage_versions import PLUGIN_API_VERSION

_FACTOR_ID = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_INTERVALS = {"1d", "30m", "1M"}
_SCOPES = {"time_series", "cross_sectional"}
_ADJUSTMENTS = {"hfq", "raw"}
_AVAILABILITY = {"bar_close", "next_open"}
_DIRECTIONS = {"positive", "negative", "nonlinear"}
_OhlcColumn = Literal["open", "high", "low", "close"]
_OHLC_COLUMNS: tuple[_OhlcColumn, ...] = ("open", "high", "low", "close")
_DEFAULT_PLUGIN_TIMEOUT = 15.0
_MARKET_COLUMNS = (frozenset(STANDARD_BAR_COLUMNS) - {"asset", "date"}) | {"available_at"}


class SkippedFactorReason(StrEnum):
    """Stable reasons for excluding one plugin file."""

    SYNTAX_ERROR = "SyntaxError"
    IMPORT_ERROR = "ImportError"
    IMPORT_TIMEOUT = "ImportTimeout"
    MEMORY_LIMIT = "MemoryLimit"
    MISSING_PLUGIN_DECLARATION = "MissingPluginDeclaration"
    INVALID_METADATA = "InvalidMetadata"
    BUILTIN_ID_CONFLICT = "BuiltinIdConflict"
    DUPLICATE_PLUGIN_ID = "DuplicatePluginId"
    SOURCE_CHECKOUT_REJECTED = "SourceCheckoutRejected"
    INCOMPATIBLE = "Incompatible"


@dataclass(frozen=True)
class GoldenCase:
    """An optional hand-calculated plugin test case."""

    name: str
    bars: list[dict[str, object]]
    expected: list[float | None]
    atol: float = 1e-9


@dataclass(frozen=True)
class FactorPlugin:
    """Declarative external factor contract.

    ``adjust`` is a reserved framework price-provenance column.  For
    ``price_adjustment="hfq"`` the framework applies it exactly once and removes it
    before calling ``compute``; a plugin must not request it in this mode.  For
    ``price_adjustment="raw"`` it remains available when present in the caller's
    frame.  Other caller-supplied extension columns stay untouched in both modes.
    """

    factor_id: str
    display_name: str
    compute: Callable[[pl.DataFrame], pl.Series | pl.DataFrame]
    group: str = "自定义因子"
    bar_interval: Literal["1d", "30m", "1M"] = "1d"
    scope: Literal["time_series", "cross_sectional"] = "time_series"
    price_adjustment: Literal["hfq", "raw"] = "hfq"
    required_columns: tuple[str, ...] = ("open", "high", "low", "close", "volume", "amount")
    warmup_bars: int = 1
    availability: Literal["bar_close", "next_open"] = "bar_close"
    direction: Literal["positive", "negative", "nonlinear"] = "positive"
    principle: str = ""
    formula: str = ""
    example: str = ""
    caveats: str = ""
    golden_cases: tuple[GoldenCase, ...] = ()
    source_path: str = ""
    source_hash: str = ""
    #: ``True`` for a framework factor exposed through this contract (the five
    #: built-in 30m factors).  Built-ins are never user-editable plugins: they
    #: keep their catalog identity, are excluded from external factor lists and
    #: from source-hash fingerprints (D-48), and cannot be shadowed by a file.
    builtin: bool = False
    api_version: int = 1


@dataclass(frozen=True)
class SkippedFactorEntry:
    """One plugin file that could not be accepted."""

    file_path: str
    reason: SkippedFactorReason
    detail: str
    factor_id: str = ""


@dataclass(frozen=True)
class PluginDiscovery:
    """Result of one tolerant directory scan.

    ``plugins`` is ordered: the framework's built-in 30m factors first, then the
    user plugins found in ``factor_dir`` (by file name).  ``builtin`` on each
    entry tells the two apart.
    """

    factor_dir: str
    plugins: tuple[FactorPlugin, ...]
    skipped: tuple[SkippedFactorEntry, ...]
    signature: tuple[tuple[str, int, int], ...] = ()

    def by_id(self, factor_id: str) -> FactorPlugin | None:
        return next((plugin for plugin in self.plugins if plugin.factor_id == factor_id), None)

    @property
    def builtin_plugins(self) -> tuple[FactorPlugin, ...]:
        """Framework factors exposed through the plugin contract."""
        return tuple(plugin for plugin in self.plugins if is_builtin_plugin(plugin))

    @property
    def external_plugins(self) -> tuple[FactorPlugin, ...]:
        """User-authored plugins scanned from the factor directory."""
        return tuple(plugin for plugin in self.plugins if not is_builtin_plugin(plugin))


def is_builtin_plugin(plugin: object) -> bool:
    """Whether one discovery entry is framework code rather than a user plugin.

    Duck-typed discoveries (test stubs, older callers) carry no ``builtin``
    flag, so their entries count as user plugins.
    """
    return bool(getattr(plugin, "builtin", False))


def external_plugins(discovery: object) -> tuple[FactorPlugin, ...]:
    """Return only user-authored plugins from any discovery-shaped object."""
    found = getattr(discovery, "plugins", ())
    return tuple(plugin for plugin in found if not is_builtin_plugin(plugin))


class PluginContractError(ValueError):
    """A plugin does not satisfy the factor panel contract."""


class PluginBudgetError(PluginContractError):
    """A bounded worker could not finish inside its execution budget.

    This is an environment/data-size limit, not a finding about the factor
    implementation; callers must not ask an author to rewrite correct code.
    """

    def __init__(self, message: str, *, resource: str = "compute") -> None:
        super().__init__(message)
        self.resource = resource


class _PluginLoadError(Exception):
    def __init__(self, reason: SkippedFactorReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


_CACHE_LOCK = threading.RLock()
_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], PluginDiscovery]] = {}


def _plugin_budget() -> tuple[float, int | None]:
    """Return configurable timeout and real child RSS budget for plugin workers.

    The memory ceiling comes from
    :func:`quantide.config.factor_plugin_budget.effective_factor_plugin_memory_mb`,
    which prefers an explicit ``QUANTIDE_FACTOR_PLUGIN_MEMORY_MB`` environment
    value over the persisted system setting and its 4096 MiB default.  The
    service environment stays authoritative so operators can raise the budget
    for one run without editing the profile.
    """
    from quantide.config.factor_plugin_budget import (
        DEFAULT_FACTOR_PLUGIN_MEMORY_MB,
        effective_factor_plugin_memory_mb,
    )

    try:
        timeout = max(
            0.1,
            float(os.environ.get("QUANTIDE_FACTOR_PLUGIN_TIMEOUT", _DEFAULT_PLUGIN_TIMEOUT)),
        )
    except ValueError:
        timeout = _DEFAULT_PLUGIN_TIMEOUT
    try:
        memory_mb = effective_factor_plugin_memory_mb()
    except Exception:  # config home unavailable: keep the documented default
        memory_mb = DEFAULT_FACTOR_PLUGIN_MEMORY_MB
    return timeout, (memory_mb * 1024 * 1024 if memory_mb > 0 else None)


def _plugin_outcome_value(
    outcome: Any,
    timeout: float,
    *,
    memory_bytes: int | None = None,
    rows: int | None = None,
) -> Any:
    from quantide.service.process_runner import FAILED, MEMORY, TIMEOUT

    if outcome.status == TIMEOUT:
        if rows is not None and rows <= _SMALL_INPUT_ROWS:
            # A handful of rows cannot legitimately need a multi-second budget:
            # this is an infinite loop or an accidental O(n²), i.e. a defect.
            raise PluginContractError(
                f"插件在 {rows} 行输入上超过 {timeout:g}s 未完成，"
                "疑似死循环或复杂度过高（不是执行预算不足）"
            )
        detail = f"插件计算超过 {timeout:g}s 时间预算"
        raise PluginBudgetError(detail, resource="time")
    if outcome.status == MEMORY:
        detail = "插件计算超过内存预算"
        if outcome.error:
            detail = f"{detail}（{outcome.error}）"
        raise PluginBudgetError(detail, resource="memory")
    error = str(getattr(outcome, "error", "") or "")
    if error.startswith("MemoryError"):
        # macOS enforces the child budget with RLIMIT_DATA, where an allocation
        # failure surfaces as a Python MemoryError instead of the parent's RSS
        # sampler.  That is still a budget shortfall, not a formula defect.
        raise PluginBudgetError(f"插件计算触发内存分配失败（{error}）", resource="memory")
    if memory_bytes and outcome.status == FAILED and "worker exited without a result" in error:
        raise PluginBudgetError(
            "插件进程在内存预算下异常退出（可能为内存不足或崩溃）",
            resource="memory_or_crash",
        )
    if outcome.status != "succeeded":
        raise PluginContractError(f"插件计算失败: {outcome.error}")
    return outcome.value


#: Payloads at or above this size are shipped by IPC file instead of pickle.
#: Pickling a full-market study frame into the spawn arguments makes the child
#: hold the pickled bytes and the decoded frame at once; a single IPC read keeps
#: one copy resident, which is what pushes these frames back under the budget.
_IPC_PAYLOAD_THRESHOLD = 32 * 1024 * 1024

#: Inputs at or below this many rows must finish inside the time budget; a
#: timeout there indicates a plugin defect rather than a resource shortfall.
_SMALL_INPUT_ROWS = 50


def _frame_input_enabled(payload: pl.DataFrame) -> bool:
    """Whether a payload is large enough that IPC beats inline pickling."""
    return payload.estimated_size() >= _IPC_PAYLOAD_THRESHOLD


def _streamed_outcome(
    path: Path,
    source_hash: str,
    payloads: list[pl.DataFrame],
    timeout: float,
    memory_bytes: int | None,
) -> Any:
    """Run one plugin, optionally warming it before the final input."""
    import tempfile

    from quantide.factors.plugin_worker import (
        compute_streamed,
        payload_directory,
        spool_payloads,
    )
    from quantide.service.process_runner import run_isolated

    with tempfile.TemporaryDirectory(prefix="plugin-ipc-", dir=payload_directory()) as directory:
        paths = spool_payloads(directory, payloads)
        # Per row: asset string view, timestamp, value and IPC validity/alignment.
        # Only the final panel produces a result, even in a warm audit.
        return run_isolated(
            compute_streamed,
            str(path),
            source_hash,
            paths,
            timeout=timeout,
            memory_bytes=memory_bytes,
            frame_limit=payloads[-1].height * 40 + 65536,
        )


def worker_input_frame(
    panel: pl.DataFrame,
    required_columns: Iterable[str],
    *,
    bar_interval: str = "1d",
    price_adjustment: str = "hfq",
) -> pl.DataFrame:
    """Build the exact frame a bounded plugin worker may read.

    The frame is adjusted exactly once (hfq), then narrowed to the key columns,
    the plugin's declared columns and — for raw mode — the provenance column
    ``adjust``.  Undeclared columns are never shipped, so a study panel carrying
    dozens of derived factor columns cannot inflate the worker payload; a plugin
    that needs an extra input must declare it in ``required_columns``.
    """
    declared = tuple(required_columns)
    date_col = "dt" if bar_interval != "1d" else "date"
    if price_adjustment == "hfq" and "adjust" in declared:
        raise PluginContractError(
            "hfq 输入已由框架应用 adjust；required_columns 不能再声明保留列 adjust。"
            '如需原始复权因子，请改用 price_adjustment="raw" 或自定义扩展列名。'
        )
    absent = sorted({*declared, "asset", date_col} - set(panel.columns))
    if absent:
        derived = [name for name in absent if name not in _MARKET_COLUMNS]
        hint = "；派生因子列不会传给插件，请只声明行情列或在插件内自行计算" if derived else ""
        raise PluginContractError(f"输入面板缺少列: {', '.join(absent)}{hint}")
    frame = panel
    if price_adjustment == "hfq" and "adjust" in frame.columns:
        frame = _apply_hfq(frame)
    columns = ["asset", date_col, *declared]
    if "adjust" in frame.columns:
        columns.append("adjust")
    ordered = list(dict.fromkeys(columns))
    missing = [name for name in ordered if name not in frame.columns]
    if missing:
        raise PluginContractError(f"输入面板缺少列: {', '.join(missing)}")
    return frame.select(ordered)


def _remote_compute(
    path: Path,
    source_hash: str,
    required_columns: tuple[str, ...],
    bar_interval: str,
    price_adjustment: str,
    frame: pl.DataFrame,
) -> pl.DataFrame:
    """Compute a discovered plugin through the shared bounded worker."""
    from quantide.factors.plugin_worker import compute_once
    from quantide.service.process_runner import run_isolated

    payload = worker_input_frame(
        frame,
        required_columns,
        bar_interval=bar_interval,
        price_adjustment=price_adjustment,
    )
    timeout, memory_bytes = _plugin_budget()
    if _frame_input_enabled(payload):
        outcome = _streamed_outcome(path, source_hash, [payload], timeout, memory_bytes)
    else:
        outcome = run_isolated(
            compute_once,
            str(path),
            source_hash,
            payload,
            timeout=timeout,
            memory_bytes=memory_bytes,
        )
    return cast(
        pl.DataFrame,
        _plugin_outcome_value(outcome, timeout, memory_bytes=memory_bytes, rows=frame.height),
    )


def _golden_cases(payload: Any) -> tuple[GoldenCase, ...]:
    cases = []
    for item in payload or ():
        if isinstance(item, GoldenCase):
            cases.append(item)
        elif isinstance(item, dict):
            cases.append(GoldenCase(**item))
    return tuple(cases)


def _plugin_from_payload(path: Path, source_hash: str, payload: dict[str, Any]) -> FactorPlugin:
    data = dict(payload)
    data.pop("compute", None)
    data["golden_cases"] = _golden_cases(data.get("golden_cases"))
    data["source_path"] = str(path)
    data["source_hash"] = source_hash
    data["builtin"] = False
    return FactorPlugin(
        compute=partial(
            _remote_compute,
            path,
            source_hash,
            tuple(data.get("required_columns") or ()),
            str(data.get("bar_interval") or "1d"),
            str(data.get("price_adjustment") or "hfq"),
        ),
        **data,
    )


def _isolated_candidate(
    path: Path, source_hash: str
) -> tuple[FactorPlugin | None, SkippedFactorEntry | None]:
    from quantide.factors.plugin_worker import inspect_plugin
    from quantide.service.process_runner import MEMORY, TIMEOUT, run_isolated

    timeout, memory_bytes = _plugin_budget()
    outcome = run_isolated(
        inspect_plugin,
        str(path),
        source_hash,
        timeout=timeout,
        memory_bytes=memory_bytes,
    )
    if outcome.status == TIMEOUT:
        return None, SkippedFactorEntry(
            str(path),
            SkippedFactorReason.IMPORT_TIMEOUT,
            f"插件导入超过 {timeout:g}s 时间预算",
        )
    if outcome.status == MEMORY:
        return None, SkippedFactorEntry(
            str(path), SkippedFactorReason.MEMORY_LIMIT, "插件导入超过内存预算"
        )
    if outcome.status != "succeeded":
        return None, SkippedFactorEntry(str(path), SkippedFactorReason.IMPORT_ERROR, outcome.error)
    payload = outcome.value if isinstance(outcome.value, dict) else {}
    problem = payload.get("problem")
    if isinstance(problem, dict):
        try:
            reason = SkippedFactorReason(str(problem.get("reason") or "ImportError"))
        except ValueError:
            reason = SkippedFactorReason.IMPORT_ERROR
        return None, SkippedFactorEntry(str(path), reason, str(problem.get("detail") or ""))
    plugin_payload = payload.get("plugin")
    if not isinstance(plugin_payload, dict):
        return None, SkippedFactorEntry(
            str(path), SkippedFactorReason.IMPORT_ERROR, "worker returned no plugin metadata"
        )
    return _plugin_from_payload(path, source_hash, plugin_payload), None


def _directory_signature(path: Path) -> tuple[tuple[str, int, int], ...]:
    if not path.is_dir():
        return ()
    entries: list[tuple[str, int, int]] = []
    for item in sorted(path.iterdir(), key=lambda entry: entry.name):
        if not item.is_file() or item.suffix != ".py" or _skip_name(item.name):
            continue
        try:
            stat = item.stat()
        except OSError:
            continue
        entries.append((item.name, stat.st_mtime_ns, stat.st_size))
    return tuple(entries)


def _skip_name(name: str) -> bool:
    return name.startswith(".") or name.startswith("_") or name == "__pycache__"


def _resolve_factor_dir(factor_dir: str | Path | None) -> Path:
    text = str(factor_dir or "").strip()
    if not text:
        from quantide.config.settings import get_factor_dir

        text = get_factor_dir()
    return external_runtime_path(text)


def _module_name(path: Path, source_hash: str) -> str:
    stem = re.sub(r"[^a-zA-Z0-9_]", "_", path.stem)
    return f"_millionaire_factor_{source_hash[:10]}_{stem}"


def _load_module(path: Path, source_hash: str, raw: bytes) -> ModuleType:
    """Execute the verified source bytes, never a potentially stale adjacent .pyc."""
    name = _module_name(path, source_hash)
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    module = ModuleType(name)
    module.__file__ = str(path)
    module.__package__ = ""
    sys.modules[name] = module
    try:
        exec(compile(raw, str(path), "exec"), module.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _validate_api_version(api_version: object) -> None:
    if isinstance(api_version, bool) or not isinstance(api_version, int):
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "api_version 必须是整数")
    if api_version > PLUGIN_API_VERSION:
        raise _PluginLoadError(
            SkippedFactorReason.INCOMPATIBLE,
            f"插件 api_version={api_version} 高于运行时支持的 {PLUGIN_API_VERSION}",
        )


def _validate_metadata(plugin: object) -> None:
    required = ("factor_id", "display_name", "compute", "group")
    missing = [field for field in required if not getattr(plugin, field, None)]
    if missing:
        raise _PluginLoadError(
            SkippedFactorReason.MISSING_PLUGIN_DECLARATION,
            f"缺少必填元数据: {', '.join(missing)}",
        )
    factor_id = str(getattr(plugin, "factor_id", ""))
    if not _FACTOR_ID.fullmatch(factor_id):
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, f"非法 factor_id: {factor_id}")
    if str(getattr(plugin, "bar_interval", "1d")) not in _INTERVALS:
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "bar_interval 不受支持")
    if str(getattr(plugin, "scope", "time_series")) not in _SCOPES:
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "scope 不受支持")
    if str(getattr(plugin, "price_adjustment", "hfq")) not in _ADJUSTMENTS:
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "price_adjustment 不受支持")
    if str(getattr(plugin, "availability", "bar_close")) not in _AVAILABILITY:
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "availability 不受支持")
    if str(getattr(plugin, "direction", "positive")) not in _DIRECTIONS:
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "direction 不受支持")
    _validate_api_version(getattr(plugin, "api_version", 1))
    columns = getattr(plugin, "required_columns", ())
    if (
        not isinstance(columns, tuple)
        or not columns
        or any(not isinstance(column, str) or not column.strip() for column in columns)
    ):
        raise _PluginLoadError(
            SkippedFactorReason.INVALID_METADATA, "required_columns 必须是非空字符串元组"
        )
    warmup = getattr(plugin, "warmup_bars", 0)
    if not isinstance(warmup, int) or warmup < 0:
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "warmup_bars 必须是非负整数")
    if not callable(getattr(plugin, "compute", None)):
        raise _PluginLoadError(SkippedFactorReason.INVALID_METADATA, "compute 必须可调用")


def _load_plugin(path: Path) -> FactorPlugin:
    raw = path.read_bytes()
    source_hash = hashlib.sha256(raw).hexdigest()[:16]
    try:
        module = _load_module(path, source_hash, raw)
    except SyntaxError as exc:
        raise _PluginLoadError(
            SkippedFactorReason.SYNTAX_ERROR, f"{exc.msg}（第 {exc.lineno} 行）"
        ) from exc
    except ImportError as exc:
        raise _PluginLoadError(SkippedFactorReason.IMPORT_ERROR, str(exc)) from exc
    candidate = getattr(module, "FACTOR_PLUGIN", None)
    if candidate is None:
        raise _PluginLoadError(
            SkippedFactorReason.MISSING_PLUGIN_DECLARATION, "未导出 FACTOR_PLUGIN"
        )
    _validate_metadata(candidate)
    return replace(
        cast(FactorPlugin, candidate),
        source_path=str(path),
        source_hash=source_hash,
        golden_cases=tuple(getattr(candidate, "golden_cases", ()) or ()),
        # ``builtin`` is framework identity, not a user-declarable flag.
        builtin=False,
    )


def _load_candidate(path: Path) -> tuple[FactorPlugin | None, SkippedFactorEntry | None]:
    try:
        return _load_plugin(path), None
    except _PluginLoadError as exc:
        return None, SkippedFactorEntry(str(path), exc.reason, exc.detail)
    except Exception as exc:  # pragma: no cover - defensive isolation
        return None, SkippedFactorEntry(str(path), SkippedFactorReason.IMPORT_ERROR, str(exc))


def _accept_plugin(
    path: Path,
    plugin: FactorPlugin,
    seen: set[str],
    plugins: list[FactorPlugin],
    skipped: list[SkippedFactorEntry],
) -> None:
    if plugin.factor_id in FEATURE_COLS:
        skipped.append(
            SkippedFactorEntry(
                str(path),
                SkippedFactorReason.BUILTIN_ID_CONFLICT,
                f"与内置因子重名: {plugin.factor_id}",
                plugin.factor_id,
            )
        )
        return
    if plugin.factor_id in seen:
        skipped.append(
            SkippedFactorEntry(
                str(path),
                SkippedFactorReason.DUPLICATE_PLUGIN_ID,
                f"重复 factor_id: {plugin.factor_id}",
                plugin.factor_id,
            )
        )
        return
    seen.add(plugin.factor_id)
    plugins.append(plugin)


def _scan_directory(directory: Path) -> tuple[list[FactorPlugin], list[SkippedFactorEntry]]:
    plugins: list[FactorPlugin] = []
    skipped: list[SkippedFactorEntry] = []
    seen: set[str] = set()
    if not directory.is_dir():
        return plugins, skipped
    for path in sorted(directory.glob("*.py"), key=lambda item: item.name):
        if _skip_name(path.name):
            continue
        try:
            source_hash = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        except OSError as exc:
            skipped.append(
                SkippedFactorEntry(str(path), SkippedFactorReason.IMPORT_ERROR, str(exc))
            )
            continue
        plugin, problem = _isolated_candidate(path, source_hash)
        if problem is not None:
            skipped.append(problem)
        elif plugin is not None:
            _accept_plugin(path, plugin, seen, plugins, skipped)
    return plugins, skipped


def _builtin_plugins() -> tuple[FactorPlugin, ...]:
    """Return the framework's own 30m factors (D-43 / FR-6004).

    Imported lazily: ``minute_factors`` imports ``FactorPlugin`` from this
    module, so a module-level import would close the cycle.
    """
    from quantide.factors.minute_factors import MINUTE_FACTOR_PLUGINS

    return MINUTE_FACTOR_PLUGINS


def discover_factor_plugins(factor_dir: str | Path | None = None) -> PluginDiscovery:
    """Scan one flat directory, returning valid plugins and skip diagnostics.

    The result always starts with the built-in 30m factors in their declared
    order, followed by user plugins discovered from ``factor_dir``.  A user file
    that reuses a built-in ID is reported as ``BUILTIN_ID_CONFLICT`` so a
    built-in factor can never be shadowed, and every ID appears at most once.
    """
    try:
        directory = _resolve_factor_dir(factor_dir)
    except ValueError as exc:
        return PluginDiscovery(
            str(factor_dir or ""),
            _builtin_plugins(),
            (
                SkippedFactorEntry(
                    str(factor_dir or ""),
                    SkippedFactorReason.SOURCE_CHECKOUT_REJECTED,
                    str(exc),
                ),
            ),
        )
    signature = _directory_signature(directory)
    key = str(directory)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    plugins, skipped = _scan_directory(directory)
    builtin = _builtin_plugins()
    seen = {plugin.factor_id for plugin in builtin}
    accepted: list[FactorPlugin] = []
    for plugin in plugins:
        if plugin.factor_id in seen:
            skipped.append(
                SkippedFactorEntry(
                    plugin.source_path,
                    SkippedFactorReason.BUILTIN_ID_CONFLICT,
                    f"与内置因子重名: {plugin.factor_id}",
                    plugin.factor_id,
                )
            )
            continue
        seen.add(plugin.factor_id)
        accepted.append(plugin)
    result = PluginDiscovery(str(directory), (*builtin, *accepted), tuple(skipped), signature)
    with _CACHE_LOCK:
        _CACHE[key] = (signature, result)
    return result


def clear_plugin_cache() -> None:
    """Drop cached scans and loaded plugin modules."""
    with _CACHE_LOCK:
        _CACHE.clear()
        for name in [name for name in sys.modules if name.startswith("_millionaire_factor_")]:
            sys.modules.pop(name, None)


def factor_source_hash(factor_id: str) -> str:
    """Return the source hash for a user-authored factor, or an empty string.

    Built-in framework factors (D-48) are not part of a strategy fingerprint.
    """
    plugin = discover_factor_plugins().by_id(factor_id)
    if plugin is None or is_builtin_plugin(plugin):
        return ""
    return plugin.source_hash


def load_factor_plugin(path: str | Path) -> FactorPlugin:
    """Load one plugin file through the bounded worker for a CLI check."""
    candidate = Path(path).expanduser()
    if candidate.suffix != ".py" or not candidate.is_file():
        raise FileNotFoundError(str(candidate))
    source_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()[:16]
    plugin, problem = _isolated_candidate(candidate, source_hash)
    if problem is not None:
        raise PluginContractError(problem.detail)
    if plugin is None:
        raise PluginContractError("无法加载插件")
    return plugin


def _apply_hfq(panel: pl.DataFrame) -> pl.DataFrame:
    columns = [column for column in _OHLC_COLUMNS if column in panel.columns]
    return panel.with_columns(
        (pl.col(column) * pl.col("adjust")).alias(column) for column in columns
    ).drop("adjust")


def _apply_price_adjustment(panel: pl.DataFrame, plugin: FactorPlugin) -> pl.DataFrame:
    if plugin.price_adjustment != "hfq" or "adjust" not in panel.columns:
        return panel
    return _apply_hfq(panel)


def _input_frame(panel: pl.DataFrame, plugin: FactorPlugin) -> tuple[pl.DataFrame, str]:
    date_col = "dt" if plugin.bar_interval != "1d" else "date"
    required = {*plugin.required_columns, "asset", date_col}
    absent = sorted(required - set(panel.columns))
    if absent:
        raise PluginContractError(f"输入面板缺少列: {', '.join(absent)}")
    if plugin.price_adjustment == "hfq" and "adjust" in plugin.required_columns:
        raise PluginContractError(
            "hfq 输入已由框架应用 adjust；required_columns 不能再声明保留列 adjust。"
            '如需原始复权因子，请改用 price_adjustment="raw" 或自定义扩展列名。'
        )
    frame = _apply_price_adjustment(panel, plugin)
    return frame.sort(["asset", date_col]), date_col


def _dataframe_result_frame(
    result: pl.DataFrame, keys: pl.DataFrame, key_columns: list[str], factor_id: str
) -> pl.DataFrame:
    missing = [column for column in (*key_columns, factor_id) if column not in result.columns]
    if missing:
        raise PluginContractError(f"compute 返回的 DataFrame 缺少列: {', '.join(missing)}")
    frame = result.select([*key_columns, factor_id])
    _validate_result_keys(frame, keys, key_columns)
    return keys.join(frame, on=key_columns, how="left")


def _validate_result_keys(frame: pl.DataFrame, keys: pl.DataFrame, key_columns: list[str]) -> None:
    if frame.select(key_columns).is_duplicated().any():
        raise PluginContractError("compute 返回的键重复")
    if frame.height != keys.height:
        raise PluginContractError("compute 返回的 DataFrame 行数与输入不一致")
    missing_keys = keys.join(frame.select(key_columns), on=key_columns, how="anti")
    extra_keys = frame.select(key_columns).join(keys, on=key_columns, how="anti")
    if missing_keys.height or extra_keys.height:
        raise PluginContractError("compute 返回的键集与输入不一致")


def _series_frame(
    result: pl.Series | pl.DataFrame,
    keys: pl.DataFrame,
    date_col: str,
    factor_id: str,
) -> pl.DataFrame:
    key_columns = ["asset", date_col]
    if isinstance(result, pl.Series):
        if result.len() != keys.height:
            raise PluginContractError("compute 返回的 Series 长度与输入不一致")
        frame = keys.with_columns(result.alias(factor_id))
    elif isinstance(result, pl.DataFrame):
        frame = _dataframe_result_frame(result, keys, key_columns, factor_id)
    else:
        raise PluginContractError("compute 必须返回 pl.Series 或 pl.DataFrame")
    values = frame[factor_id]
    if values.dtype in (pl.Float32, pl.Float64):
        invalid = values.is_not_null() & ~values.is_finite()
        if bool(invalid.any()):
            raise PluginContractError("compute 返回了 NaN 或 Inf；预热/缺失值请使用 null")
    return frame


def compute_plugin(
    panel: pl.DataFrame,
    plugin: FactorPlugin,
) -> pl.DataFrame:
    """Compute one plugin and return aligned keys plus the factor column."""
    frame, date_col = _input_frame(panel, plugin)
    keys = frame.select(["asset", date_col])
    try:
        result = plugin.compute(frame)
    except pl.exceptions.ColumnNotFoundError as exc:
        raise PluginContractError(
            f"插件读取了未声明的输入列：{exc}。"
            "远程执行只发送 required_columns 和键列，"
            "请把该列补进 required_columns。"
        ) from exc
    return _series_frame(result, keys, date_col, plugin.factor_id)


def augment_panel_with_plugins(
    panel: pl.DataFrame,
    factor_ids: Iterable[str] | None = None,
    *,
    strict: bool = False,
    interval: str | None = None,
) -> pl.DataFrame:
    """Join selected external factor columns onto a built-in factor panel."""
    discovery = discover_factor_plugins()
    requested = set(factor_ids) if factor_ids is not None else None
    result = panel
    for plugin in external_plugins(discovery):
        if requested is not None and plugin.factor_id not in requested:
            continue
        if interval is not None and plugin.bar_interval != interval:
            continue
        try:
            computed = compute_plugin(panel, plugin)
        except Exception as exc:
            if strict:
                raise
            logger.warning("外部因子计算失败，已跳过 {}: {}", plugin.factor_id, exc)
            continue
        if plugin.factor_id in result.columns:
            result = result.drop(plugin.factor_id)
        result = result.join(computed, on=list(computed.columns[:-1]), how="left")
    return result


__all__ = [
    "FactorPlugin",
    "GoldenCase",
    "PluginBudgetError",
    "PluginContractError",
    "PluginDiscovery",
    "SkippedFactorEntry",
    "SkippedFactorReason",
    "augment_panel_with_plugins",
    "clear_plugin_cache",
    "compute_plugin",
    "discover_factor_plugins",
    "external_plugins",
    "factor_source_hash",
    "is_builtin_plugin",
    "load_factor_plugin",
    "worker_input_frame",
]
