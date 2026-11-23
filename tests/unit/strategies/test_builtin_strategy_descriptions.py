"""内置示例策略的「简介」文案必须为中文产品描述。

``/strategy`` 列表的「简介」列直接展示策略类的 ``__doc__``，因此文案里不能
出现英文说明或 ``FR-090`` 这类工程需求编号。
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import re

import quantide.strategies.example as example_package
from quantide.core.strategy import BaseStrategy
from quantide.strategies.example.dual_ma import DualMAStrategy
from quantide.strategies.example.ml_30m_smoke import LightGBM30mSmokeStrategy
from quantide.strategies.example.monthly_ma import MonthlyMAStrategy

_CJK = re.compile(r"[\u4e00-\u9fff]")
# 允许 ``T+1`` 这类交易规则缩写，但不允许英文单词/工程术语。
_LATIN_WORD = re.compile(r"[A-Za-z]{3,}")
_ENGINEERING_ID = re.compile(r"\bFR-\d+")


def _builtin_strategy_classes() -> list[tuple[str, type[BaseStrategy]]]:
    classes: list[tuple[str, type[BaseStrategy]]] = []
    for module_info in pkgutil.iter_modules(example_package.__path__):
        module_name = f"{example_package.__name__}.{module_info.name}"
        module = importlib.import_module(module_name)
        for name, obj in vars(module).items():
            if (
                inspect.isclass(obj)
                and issubclass(obj, BaseStrategy)
                and obj is not BaseStrategy
                and obj.__module__ == module_name
            ):
                classes.append((f"{module_name}.{name}", obj))
    return classes


def test_all_builtin_example_descriptions_are_chinese_product_copy() -> None:
    classes = _builtin_strategy_classes()

    assert len(classes) >= 4
    for qualified_name, strategy in classes:
        doc = (strategy.__doc__ or "").strip()
        assert doc, f"{qualified_name} 缺少简介"
        assert _CJK.search(doc), f"{qualified_name} 的简介不是中文"
        assert _ENGINEERING_ID.search(doc) is None, f"{qualified_name} 的简介包含需求编号"
        assert _LATIN_WORD.search(doc) is None, f"{qualified_name} 的简介包含英文术语: {doc!r}"


def test_builtin_strategy_descriptions_match_product_copy() -> None:
    assert MonthlyMAStrategy.__doc__ == (
        "按每月已收盘月线计算 3 月与 12 月均线，金叉于下月首个交易日买入、死叉卖出。"
    )
    assert DualMAStrategy.__doc__ == (
        "按日线收盘价计算快慢双均线（默认 5 日与 20 日），金叉买入、死叉卖出。"
    )
    assert LightGBM30mSmokeStrategy.__doc__ == (
        "按已收盘 30 分钟 K 线计算短期快慢均线（默认 4 根与 12 根）。\n\n"
        "金叉买入、死叉卖出，并严格遵守 A 股 T+1 规则。\n"
    )
