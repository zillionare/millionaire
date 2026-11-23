"""Chinese labels, help text and widgets for backtest parameters.

The backtest wizard renders strategy parameters from ``default_config()``.
Raw Python keys are not user-facing, so this module owns the mapping from a
parameter key to its Chinese label, help text and control type.  Unknown keys
fall back to a plain text input labelled with the key itself.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import Div, Input, Label, Option, P, Select, Span

from quantide.data.stores.index_weight import DEFAULT_INDEX_CODES

PARAM_LABELS: dict[str, str] = {
    "symbol": "标的",
    "symbols": "标的列表",
    "fast": "快线周期",
    "slow": "慢线周期",
    "invest": "单次投入金额",
    "top_k": "持仓数量",
    "universe_size": "股票池大小",
    "universe_mode": "股票池模式",
    "universe_seed": "随机抽样种子",
    "market_cap_trim_pct": "市值去极值比例",
    "universe_rebalance_days": "股票池调仓间隔",
    "train_window": "训练窗口（交易日）",
    "future_return_horizon": "预测未来收益天数",
    "retrain_days": "重训间隔（交易日）",
    "label_kind": "训练标签",
    "features": "因子",
    "bar_interval": "K 线周期",
    "fill_mode": "成交模式",
    "slippage": "滑点",
    "horizon": "持有交易日",
    "use_alpha_exit": "启用 alpha 排名卖出",
    "commission": "佣金率（单边）",
    "stamp_duty": "印花税率（卖出）",
    "transfer_fee": "过户费率（双边）",
    "min_commission": "单笔最低佣金",
    "index_pool_codes": "指数成分池",
    "exclude_st": "剔除 ST",
    "min_listing_days": "最短上市天数",
    "exclude_suspended": "剔除停牌",
    "exclude_limit_locked_on_close": "剔除收盘涨停锁死",
    "max_universe_size": "股票池硬上限",
    "max_positions": "最大持仓数",
    "lookback": "回看窗口",
    "cash_buffer": "现金保留比例",
    "seed": "随机种子",
}

PARAM_HELP: dict[str, str] = {
    "symbol": "该策略只交易这一个证券代码，例如 000001.SZ。",
    "symbols": "多个代码用英文逗号或分号分隔，例如 000001.SZ,600519.SH。",
    "fast": "快线计算所用的交易日数量。",
    "slow": "慢线计算所用的交易日数量，必须大于快线。",
    "top_k": "每个交易日按预测分数持有的股票数量。",
    "universe_size": (
        "随机抽样与市值去极值模式下的股票池上限；按指数成分构建时使用所选指数的全部成分。"
        "持仓股票优先保留。"
    ),
    "universe_mode": (
        "按指数成分构建、随机抽样或全市场按市值去极值选择股票池；"
        "所有模式都自动使用各交易日当时可见的历史数据，不会引入未来信息。"
    ),
    "universe_seed": (
        "随机抽样使用的固定种子；相同种子在回测、仿真和实盘得到同一股票池。"
    ),
    "market_cap_trim_pct": "从当日总市值两端各剔除的比例，再进入后续筛选。",
    "universe_rebalance_days": "股票池重新计算的间隔交易日数。",
    "train_window": "每次训练使用的历史交易日数量。",
    "future_return_horizon": "训练标签使用的未来收益天数。",
    "retrain_days": "每隔多少个交易日重新训练一次模型。",
    "index_pool_codes": (
        "勾选一个或多个指数，按各交易日当时的历史成分股合并去重，"
        "自动剔除未来上市或已退市股票。"
    ),
    "exclude_st": "按历史 ST 状态快照剔除 ST 与退市整理股票。",
    "min_listing_days": "上市不足该交易日数的证券不参与选股。",
    "exclude_suspended": "剔除当日停牌（成交量为 0）的证券。",
    "exclude_limit_locked_on_close": "剔除收盘一字涨停、无法买入的证券。",
    "max_universe_size": "所有模式共用的股票池硬上限。",
    "fill_mode": "选择次日开盘成交，或当日收盘成交。",
    "slippage": (
        "按成交价比例模拟滑点成本，买入上浮、卖出下浮，"
        "同时适用于次日开盘与当日收盘两种成交模式。"
    ),
    "use_alpha_exit": "开启后按最新 alpha 排名卖出已跌出持仓范围的股票。",
    "commission": "券商佣金比例，按成交金额单边收取。",
    "stamp_duty": "卖出时收取的印花税比例。",
    "transfer_fee": "过户费比例，买卖双边收取。",
    "min_commission": "单笔委托的最低佣金金额。",
    "label_kind": "训练标签口径：原始未来收益、截面超额收益或截面秩。",
    "bar_interval": "由策略声明并固定，回测向导中不可修改。",
}

PARAM_CHOICES: dict[str, tuple[tuple[str, str], ...]] = {
    "universe_mode": (
        ("index_pit", "按指数成分构建"),
        ("random_sample", "随机抽样"),
        ("market_cap_trim", "全市场按市值去极值"),
    ),
    "fill_mode": (
        ("next_open", "次日开盘成交（next_open）"),
        ("cheat_on_close", "当日收盘成交（cheat_on_close）"),
    ),
}

MULTI_VALUE_PARAMS = {"index_pool_codes", "features"}

#: 各股票池模式专属参数；未选中的模式参数在界面上隐藏并禁用。
UNIVERSE_MODE_PARAMS: dict[str, tuple[str, ...]] = {
    "index_pit": ("index_pool_codes",),
    "random_sample": ("universe_seed", "universe_size"),
    "market_cap_trim": ("market_cap_trim_pct", "universe_size"),
}


def _label_text(key: str) -> str:
    label = PARAM_LABELS.get(key)
    return f"{label} {key}" if label else key


def _number_input(key: str, value: Any, name: str) -> Any:
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    return Input(
        name=name,
        value=str(value),
        type="number" if numeric else "text",
        step="any" if isinstance(value, float) else None,
        cls="q-input w-full",
    )


def _boolean_select(key: str, value: Any, name: str) -> Any:
    return Select(
        Option("是", value="true", selected=bool(value)),
        Option("否", value="false", selected=not bool(value)),
        name=name,
        cls="q-input w-full",
    )


#: Legacy spellings accepted by the runtime resolvers, mapped to the wizard's
#: canonical choice.  ``auction_close`` and ``close`` both mean "fill at the
#: close", which the wizard exposes as ``cheat_on_close``.
CHOICE_ALIASES: dict[str, dict[str, str]] = {
    "fill_mode": {
        "auction_close": "cheat_on_close",
        "auction": "cheat_on_close",
        "close": "cheat_on_close",
        "open": "next_open",
        "next": "next_open",
    },
    "universe_mode": {
        "index": "index_pit",
        "random": "random_sample",
        "market_cap": "market_cap_trim",
    },
}


def _canonical_choice(key: str, value: Any) -> str | None:
    """Return the canonical choice for ``value``, or ``None`` if unknown."""
    raw = str(value).strip()
    choices = {choice for choice, _label in PARAM_CHOICES[key]}
    if raw in choices:
        return raw
    lowered = raw.lower()
    if lowered in choices:
        return lowered
    alias = CHOICE_ALIASES.get(key, {}).get(lowered)
    if alias in choices:
        return alias
    return None


def _choice_select(key: str, value: Any, name: str) -> Any:
    current = _canonical_choice(key, value)
    options = [
        Option(label, value=choice, selected=choice == current)
        for choice, label in PARAM_CHOICES[key]
    ]
    if current is None:
        # Never silently render the first option as if it were the real value.
        # Keep the unknown value selected so the user can see and correct it.
        options.insert(
            0,
            Option(f"{value}（未识别，请重新选择）", value=str(value), selected=True),
        )
    return Select(
        *options,
        name=name,
        # Changing the universe mode must immediately reveal only the
        # parameters that mode actually uses.
        onchange="syncUniverseParams()" if key == "universe_mode" else None,
        cls="q-input w-full",
    )


def _index_pool_input(value: Any, name: str) -> Any:
    selected = {str(item) for item in value or []}
    return Div(
        # Marker so an explicit "uncheck everything" is distinguishable from
        # "this strategy does not submit the field at all".
        Input(type="hidden", name=name, value=""),
        *[
            Label(
                Input(
                    type="checkbox",
                    name=name,
                    value=code,
                    checked=code in selected,
                    cls="checkbox checkbox-sm",
                ),
                Span(f"{label} {code}", cls="text-xs text-gray-700"),
                cls="flex items-center gap-2 py-0.5 cursor-pointer",
            )
            for code, label in DEFAULT_INDEX_CODES.items()
        ],
        cls="grid grid-cols-1 sm:grid-cols-2 gap-x-3",
    )


def _text_input(key: str, value: Any, name: str) -> Any:
    if isinstance(value, (list, tuple)):
        text = ", ".join(str(item) for item in value)
    else:
        text = str(value)
    return Input(name=name, value=text, cls="q-input w-full font-mono")


def param_control(key: str, value: Any, *, field: str) -> Any:
    """Render the best control for one parameter value."""
    name = f"{field}_{key}"
    if key in PARAM_CHOICES:
        return _choice_select(key, value, name)
    if key == "index_pool_codes":
        return _index_pool_input(value, name)
    if isinstance(value, bool):
        return _boolean_select(key, value, name)
    if key in {"symbol", "symbols"}:
        return _text_input(key, value, name)
    return _number_input(key, value, name)


def param_field(
    key: str,
    value: Any,
    *,
    field: str = "param",
    overrides: dict[str, Any] | None = None,
) -> Any:
    """Render one labelled parameter row, including its help text."""
    current = (overrides or {}).get(key, value)
    control = param_control(key, current, field=field)
    help_text = PARAM_HELP.get(key)
    layout_cls = (
        "items-start" if key == "index_pool_codes" else "items-center"
    )
    return Div(
        Div(
            Span(_label_text(key), cls="text-sm font-medium text-gray-500 w-48 shrink-0"),
            control,
            cls=f"flex gap-2 {layout_cls}",
        ),
        P(help_text, cls="ml-[12rem] mt-1 text-xs text-gray-500") if help_text else None,
        cls="mb-2",
    )


def universe_param_field(
    key: str,
    value: Any,
    *,
    field: str = "param",
    overrides: dict[str, Any] | None = None,
) -> Any:
    """Render one mode-specific universe row with a linkage marker."""
    modes = " ".join(
        name
        for name, keys in UNIVERSE_MODE_PARAMS.items()
        if key in keys
    )
    return Div(
        param_field(key, value, field=field, overrides=overrides),
        data_universe_only=modes,
        cls="universe-param",
    )


__all__ = [
    "MULTI_VALUE_PARAMS",
    "PARAM_CHOICES",
    "PARAM_HELP",
    "PARAM_LABELS",
    "UNIVERSE_MODE_PARAMS",
    "param_control",
    "param_field",
    "universe_param_field",
]
