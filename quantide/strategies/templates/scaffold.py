"""Render a self-contained strategy file for ``millionaire strategy init``.

The generated file only imports the framework, declares the contract attributes
and delegates to a template class, so it passes the S1 static check unchanged.
"""

from __future__ import annotations

import textwrap

_HEADER = '''"""Millionaire strategy: {strategy_id} (generated from the {template} template).

Read bars with include_forming_bar=False, trade only through the broker, and do
not read the clock, the network or the data stores directly.
"""

from __future__ import annotations

from quantide.strategies.templates import {module} as _template


class {class_name}(_template.{base_class}):
    """{display_name}（由 {template} 模板生成，请按需修改）。"""

    STRATEGY_ID = "{class_name}"
    DISPLAY_NAME = "{display_name}"
'''

_ML_HEADER = '''"""Millionaire strategy: {strategy_id} (generated from the {template} template).

This template wraps a built-in strategy so you can change its preset (factors,
label, top-k) without touching the strategy code.
"""

from __future__ import annotations

from quantide.strategies.example.{module} import {base_class} as _builtin


class {class_name}(_builtin):
    """{display_name}（基于内置 {base_class} 的变体）。"""

    STRATEGY_ID = "{class_name}"
    DISPLAY_NAME = "{display_name}"
'''

#: template name -> (module, base class, display name)
_TEMPLATE_CLASSES: dict[str, tuple[str, str, str]] = {
    "rule_30m": ("rule_30m", "Rule30mStrategy", "30 分钟均线择时"),
    "rule_rotation": ("rule_rotation", "RuleRotationStrategy", "多标的动量轮动"),
}

_ML_CLASSES: dict[str, tuple[str, str, str]] = {
    "lightgbm_1d": ("lightgbm_1d", "LightGBM1DStrategy", "日线机器学习选股"),
    "lightgbm_30m": ("lightgbm_30m", "LightGBM30mStrategy", "30 分钟机器学习选股"),
    "lightgbm_1m": ("lightgbm_1m", "LightGBM1MStrategy", "月线机器学习选股"),
    "monthly_ma": ("monthly_ma", "MonthlyMAStrategy", "月线均线择时"),
}


def class_name_for(strategy_id: str) -> str:
    """Turn a snake_case strategy id into a valid PascalCase class name."""
    parts = [part for part in str(strategy_id).replace("-", "_").split("_") if part]
    return "".join(part[:1].upper() + part[1:] for part in parts) or "GeneratedStrategy"


def render_template(template: str, *, class_name: str | None = None) -> str:
    """Return the source of a new strategy file built from ``template``."""
    class_name = class_name or None
    if template in _TEMPLATE_CLASSES:
        module, base_class, display_name = _TEMPLATE_CLASSES[template]
        resolved = class_name or base_class
        return textwrap.dedent(
            _HEADER.format(
                strategy_id=resolved,
                template=template,
                module=module,
                class_name=resolved,
                base_class=base_class,
                display_name=display_name,
            )
        )
    if template in _ML_CLASSES:
        module, base_class, display_name = _ML_CLASSES[template]
        resolved = class_name or base_class
        return textwrap.dedent(
            _ML_HEADER.format(
                strategy_id=resolved,
                template=template,
                module=module,
                class_name=resolved,
                base_class=base_class,
                display_name=display_name,
            )
        )
    raise ValueError(f"未知策略模板：{template}")


def template_class(template: str) -> type:
    """Return the live template class (used by tests and the wizard)."""
    from quantide.strategies.templates import TEMPLATES

    if template not in TEMPLATES:
        raise ValueError(f"未知策略模板：{template}")
    return TEMPLATES[template][0]
