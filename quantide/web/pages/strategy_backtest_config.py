"""Strategy backtest config."""

import ast
import base64
import datetime
import json
import re
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlencode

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


def backtest_date_defaults_and_hint(interval: str) -> tuple[str, str, Any | None]:
    """Return ``(default_start, default_end, hint_node)`` aligned to local bars."""
    import fasthtml.common as fh

    from quantide.service.data_coverage import default_backtest_date_window

    default_start, default_end, local_range = default_backtest_date_window(interval)
    if local_range is None:
        return default_start, default_end, None
    minute = interval.lower() == "30m"
    hint = fh.P(
        f"本地已有数据：{local_range[0]} ～ {local_range[1]}（同步入口：",
        fh.A(
            "数据同步 → 沪深 30 分钟线" if minute else "日线完整性 → 手动补全",
            href=_MINUTE_SYNC_URL if minute else "/data/market/?tab=update",
            cls="text-blue-600 underline hover:text-blue-700",
        ),
        "）。",
        cls="text-xs text-gray-500 mb-2 pl-26",
    )
    return default_start, default_end, hint


_BACKTEST_MODAL_CLOSE_CLS = "q-btn q-btn--ghost text-sm"


_MINUTE_SYNC_URL = "/system/jobs/#minute30-sync"


def _technical_details(error: Exception, note: str) -> Any:
    import fasthtml.common as fh

    return fh.Details(
        fh.Summary("查看技术详情", cls="cursor-pointer text-xs text-gray-500 select-none"),
        fh.P(note, cls="mt-2 text-xs text-gray-600"),
        fh.P(str(error), cls="mt-2 text-xs text-gray-500 whitespace-pre-wrap break-all"),
        cls="mt-3 rounded border border-gray-200 bg-gray-50 px-3 py-2",
    )


def _gap_datasets(error: Exception) -> tuple[str, ...]:
    """Return the dataset names named by a coverage/readiness error, if any."""
    return tuple(
        dict.fromkeys(
            str(gap.dataset) for gap in _error_gaps(error) if getattr(gap, "dataset", None)
        )
    )


def _error_gaps(error: Exception) -> tuple[Any, ...]:
    report = getattr(error, "report", None)
    return tuple(getattr(report, "gaps", None) or ())


def _gap_assets(error: Exception) -> tuple[str, ...]:
    """Symbols a daily/readiness report says are missing in the window."""
    return tuple(
        dict.fromkeys(str(gap.asset) for gap in _error_gaps(error) if getattr(gap, "asset", None))
    )


def minute_gap_symbols(error: Exception) -> tuple[str, ...]:
    """Symbols whose requested 30-minute window has no closed bar."""
    report = getattr(error, "report", None)
    return tuple(str(symbol) for symbol in (getattr(report, "missing", None) or _gap_assets(error)))


def _is_minute_data_gap(error: Exception) -> bool:
    """Whether the failure is about minute bars, not the daily/date window.

    A 30m run can fail its daily coverage first; that remedy really is the
    daily-data entry, so daily gaps take precedence whenever they are reported.
    """
    from quantide.service.data_coverage import DataCoverageError, MinuteCoverageReport

    datasets = set(_gap_datasets(error))
    if "bars:1d" in datasets:
        return False
    if "bars:30m" in datasets or isinstance(getattr(error, "report", None), MinuteCoverageReport):
        return True
    if "bars:30m" in str(error) and "bars:1d" not in str(error):
        return True
    return isinstance(error, DataCoverageError) and "30 分钟" in str(error)


def market_update_href(start: str | None, end: str | None) -> str:
    """Daily-data repair entry; only the date range is supported there."""
    params = ["tab=update"]
    if start:
        params.append(f"start_date={start}")
    if end:
        params.append(f"end_date={end}")
    return f"/data/market/?{'&'.join(params)}"


def _requested_window(form: Mapping[str, object]) -> tuple[str, str, str]:
    req_start = str(form.get("start_date") or "").strip()
    req_end = str(form.get("end_date") or "").strip()
    interval = str(form.get("interval") or "1d").strip() or "1d"
    return req_start, req_end, interval


def _minute_gap_parts(error: Exception, form: Mapping[str, object]) -> tuple[Any, str]:
    """Explain per-symbol/30m-slot gaps without blaming the chosen dates."""
    import fasthtml.common as fh

    req_start, req_end, _ = _requested_window(form)
    span = f"{req_start or '?'} ～ {req_end or '?'}"
    symbols = minute_gap_symbols(error)
    target = "、".join(symbols[:5])
    if len(symbols) > 5:
        target += f"等 {len(symbols)} 只股票"
    summary = f"{span}，{target}缺少回测所需的 30 分钟行情。"
    check = urlencode(dict(start_date=req_start, end_date=req_end, assets=",".join(symbols)))
    body = fh.Div(
        fh.P(summary, cls="text-sm text-red-700 font-medium mb-2 break-words"),
        fh.P(
            "不一定是回测日期选错。请在「数据同步」里找到「沪深 30 分钟线」，点击「立即同步」，"
            "下载完成后再运行回测。",
            cls="text-sm text-gray-700 mb-2",
        ),
        fh.P(
            "本次会下载全部沪深股票最近一年的可用分钟线，不改变自动同步范围。",
            cls="text-xs text-gray-500",
        ),
        fh.A("检查 30 分钟线完整性", href=f"/data/market/minute30?{check}", cls="q-btn q-btn--sm"),
        _technical_details(
            error,
            "日线手动补全不能补 30 分钟线。暂不支持指定任意区间或只补单个标的。"
            "北交所分钟线不在 BaoStock 覆盖内。缺失的时段（10:00 至 15:00 的闭合时段）"
            "不会用日线或未闭合 K 线代替。",
        ),
    )
    return body, _MINUTE_SYNC_URL


def _daily_gap_parts(error: Exception, form: Mapping[str, object]) -> tuple[Any, str]:
    """Explain daily-data gaps; dates may or may not need to change."""
    import fasthtml.common as fh

    from quantide.service.data_coverage import default_backtest_date_window
    from quantide.web.pages.data_market import _valid_iso_date

    req_start, req_end, _ = _requested_window(form)
    _, _, local_range = default_backtest_date_window("1d")
    assets = _gap_assets(error)
    start, end = _valid_iso_date(req_start), _valid_iso_date(req_end)
    if assets:
        target = "、".join(assets[:5])
        summary = f"所选区间缺少 {target} 的本地日线数据。"
    elif local_range and start and end and (start < local_range[0] or end > local_range[1]):
        summary = (
            f"所选回测区间（{start} ～ {end}）超出本地已有数据范围"
            f"（{local_range[0]} ～ {local_range[1]}）。"
        )
    else:
        summary = "所选区间缺少回测所需的历史数据。"
    body = fh.Div(
        fh.P(summary, cls="text-sm text-red-700 font-medium mb-2"),
        fh.P(
            "日期可以不变。请前往「日线完整性 → 手动补全」，确认日期并同步，完成后重试回测。",
            cls="text-sm text-gray-600 mb-2",
        ),
        _technical_details(
            error,
            "手动补全按日期范围同步，不支持按单个标的或回测周期筛选。停牌期间可能没有行情。",
        ),
    )
    href = market_update_href(start, end)
    return body, href


def _missing_data_modal_parts(error: Exception, form: Mapping[str, object]) -> tuple[Any, str]:
    """Return the body and the primary repair link for a data-gap error."""
    if _is_minute_data_gap(error):
        return _minute_gap_parts(error, form)
    return _daily_gap_parts(error, form)


def build_backtest_error_modal(
    error: Exception,
    form: Mapping[str, object],
    *,
    dialog_modal: Any,
    close_button: Any,
) -> Any:
    """Build the backtest failure modal with actionable guidance for missing local history."""
    import fasthtml.common as fh

    from quantide.data.datasets.readiness import DatasetNotReady
    from quantide.service.data_coverage import DataCoverageError

    if isinstance(error, (DatasetNotReady, DataCoverageError)):
        body, repair_href = _missing_data_modal_parts(error, form)
        minute_gap = repair_href == _MINUTE_SYNC_URL
        repair_label = "前往数据同步" if minute_gap else "前往行情数据补全"
        actions = fh.Div(
            fh.A(repair_label, href=repair_href, cls="q-btn q-btn--primary text-sm"),
            close_button("返回修改回测设置", cls=_BACKTEST_MODAL_CLOSE_CLS),
            cls="flex flex-wrap items-center justify-end gap-2",
        )
        return dialog_modal(
            "回测启动失败", body, actions, modal_id="backtest-error-modal", width_cls="max-w-lg"
        )
    return dialog_modal(
        "回测启动失败",
        fh.P(f"回测失败: {error}", cls="text-sm text-red-600 whitespace-pre-wrap"),
        close_button("关闭", cls=_BACKTEST_MODAL_CLOSE_CLS),
        modal_id="backtest-error-modal",
        width_cls="max-w-lg",
    )


def _adjusted_hidden_inputs(form: Mapping[str, object], adj_start: str, adj_end: str) -> list[Any]:
    import fasthtml.common as fh

    pairs = list(form.multi_items()) if hasattr(form, "multi_items") else list(form.items())
    nodes = [
        fh.Input(type="hidden", name=str(key), value=str(val))
        for key, val in pairs
        if str(key) not in {"start_date", "end_date"} and isinstance(val, str)
    ]
    nodes.append(fh.Input(type="hidden", name="start_date", value=adj_start))
    nodes.append(fh.Input(type="hidden", name="end_date", value=adj_end))
    return nodes


def _parse_range_mismatch(
    form: Mapping[str, object],
) -> tuple[tuple[str, str], tuple[str, str], tuple[str, str]] | None:
    from quantide.service.data_coverage import check_local_backtest_range

    raw_start = str(form.get("start_date") or "").strip()
    raw_end = str(form.get("end_date") or "").strip()
    try:
        req_start = datetime.date.fromisoformat(raw_start)
        req_end = datetime.date.fromisoformat(raw_end)
    except ValueError:
        return None
    if req_start > req_end:
        return None
    interval = str(form.get("interval") or "1d").strip() or "1d"
    mismatch = check_local_backtest_range(req_start, req_end, interval)
    if mismatch is None:
        return None
    return (raw_start, raw_end), mismatch[0], mismatch[1]


def maybe_backtest_range_confirm_modal(
    name: str,
    form: Mapping[str, object],
    *,
    dialog_modal: Any,
    close_button: Any,
) -> Any | None:
    """Prompt user to adjust dates to local coverage when requested range exceeds local bars."""
    import fasthtml.common as fh

    parsed = _parse_range_mismatch(form)
    if parsed is None:
        return None
    raw_range, local_range, adjusted = parsed
    minute = str(form.get("interval") or "").lower() == "30m"
    body = fh.Div(
        fh.P(
            f"所选回测区间（{raw_range[0]} ～ {raw_range[1]}）超出本地已有数据范围"
            f"（{local_range[0]} ～ {local_range[1]}）。",
            cls="text-sm text-amber-800 font-medium mb-2",
        ),
        fh.P(
            f"是否自动调整为本地可用范围（{adjusted[0]} ～ {adjusted[1]}）并立即开始回测？",
            cls="text-sm text-gray-700 mb-2",
        ),
        fh.P(
            "也可以前往「数据同步」补齐沪深 30 分钟线，最多补齐最近一年。"
            if minute
            else "也可以保持日期不变，先去「日线完整性 → 手动补全」同步这段历史日线后再运行；"
            "若缺口属于不可补全（停牌或数据源未提供），系统会保持缺失而不会补造数据。",
            cls="text-sm text-gray-500",
        ),
    )
    confirm_form = fh.Form(
        *_adjusted_hidden_inputs(form, adjusted[0], adjusted[1]),
        fh.Button(
            f"按本地范围回测（{adjusted[0]} ～ {adjusted[1]}）",
            type="submit",
            cls="q-btn q-btn--primary text-sm",
        ),
        hx_post=f"/strategy/{name}/backtest/run",
        hx_target="#modal-container",
        hx_swap="innerHTML",
        cls="inline-flex",
    )
    actions = fh.Div(
        confirm_form,
        fh.A(
            "前往数据同步" if minute else "去行情数据补全日线",
            href=_MINUTE_SYNC_URL if minute else market_update_href(*raw_range),
            cls="q-btn q-btn--ghost text-sm",
        ),
        close_button("取消", cls=_BACKTEST_MODAL_CLOSE_CLS),
        cls="flex flex-wrap items-center justify-end gap-2",
    )
    return dialog_modal(
        "回测日期超出本地数据范围",
        body,
        actions,
        modal_id="backtest-range-confirm-modal",
        width_cls="max-w-lg",
    )
