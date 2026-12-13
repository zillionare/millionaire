"""Durable factor presets with strict existence and wind-tunnel validation."""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from filelock import FileLock

from quantide.audit.models import canonical_hash
from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import atomic_path, write_json
from quantide.core.market_time import market_now
from quantide.factors.registry import (
    all_factor_ids,
    cross_interval_alignment_rule,
    factor_interval,
    factor_intervals_map,
)
from quantide.service.factor_audit import factor_wind_tunnel_badge

_PRESET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
LABEL_KINDS = {"raw_return", "excess_mean", "cs_rank"}
DEFAULT_STRATEGY_ID = "LightGBM1DStrategy"


def _preset_root() -> Path:
    root = ensure_app_config_dir() / "presets"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _path(preset_id: str) -> Path:
    if not _PRESET_ID.fullmatch(preset_id):
        raise ValueError("preset_id 必须匹配 ^[a-z0-9][a-z0-9_-]{1,63}$")
    return _preset_root() / f"{preset_id}.json"


def _strategy_class(strategy_id: str) -> Any:
    builtin = _builtin_strategies().get(strategy_id)
    if builtin is not None:
        return builtin
    if strategy_id == "lightgbm_1d":
        return _builtin_strategies()["LightGBM1DStrategy"]
    try:
        from quantide.service.discovery import strategy_loader

        cls = strategy_loader.load_from_cache().get(strategy_id)
        if cls is not None:
            return cls
    except Exception:
        pass
    # A workshop/CLI-authored strategy lives in ``strategy_dir`` as
    # ``<strategy_id>.py`` and is not in the discovery cache until a rescan.
    try:
        from quantide.service.strategy_sources import load_user_strategy

        user = load_user_strategy(strategy_id)
        if user is not None:
            return user
    except Exception:
        pass
    raise ValueError(f"未知策略: {strategy_id}")


_BUILTIN_STRATEGIES: dict[str, Any] | None = None

#: Classes that were once the canonical object for a shipped strategy name.
#: A reload replaces the class object in its module; callers that imported the
#: previous object before the reload must still be recognised as built-ins.
#: User subclasses and same-named lookalikes were never in this set.
_BUILTIN_CLASS_HISTORY: dict[str, set[Any]] = {}

#: Canonical map of a built-in strategy class name to ``(module, attribute)``.
#: The registry resolves each entry at read time so a reloaded shipped module is
#: reflected by identity.  This is the single source of truth other modules
#: import instead of re-listing the built-ins.
BUILTIN_STRATEGY_MODULES: dict[str, tuple[str, str]] = {
    "LightGBM1DStrategy": ("quantide.strategies.example.lightgbm_1d", "LightGBM1DStrategy"),
    "LightGBM30mStrategy": ("quantide.strategies.example.lightgbm_30m", "LightGBM30mStrategy"),
    "LightGBM1MStrategy": ("quantide.strategies.example.lightgbm_1m", "LightGBM1MStrategy"),
    "MonthlyMAStrategy": ("quantide.strategies.example.monthly_ma", "MonthlyMAStrategy"),
    "DualMAStrategy": ("quantide.strategies.example.dual_ma", "DualMAStrategy"),
    "Rule30mStrategy": ("quantide.strategies.templates.rule_30m", "Rule30mStrategy"),
    "RuleRotationStrategy": (
        "quantide.strategies.templates.rule_rotation",
        "RuleRotationStrategy",
    ),
}


def _remember_builtin_classes(classes: dict[str, Any]) -> None:
    """Record each resolved class as a valid canonical object for its name."""
    for name, strategy_class in classes.items():
        if isinstance(strategy_class, type):
            _BUILTIN_CLASS_HISTORY.setdefault(name, set()).add(strategy_class)


def _remember_module_classes(module: Any) -> None:
    """Record a shipped module's current classes before discovery reloads it.

    ``importlib.reload`` keeps the module object but replaces its classes, so a
    class imported earlier (``from ... import DualMAStrategy``) stops being the
    registry's object.  Calling this immediately before the reload preserves
    those exact objects as canonical for their names.  Classes from any other
    module are ignored, so user subclasses are never recorded.
    """
    module_name = getattr(module, "__name__", "")
    for name, (expected_module, attribute) in BUILTIN_STRATEGY_MODULES.items():
        if module_name != expected_module:
            continue
        strategy_class = getattr(module, attribute, None)
        if isinstance(strategy_class, type):
            _BUILTIN_CLASS_HISTORY.setdefault(name, set()).add(strategy_class)


def _was_builtin_class(strategy_class: object) -> bool:
    """Whether ``strategy_class`` is, or was, the canonical object of a built-in.

    The registry is refreshed first, so a reloaded module's current class is
    canonical.  An object captured before that reload remains trusted only if
    the registry itself recorded it; a user subclass or spoofed class was never
    recorded and therefore still fails closed.
    """
    _builtin_strategies()
    return any(strategy_class in history for history in _BUILTIN_CLASS_HISTORY.values())


def _resolve_builtin_sources() -> dict[str, Any]:
    """Import each built-in module and read its current class object."""
    import importlib

    resolved = {
        name: getattr(importlib.import_module(module_name), attribute)
        for name, (module_name, attribute) in BUILTIN_STRATEGY_MODULES.items()
    }
    _remember_builtin_classes(resolved)
    return resolved


def _builtin_strategy_map() -> dict[str, Any]:
    """Return the built-in classes the CLI can check and list, by class name.

    Resolution used to special-case ``LightGBM1DStrategy`` only, so a backtest
    of any other built-in strategy could not be gated by its own identity.
    """
    return _resolve_builtin_sources()


def _builtin_strategies() -> dict[str, Any]:
    """Return the built-in classes, refreshed if a shipped module was reloaded.

    ``StrategyLoader`` may ``importlib.reload`` a shipped module.  Reload keeps
    the module object but replaces the class objects it holds, so the cached
    registry would otherwise point at stale classes and a freshly loaded
    legitimate built-in would fail the ``is``/``issubclass`` identity checks the
    deploy and qualification gates rely on.  Whenever a source's live attribute
    no longer matches the cache, the registry is rebuilt from the live modules.
    Identity stays strict (a reloaded built-in becomes the registry's object
    again; a same-named user class is still a different object).
    """
    global _BUILTIN_STRATEGIES
    import importlib

    if _BUILTIN_STRATEGIES is None:
        _BUILTIN_STRATEGIES = _resolve_builtin_sources()
        return _BUILTIN_STRATEGIES
    stale = False
    for name, (module_name, attribute) in BUILTIN_STRATEGY_MODULES.items():
        module = importlib.import_module(module_name)
        if getattr(module, attribute) is not _BUILTIN_STRATEGIES.get(name):
            stale = True
            break
    if stale:
        _BUILTIN_STRATEGIES = _resolve_builtin_sources()
    return _BUILTIN_STRATEGIES


def class_interval(strategy_cls: Any) -> str:
    raw = getattr(strategy_cls, "BAR_INTERVAL", None) or getattr(strategy_cls, "bar_interval", None)
    return str(raw or "1d").strip()


def _strategy_interval(strategy_id: str) -> str:
    return class_interval(_strategy_class(strategy_id))


def resolve_strategy(strategy_id: str) -> Any:
    """Return the registered strategy class for a preset/backtest command."""
    return _strategy_class(strategy_id)


def strategy_interval(strategy_id: str) -> str:
    """Return the immutable interval declared by one strategy."""
    return _strategy_interval(strategy_id)


def _feature_interval(factor_id: str) -> str:
    """Return a factor's source interval: plugin, built-in 30m, else 1d (D-40)."""
    return factor_interval(factor_id)


def _supports_feature_selection(strategy_id: str) -> bool:
    """Return whether the strategy class accepts a preset feature list.

    An unresolvable strategy keeps the legacy load behaviour: the interval
    check below (for labelled presets) still rejects it, while an old
    factor-only record is not newly invalidated by this capability check.
    """
    try:
        cls = _strategy_class(strategy_id)
    except ValueError:
        return True
    return bool(getattr(cls, "SUPPORTS_FEATURE_SELECTION", False))


def _validate_features(features: list[str], bar_interval: str) -> tuple[str, ...]:
    """Validate a preset's factors under the cross-interval rule (D-40).

    A preset for a ``30m`` or ``1M`` strategy may include ``1d`` factors
    (aligned by D-39); a finer factor for a coarser strategy is rejected.
    """
    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
    from quantide.factors.registry import allowed_factor_intervals

    if not features:
        raise ValueError("因子组合必须至少包含一个因子")
    allowed = allowed_factor_intervals(bar_interval)
    known = set(all_factor_ids()) | set(MINUTE_FACTOR_IDS)
    for factor_id in features:
        if factor_id not in known:
            raise ValueError(f"组合引用缺失因子: {factor_id}")
        interval = _feature_interval(factor_id)
        if interval not in allowed:
            raise ValueError(f"因子 {factor_id} 周期 {interval} 与组合周期 {bar_interval} 不匹配")
        badge = factor_wind_tunnel_badge(factor_id)
        if badge.badge_status == "FAIL":
            raise ValueError(f"组合引用风洞 FAIL 因子: {factor_id}")
    return tuple(features)


@dataclass(frozen=True)
class FactorPreset:
    """One factor combination; only legacy presets may bind strategy parameters."""

    preset_id: str
    name: str
    description: str
    strategy_id: str
    bar_interval: str
    features: tuple[str, ...]
    label_kind: str | None = "raw_return"
    strategy_params: dict[str, Any] = field(default_factory=dict)
    #: D-40: each factor's source interval, recorded so the preset carries the
    #: cross-interval sampling and a source-period change moves the hash.
    feature_intervals: dict[str, str] = field(default_factory=dict)
    #: D-40: canonical cross-interval alignment rule ID shared with strategy_gate.
    alignment_rule: str = ""
    updated_at: str = ""
    preset_hash: str = ""

    def payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "preset_id": self.preset_id,
            "name": self.name,
            "description": self.description,
            "strategy_id": self.strategy_id,
            "bar_interval": self.bar_interval,
            "features": list(self.features),
            "strategy_params": self.strategy_params,
            "updated_at": self.updated_at,
        }
        if self.feature_intervals:
            payload["feature_intervals"] = dict(sorted(self.feature_intervals.items()))
        if self.alignment_rule:
            payload["alignment_rule"] = self.alignment_rule
        if self.label_kind is not None:
            payload["label_kind"] = self.label_kind
        else:
            payload["factor_only"] = True
        return payload

    def compute_hash(self) -> str:
        payload = self.payload()
        payload.pop("updated_at", None)
        return canonical_hash(payload)

    def as_dict(self) -> dict[str, Any]:
        payload = self.payload()
        payload["preset_hash"] = self.preset_hash or self.compute_hash()
        return payload

    def to_config(self) -> dict[str, Any]:
        config: dict[str, Any] = {
            "features": list(self.features),
            "bar_interval": self.bar_interval,
        }
        if self.label_kind is not None:
            config = {**self.strategy_params, **config, "label_kind": self.label_kind}
        return config

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> FactorPreset:
        preset = cls(
            preset_id=_payload_text(payload, "preset_id"),
            name=_payload_text(payload, "name"),
            description=_payload_text(payload, "description"),
            strategy_id=_payload_text(payload, "strategy_id", DEFAULT_STRATEGY_ID),
            bar_interval=_payload_text(payload, "bar_interval", "1d"),
            features=tuple(str(item) for item in _payload_seq(payload, "features")),
            label_kind=None
            if payload.get("factor_only")
            else _payload_text(payload, "label_kind", "raw_return"),
            strategy_params=dict(payload.get("strategy_params") or {}),
            feature_intervals=_payload_str_dict(payload.get("feature_intervals")),
            alignment_rule=_payload_text(payload, "alignment_rule"),
            updated_at=_payload_text(payload, "updated_at"),
            preset_hash=_payload_text(payload, "preset_hash"),
        )
        if preset.preset_hash and preset.preset_hash != preset.compute_hash():
            raise ValueError(f"组合指纹不匹配: {preset.preset_id}")
        return _backfill_legacy_alignment(preset)


def _payload_text(payload: dict[str, Any], key: str, default: str = "") -> str:
    value = payload.get(key)
    return str(value) if value else default


def _payload_seq(payload: dict[str, Any], key: str) -> Any:
    return payload.get(key) or ()


def _payload_str_dict(raw: Any) -> dict[str, str]:
    items = raw.items() if isinstance(raw, dict) else ()
    return {str(key): str(value) for key, value in items}


def _backfill_legacy_alignment(preset: FactorPreset) -> FactorPreset:
    if preset.alignment_rule:
        return preset
    intervals = preset.feature_intervals or _feature_intervals(preset.features)
    rule = cross_interval_alignment_rule(preset.bar_interval, intervals)
    return replace(preset, feature_intervals=intervals, alignment_rule=rule)


def _feature_intervals(features: tuple[str, ...]) -> dict[str, str]:
    """Record each factor's source interval for the preset and its hash (D-40)."""
    return factor_intervals_map(features)


def validate_preset(preset: FactorPreset) -> FactorPreset:
    if not _PRESET_ID.fullmatch(preset.preset_id):
        raise ValueError("preset_id 必须匹配 ^[a-z0-9][a-z0-9_-]{1,63}$")
    if preset.features and not _supports_feature_selection(preset.strategy_id):
        raise ValueError(f"{preset.strategy_id} 不支持自选因子，预设无法保存特征列表")
    if preset.label_kind is not None:
        if preset.label_kind not in LABEL_KINDS:
            raise ValueError(f"不支持的 label_kind: {preset.label_kind}")
        expected_interval = _strategy_interval(preset.strategy_id)
        if preset.bar_interval != expected_interval:
            raise ValueError(
                f"组合周期 {preset.bar_interval} 与策略周期 {expected_interval} 不匹配"
            )
    features = _validate_features(list(preset.features), preset.bar_interval)
    intervals = _feature_intervals(features)
    alignment_rule = cross_interval_alignment_rule(preset.bar_interval, intervals)
    # Compute the hash on the *validated* preset (with features + intervals + rule)
    # so a later ``from_dict`` reproduces it exactly.
    validated = replace(
        preset,
        features=features,
        feature_intervals=intervals,
        alignment_rule=alignment_rule,
    )
    return replace(validated, preset_hash=validated.compute_hash())


def save_preset(
    preset_id: str,
    name: str,
    features: list[str] | tuple[str, ...],
    *,
    description: str = "",
    strategy_id: str = DEFAULT_STRATEGY_ID,
    label_kind: str = "raw_return",
    strategy_params: dict[str, Any] | None = None,
) -> FactorPreset:
    """Validate and atomically persist one preset; missing/FAIL factors abort."""
    if "features" in (strategy_params or {}):
        raise ValueError("strategy_params 不应包含 features，请使用 --features")
    preset = FactorPreset(
        preset_id=preset_id,
        name=name or preset_id,
        description=description,
        strategy_id=strategy_id,
        bar_interval=_strategy_interval(strategy_id),
        features=tuple(features),
        label_kind=label_kind,
        strategy_params=dict(strategy_params or {}),
        updated_at=market_now().isoformat(),
    )
    validated = validate_preset(preset)
    write_json(_path(validated.preset_id), validated.as_dict())
    return validated


def load_preset(preset_id: str, *, validate: bool = True) -> FactorPreset:
    path = _path(preset_id)
    if not path.is_file():
        raise KeyError(f"组合不存在: {preset_id}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"组合文件损坏: {preset_id}") from exc
    preset = FactorPreset.from_dict(payload)
    return validate_preset(preset) if validate else preset


def list_presets(*, validate: bool = False) -> list[FactorPreset]:
    presets: list[FactorPreset] = []
    for path in sorted(_preset_root().glob("*.json")):
        try:
            preset = load_preset(path.stem, validate=validate)
        except (KeyError, ValueError):
            continue
        presets.append(preset)
    return presets


def delete_preset(preset_id: str) -> bool:
    path = _path(preset_id)
    with FileLock(str(path) + ".lock", timeout=30):
        if not path.exists():
            return False
        path.unlink()
        return True


def clone_preset(source_id: str, target_id: str, name: str | None = None) -> FactorPreset:
    source = load_preset(source_id)
    if source.label_kind is None:
        return create_factor_combination(target_id, name or f"{source.name} copy", source.features)
    return save_preset(
        target_id,
        name or f"{source.name} copy",
        source.features,
        description=source.description,
        strategy_id=source.strategy_id,
        label_kind=source.label_kind,
        strategy_params=source.strategy_params,
    )


def preset_updated_at(preset: FactorPreset) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(preset.updated_at)
    except ValueError:
        return None


@dataclass(frozen=True)
class ExamplePreset:
    """A read-only starting point users can save as their own preset.

    Both examples reuse the same machine-learning engine; only the factor
    combination and the wording differ.  Nothing is written until the user
    explicitly saves one.
    """

    preset_id: str
    name: str
    description: str
    features: tuple[str, ...]
    label_kind: str = "raw_return"
    strategy_params: dict[str, Any] = field(default_factory=dict)

    def to_config(self) -> dict[str, Any]:
        return {
            "preset_id": self.preset_id,
            "name": self.name,
            "description": self.description,
            "strategy_id": DEFAULT_STRATEGY_ID,
            "bar_interval": "1d",
            "features": list(self.features),
            "label_kind": self.label_kind,
            "strategy_params": dict(self.strategy_params),
        }


EXAMPLE_PRESETS: tuple[ExamplePreset, ...] = (
    ExamplePreset(
        preset_id="ml_stock_selection_daily",
        name="机器学习选股",
        description=(
            "通用日线选股示例：用一组覆盖趋势、量价与反转的默认因子训练模型，"
            "按预测分数排序。周期为日线；可替换成自己的因子后重新回测。"
        ),
        features=(
            "ma20_slope",
            "ma10_slope",
            "bias_20",
            "rs_board_20d",
            "rev_5d_shrink_vol",
            "clv_money_flow",
        ),
    ),
    ExamplePreset(
        preset_id="momentum_trend_reversal",
        name="动量与趋势反转",
        description=(
            "示例组合：结合中期动量、均线斜率与短期超跌反转，观察动量和反转"
            "两类信号如何共同影响排序。周期为日线；仅作方法示例，不保证有效。"
        ),
        features=("sharpe_mom_20d", "ma20_slope", "bias_5", "rev_5d_shrink_vol"),
    ),
)


def example_presets() -> tuple[ExamplePreset, ...]:
    """Return the built-in example presets without touching disk."""
    return EXAMPLE_PRESETS


def load_example_preset(preset_id: str) -> ExamplePreset:
    """Read an immutable built-in combination by ID."""
    example = next((item for item in EXAMPLE_PRESETS if item.preset_id == preset_id), None)
    if example is None:
        raise KeyError(f"示例组合不存在: {preset_id}")
    return example


def create_factor_combination(
    preset_id: str, name: str, features: list[str] | tuple[str, ...]
) -> FactorPreset:
    """Create a factor-only record without replacing existing data, even on concurrent saves."""
    path = _path(preset_id)
    if any(example.preset_id == preset_id for example in EXAMPLE_PRESETS):
        raise ValueError(f"组合 ID 与内置示例冲突: {preset_id}")
    if not name.strip():
        raise ValueError("请输入组合显示名")
    if not features:
        raise ValueError("请至少选择一个因子")
    preset = validate_preset(
        FactorPreset(
            preset_id,
            name.strip(),
            "",
            DEFAULT_STRATEGY_ID,
            _strategy_interval(DEFAULT_STRATEGY_ID),
            tuple(dict.fromkeys(features)),
            label_kind=None,
            updated_at=market_now().isoformat(),
        )
    )
    with FileLock(str(path) + ".lock", timeout=30):
        if path.exists():
            raise ValueError(f"组合 ID 已存在: {preset_id}")
        _write_combination(path, preset)
    return preset


def _write_combination(path: Path, preset: FactorPreset) -> None:
    """Caller holds the file lock across the compare and the atomic write."""
    with atomic_path(path) as temporary:
        payload = json.dumps(preset.as_dict(), ensure_ascii=False, allow_nan=False)
        temporary.write_text(payload, encoding="utf-8")


def update_factor_combination(
    preset_id: str, name: str, features: list[str], expected_hash: str
) -> FactorPreset:
    """Change only the display name and selection, preserving CLI settings and order."""
    path = _path(preset_id)
    if any(item.preset_id == preset_id for item in EXAMPLE_PRESETS):
        raise ValueError("内置示例只读，请先复制。")
    if not name.strip():
        raise ValueError("请输入组合显示名")
    with FileLock(str(path) + ".lock", timeout=30):
        current = load_preset(preset_id, validate=False)
        if current.preset_id != preset_id or current.compute_hash() != expected_hash:
            raise ValueError("组合已被修改，请重新打开后再编辑。")
        # Checkbox order follows the picker tabs, not the saved training column order.
        kept = [key for key in current.features if key in features]
        updated = validate_preset(
            replace(
                current,
                name=name.strip(),
                features=tuple(dict.fromkeys(kept + features)),
                updated_at=market_now().isoformat(),
            )
        )
        _write_combination(path, updated)
        return updated


def resolve_preset_selection(selection: str) -> FactorPreset:
    """Resolve a wizard/CLI selector: ``example:<id>`` or a saved preset ID."""
    source, _, preset_id = str(selection).partition(":")
    try:
        if source == "example":
            return FactorPreset.from_dict(load_example_preset(preset_id).to_config())
        return load_preset(str(selection), validate=False)
    except KeyError as exc:
        raise ValueError(f"因子组合不存在: {selection}") from exc


def apply_backtest_combination(
    config: dict[str, Any], selection: object, interval: str, *, supports_features: bool
) -> None:
    """Resolve a submitted selector ID, replacing any manual factor selection.

    The backtest wizard keeps the two inputs mutually exclusive in the UI; on
    the server a submitted combination always wins and the manual checkbox
    values are discarded.
    """
    if not selection:
        return
    if not supports_features:
        raise ValueError("此策略不支持因子组合")
    config.pop("features", None)
    preset = resolve_preset_selection(str(selection))
    if preset.bar_interval != interval:
        raise ValueError(f"因子组合周期 {preset.bar_interval} 与策略周期 {interval} 不匹配")
    config["features"] = list(_validate_features(list(preset.features), interval))


def save_example_preset(preset_id: str, *, name: str | None = None) -> FactorPreset:
    """Persist one legacy example preset for CLI and research clients.

    Existing user files are never overwritten: copying an example twice is a
    no-op error the UI turns into an inline message.
    """
    example = load_example_preset(preset_id)
    target = _path(example.preset_id)
    if target.exists():
        raise ValueError(f"组合 ID 已存在: {example.preset_id}")
    return save_preset(
        example.preset_id,
        name or example.name,
        list(example.features),
        description=example.description,
        strategy_id=DEFAULT_STRATEGY_ID,
        label_kind=example.label_kind,
        strategy_params=dict(example.strategy_params),
    )


def copy_example_preset(example_id: str) -> FactorPreset:
    """Copy a read-only example into a fresh user combination ID.

    The example itself is never modified, and an existing combination is never
    overwritten: the copied ID is suffixed until it is free.
    """
    example = load_example_preset(example_id)
    base = f"{example.preset_id}_copy"
    candidate = base
    suffix = 2
    while _path(candidate).exists():
        candidate = f"{base}{suffix}"
        suffix += 1
    return create_factor_combination(candidate, f"{example.name} 副本", example.features)


__all__ = [
    "DEFAULT_STRATEGY_ID",
    "EXAMPLE_PRESETS",
    "ExamplePreset",
    "FactorPreset",
    "LABEL_KINDS",
    "clone_preset",
    "copy_example_preset",
    "delete_preset",
    "example_presets",
    "list_presets",
    "load_preset",
    "resolve_strategy",
    "save_example_preset",
    "save_preset",
    "strategy_interval",
    "update_factor_combination",
    "validate_preset",
]
