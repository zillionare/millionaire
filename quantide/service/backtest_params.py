"""回测参数与默认值的比较。

回测报告列表的参数列只展示"用户改过的参数"，因此需要把一次回测实际使用的
配置与默认配置逐项比较：策略默认参数 + Broker 费用默认参数 + 全部因子。
"""

from __future__ import annotations

import math
from typing import Any

DEFAULT_FEE_PARAMS: dict[str, float] = {
    "commission": 1e-4,
    "stamp_duty": 5e-4,
    "transfer_fee": 1e-5,
    "min_commission": 5.0,
}

#: 费用类参数不参与"是否被修改"的比较（它们由 Broker 固定，不来自策略表单）。
FEE_PARAM_KEYS = tuple(DEFAULT_FEE_PARAMS)

#: 因子选择参数名。
FEATURE_PARAM_KEY = "features"

#: R-04: the legacy fee key accepted on input; ``stamp_duty`` is the canonical name.
_STAMP_DUTY_ALIAS = "stamp_tax"


def _present_value(mapping: dict[str, Any], key: str) -> bool:
    if key not in mapping or mapping[key] is None:
        return False
    value = mapping[key]
    return not (isinstance(value, str) and not value.strip())


def _parse_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是数字，不能是布尔值: {value!r}")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是有效数字: {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} 必须是有限数字: {value!r}")
    return parsed


def _try_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def normalize_fee_keys(config: dict[str, Any] | None) -> dict[str, Any]:
    """Fold legacy fee aliases into canonical keys and reject conflicting pairs.

    ``stamp_tax`` folds into ``stamp_duty``. Supplying both ``stamp_duty`` and
    ``stamp_tax`` (or both ``slippage`` and ``slippage_pct`` as finite numbers)
    with unequal values raises ``ValueError`` (N-6, R-04).
    """
    out = dict(config or {})
    has_duty = _present_value(out, "stamp_duty")
    has_tax = _present_value(out, _STAMP_DUTY_ALIAS)
    if has_duty and has_tax:
        duty_val = _parse_finite_float(out["stamp_duty"], "stamp_duty")
        tax_val = _parse_finite_float(out[_STAMP_DUTY_ALIAS], _STAMP_DUTY_ALIAS)
        if not math.isclose(duty_val, tax_val, rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError(f"费用参数冲突：stamp_duty={duty_val} 与 stamp_tax={tax_val} 不一致")
    elif has_tax and not has_duty:
        out["stamp_duty"] = out[_STAMP_DUTY_ALIAS]
    out.pop(_STAMP_DUTY_ALIAS, None)

    slip = _try_finite_float(out.get("slippage"))
    slip_pct = _try_finite_float(out.get("slippage_pct"))
    if (
        slip is not None
        and slip_pct is not None
        and not math.isclose(slip, slip_pct, rel_tol=1e-9, abs_tol=1e-12)
    ):
        raise ValueError(f"滑点参数冲突：slippage={slip} 与 slippage_pct={slip_pct} 不一致")
    return out


def resolve_fee_config(config: dict[str, Any] | None) -> dict[str, float]:
    """Return canonical fee and slippage settings from one shared entry point (N-6, R-04)."""
    from quantide.service.backtest_options import resolve_slippage

    cleaned = normalize_fee_keys(config)

    def _fee(key: str, default: float) -> float:
        parsed = _try_finite_float(cleaned.get(key))
        return parsed if parsed is not None else default

    return {
        "commission": _fee("commission", DEFAULT_FEE_PARAMS["commission"]),
        "stamp_duty": _fee("stamp_duty", DEFAULT_FEE_PARAMS["stamp_duty"]),
        "transfer_fee": _fee("transfer_fee", DEFAULT_FEE_PARAMS["transfer_fee"]),
        "min_commission": _fee("min_commission", DEFAULT_FEE_PARAMS["min_commission"]),
        "slippage": float(resolve_slippage(cleaned)),
        "auction_epsilon": _fee("auction_epsilon", 0.001),
    }


def default_backtest_params(strategy_cls: Any = None) -> dict[str, Any]:
    """回测的默认参数。

    Args:
        strategy_cls: 策略类；为空时只返回费用与因子默认值。

    Returns:
        dict: 默认参数字典。
    """
    from quantide.factors.registry import all_factor_ids

    interval = str(getattr(strategy_cls, "BAR_INTERVAL", "1d")) if strategy_cls else "1d"
    defaults: dict[str, Any] = dict(DEFAULT_FEE_PARAMS)
    default_features = getattr(strategy_cls, "DEFAULT_FEATURES", None) if strategy_cls else None
    defaults[FEATURE_PARAM_KEY] = (
        list(default_features) if default_features is not None else list(all_factor_ids(interval))
    )
    if strategy_cls is not None:
        params = getattr(strategy_cls, "PARAMS", None)
        if not isinstance(params, dict):
            config_fn = getattr(strategy_cls, "default_config", None)
            params = config_fn() if callable(config_fn) else {}
        if isinstance(params, dict):
            defaults.update(params)
    return defaults


def _values_equal(left: Any, right: Any) -> bool:
    """比较两个参数值（数值带容差）。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return bool(left) == bool(right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) <= max(1e-9, abs(float(right)) * 1e-6)
    if isinstance(left, (list, tuple, set)) and isinstance(right, (list, tuple, set)):
        return sorted(str(item) for item in left) == sorted(str(item) for item in right)
    return bool(left == right)


def changed_params(config: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """返回与默认值不同的参数。

    Args:
        config: 回测实际使用的配置。
        defaults: 默认配置。

    Returns:
        dict: 被修改的参数（保持配置中的顺序）。
    """
    changed: dict[str, Any] = {}
    for key, value in (config or {}).items():
        if key in FEE_PARAM_KEYS:
            # 费用参数由 Broker 固定，不视为用户修改
            continue
        if key == FEATURE_PARAM_KEY:
            if _values_equal(value, defaults.get(FEATURE_PARAM_KEY, value)):
                continue
            changed[key] = value
            continue
        if key not in defaults:
            changed[key] = value
            continue
        if not _values_equal(value, defaults[key]):
            changed[key] = value
    return changed


def format_changed_params(config: dict[str, Any], defaults: dict[str, Any]) -> str:
    """格式化"仅显示被修改的参数"的文本。

    Args:
        config: 回测实际使用的配置。
        defaults: 默认配置。

    Returns:
        str: 参数文本；没有修改时返回 ``默认``。
    """
    changed = changed_params(config, defaults)
    if not changed:
        return "默认"
    items = []
    for key, value in changed.items():
        if key == FEATURE_PARAM_KEY:
            items.append(f"因子={len(value or [])}项")
            continue
        if isinstance(value, (list, tuple, set)):
            items.append(f"{key}={len(value)}项")
            continue
        if isinstance(value, float):
            items.append(f"{key}={value:g}")
            continue
        items.append(f"{key}={value}")
    return ", ".join(items)
