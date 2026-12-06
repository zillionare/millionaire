"""Strategy backtest config."""

import ast
import base64
import datetime
import json
import re
from collections.abc import Mapping
from typing import Any, cast

import arrow
from fasthtml.common import *
from monsterui.all import *
from starlette.requests import Request

from quantide.core.strategy import BaseStrategy
from quantide.service.discovery import strategy_loader
from quantide.service.risk_programs import (
    ALLOW_SAME_BAR_REPURCHASE_KEY,
    RISK_PROGRAMS_KEY,
    available_risk_programs,
    normalize_risk_programs,
)
from quantide.web.pages.strategy_deploy_views import (
    _removed_risk_warning,
)
from quantide.web.pages.strategy_format import (
    _coerce_form_value,
    _coerce_parameter_text,
)
from quantide.web.pages.strategy_param_meta import MULTI_VALUE_PARAMS
from quantide.web.pages.strategy_routes import (
    BROKER_FEE_PARAM_DEFAULTS,
    LEGACY_TRADE_KEYS,
    TRADE_PARAM_KEYS,
)


def _append_selected_risk_programs(
    by_id: Mapping[str, dict[str, Any]],
    form: Mapping[str, Any],
    programs: list[dict[str, Any]],
    raw_ids: list[object],
    selected: list[dict[str, Any]],
) -> None:
    """Append selected risk programs."""
    for index, program_id in enumerate(raw_ids):
        program_id = str(program_id)
        program = by_id.get(program_id)
        if program is None:
            raise ValueError(f"不支持的回测风控程序: {program_id}")
        params = dict(program.get("params") or {})
        for key, _default in params.items():
            raw = form.get(f"risk_param_{programs.index(program)}_{key}")
            if raw is not None and str(raw).strip():
                params[key] = _coerce_form_value(raw)
        priority = _coerce_form_value(form.get(f"risk_priority_{programs.index(program)}", index))
        selected.append({"id": program_id, "params": params, "priority": priority})


def _parse_param_value(param_name: str, values: list[Any]) -> Any:
    """Turn one submitted parameter's raw values into its final value."""
    if param_name in {"symbol", "symbols"}:
        return _parse_symbols(values, single=param_name == "symbol")
    if param_name in MULTI_VALUE_PARAMS:
        return list(dict.fromkeys(values))
    if len(values) > 1:
        values = list(dict.fromkeys(values))
        if len(values) > 1:
            return values
    return _coerce_parameter_text(values[0])


def _parse_params(form: Mapping[str, Any], prefix: str = "param_") -> dict[str, Any]:
    """解析回测表单参数。

    同名多值字段（例如因子勾选）会解析成列表；多选字段即使全部取消，
    也会提交一个空标记，从而保留“显式为空”的语义。
    """
    config: dict[str, Any] = {}
    getlist = getattr(form, "getlist", None)
    for k in form.keys():
        if not k.startswith(prefix):
            continue
        param_name = k[len(prefix) :]
        raw = list(getlist(k)) if callable(getlist) else [form[k]]
        values = [v for v in raw if not (isinstance(v, str) and not v.strip())]
        if not values:
            if param_name in MULTI_VALUE_PARAMS and raw:
                config[param_name] = []
            continue
        config[param_name] = _parse_param_value(param_name, values)
    from quantide.service.backtest_params import normalize_fee_keys

    return normalize_fee_keys(config)


def _parse_symbols(values: list[Any], *, single: bool) -> str | list[str]:
    codes = list(dict.fromkeys(code for value in values for code in _symbol_tokens(value)))
    if not codes or any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code) for code in codes):
        raise ValueError("请输入合法证券代码，例如 000001.SZ；多个代码用英文逗号或分号分隔。")
    if single and len(codes) != 1:
        raise ValueError("此策略只接受一个证券代码。")
    return codes[0] if single else codes


def _symbol_tokens(value: Any) -> list[str]:
    text = str(value).strip()
    # Older parameter editors serialize lists with str(list), not JSON.
    if text.startswith("["):
        try:
            decoded = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            decoded = None
        if isinstance(decoded, list) and all(isinstance(code, str) for code in decoded):
            return [code.strip().upper() for code in decoded]
    return [code.strip().upper() for code in re.split(r"[,;]", text) if code.strip()]


def _split_backtest_params(
    default_params: dict[str, Any], strategy_cls: type[Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """拆分策略参数与交易参数。

    ``fill_mode``/``slippage`` are derived from the strategy's declared contract,
    not from a fixed wizard default: a legacy strategy that only declares
    ``cheat_on_close``, ``fill_timing`` or ``slippage_pct`` (on the class or in
    ``default_config()``) must render the mode it will actually run with, and the
    legacy keys are removed from the editable parameter area.

    Args:
        default_params: 策略默认参数。
        strategy_cls: 策略类，用于解析类属性上声明的成交口径。

    Returns:
        tuple: (策略参数, 交易参数)。
    """
    from quantide.service.backtest_options import resolve_execution, resolve_slippage

    legacy_keys = set(LEGACY_TRADE_KEYS)
    strategy_params = {
        key: value
        for key, value in default_params.items()
        if key not in TRADE_PARAM_KEYS and key not in legacy_keys
    }
    trade_params = {key: value for key, value in default_params.items() if key in TRADE_PARAM_KEYS}
    trade_params["fill_mode"] = resolve_execution(default_params, strategy_cls).mode
    trade_params["slippage"] = resolve_slippage(default_params)
    for key, value in BROKER_FEE_PARAM_DEFAULTS.items():
        trade_params.setdefault(key, value)
    return strategy_params, trade_params


def _decode_backtest_prefill(req: Request | None) -> dict[str, Any]:
    """解析回测向导的预填参数（参数优化结果回填）。

    Args:
        req: 请求对象。

    Returns:
        dict: 预填内容；无有效预填时返回空字典。
    """
    query = getattr(req, "query_params", {}) or {}
    raw = query.get("prefill")
    if not raw:
        return {}
    try:
        padded = raw + "=" * (-len(raw) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _backtest_form_values(
    form: Mapping[str, object],
) -> tuple[datetime.date, datetime.date, float]:
    """Parse and validate the date and cash fields of a backtest run request."""
    start_value = form.get("start_date")
    end_value = form.get("end_date")
    cash_value = form.get("initial_cash", "1000000")
    if (
        not isinstance(start_value, str)
        or not isinstance(end_value, str)
        or not isinstance(cash_value, str)
    ):
        raise ValueError("Invalid backtest form values")
    return arrow.get(start_value).date(), arrow.get(end_value).date(), float(cash_value)


def _parse_risk_program_selection(
    form: Mapping[str, Any], strategy_cls: type[BaseStrategy], interval: str
) -> tuple[list[dict[str, Any]], bool]:
    """Parse and server-validate risk IDs, priorities, and parameters."""
    if not form.get("risk_selection_present"):
        raise KeyError("risk selection was not submitted")
    getlist = getattr(form, "getlist", None)
    raw_ids = (
        list(getlist("risk_program_id"))
        if callable(getlist)
        else ([form.get("risk_program_id")] if form.get("risk_program_id") else [])
    )
    # Browsers omit unchecked boxes, while a few form adapters represent an
    # explicit empty selection as a single blank value.  Both mean no risk
    # program was selected when the presence marker is submitted.
    raw_ids = [value for value in raw_ids if str(value or "").strip()]
    programs = available_risk_programs(strategy_cls, interval)
    by_id = {str(item["id"]): item for item in programs}
    selected: list[dict[str, Any]] = []
    _append_selected_risk_programs(by_id, form, programs, raw_ids, selected)
    normalized = normalize_risk_programs(
        selected,
        host_strategy_cls=strategy_cls,
        frame_type=interval,
    )
    values = (
        list(getlist(ALLOW_SAME_BAR_REPURCHASE_KEY))
        if callable(getlist)
        else [form.get(ALLOW_SAME_BAR_REPURCHASE_KEY)]
    )
    allow_same_bar = any(str(value).lower() == "true" for value in values)
    return normalized, allow_same_bar


_EDITABLE_DEPLOY_KEYS = ("commission", "stamp_duty", "transfer_fee", "min_commission")


def _form_to_config(
    form: Mapping[str, Any],
    base_config: dict[str, Any],
    editable_keys: tuple[str, ...] = _EDITABLE_DEPLOY_KEYS,
) -> dict[str, Any]:
    """把 form 中允许覆盖的字段合并到 base_config。

    默认只允许交易费用（``custom_commission`` 等）覆盖；策略参数
    始终沿用回测配置，防止转入后偏离回测结果。
    """
    out: dict[str, Any] = dict(base_config)
    for key in editable_keys:
        form_key = f"custom_{key}"
        if form_key in form:
            out[key] = _coerce_form_value(form[form_key])
        elif key not in out:
            out[key] = BROKER_FEE_PARAM_DEFAULTS.get(key)
    from quantide.service.backtest_params import normalize_fee_keys

    return normalize_fee_keys(out)


def _default_wizard_features(
    strategy_cls: Any,
    prefill: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return initial checked factor IDs for the backtest wizard."""
    prefill_params = (prefill or {}).get("params")
    if isinstance(prefill_params, Mapping) and prefill_params.get("features"):
        return tuple(str(item) for item in prefill_params["features"])
    defaults = getattr(strategy_cls, "DEFAULT_FEATURES", None) if strategy_cls else None
    return tuple(str(item) for item in defaults) if defaults else ()


def default_features_outside_catalog(strategy_cls: Any, interval: str) -> bool:
    """Whether a strategy's default model features are not pickable factors.

    ``LightGBM1MStrategy`` derives its defaults from monthly bars
    (``momentum``/``volatility``/``last_return``); the factor picker only lists
    catalog factors, so an empty picker selection means "keep the documented
    default" rather than "no factors chosen".  A strategy without declared
    defaults, or whose defaults are all pickable, still requires a selection.
    """
    defaults = tuple(str(item) for item in getattr(strategy_cls, "DEFAULT_FEATURES", ()) or ())
    if not defaults:
        return False
    from quantide.factors.registry import allowed_factor_intervals, feature_groups

    catalog = {
        name
        for current in allowed_factor_intervals(interval)
        for names in feature_groups(current).values()
        for name in names
    }
    return any(name not in catalog for name in defaults)


def apply_backtest_features(
    config: dict[str, Any],
    form: Mapping[str, Any],
    strategy_cls: Any,
    interval: str,
) -> None:
    """Resolve a submitted preset/manual feature set, or keep a declared default.

    Every feature-selecting strategy must submit a combination or check at least
    one factor, except when its ``DEFAULT_FEATURES`` are not catalog factors
    (the 1M monthly features): then an empty selection keeps that default.
    """
    import importlib

    presets = importlib.import_module("quantide.service.factor_presets")
    presets.apply_backtest_combination(
        config, form.get("preset_id"), interval, supports_features=True
    )
    if config.get("features"):
        return
    if default_features_outside_catalog(strategy_cls, interval):
        config.pop("features", None)
        return
    raise ValueError("请选择一个因子组合，或至少勾选一个因子。")


def _deployment_risk_config(
    form: Mapping[str, Any],
    base_config: dict[str, Any],
    strategy_name: str,
    interval: str = "1d",
) -> tuple[dict[str, Any], str]:
    """Validate inherited/edited risk choices for a paper/live deployment."""
    config = dict(base_config or {})
    source = dict(base_config or {})
    if form.get("risk_selection_present"):
        strategy_cls = strategy_loader.load_from_cache().get(strategy_name)
        if strategy_cls is None:
            raise ValueError("源回测策略不存在，无法校验风控程序")
        selected, allow_same_bar = _parse_risk_program_selection(
            form, cast(type[BaseStrategy], strategy_cls), interval
        )
        config[RISK_PROGRAMS_KEY] = selected
        config[ALLOW_SAME_BAR_REPURCHASE_KEY] = allow_same_bar
        return config, _removed_risk_warning(source, selected, interval=interval)
    if RISK_PROGRAMS_KEY in config:
        strategy_cls = strategy_loader.load_from_cache().get(strategy_name)
        if strategy_cls is not None:
            config[RISK_PROGRAMS_KEY] = normalize_risk_programs(
                config[RISK_PROGRAMS_KEY],
                host_strategy_cls=cast(type[BaseStrategy], strategy_cls),
                frame_type=interval,
            )
    return config, ""
