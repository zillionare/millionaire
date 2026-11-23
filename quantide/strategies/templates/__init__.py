"""Strategy templates served by ``millionaire strategy init``.

Each template is a complete, contract-clean ``BaseStrategy`` subclass: it reads
only closed bars, trades only through the broker and carries no network, clock
or direct storage access, so it passes the S1 static check as generated.
"""

from __future__ import annotations

from quantide.strategies.templates.rule_30m import Rule30mStrategy
from quantide.strategies.templates.rule_rotation import RuleRotationStrategy

#: Template name -> (class, description) for ``strategy init --template``.
TEMPLATES: dict[str, tuple[type, str]] = {
    "rule_30m": (Rule30mStrategy, "30 分钟均线择时（放量/均线交叉）"),
    "rule_rotation": (RuleRotationStrategy, "日线多标的动量轮动"),
}

#: Templates that wrap a built-in ML strategy rather than a rule.
ML_TEMPLATES: dict[str, str] = {
    "lightgbm_1d": "LightGBM1DStrategy",
    "lightgbm_30m": "LightGBM30mStrategy",
    "lightgbm_1m": "LightGBM1MStrategy",
    "monthly_ma": "MonthlyMAStrategy",
}

TEMPLATE_NAMES: tuple[str, ...] = tuple(sorted({*TEMPLATES, *ML_TEMPLATES}))


def template_source(name: str, strategy_id: str) -> str:
    """Return a self-contained strategy file whose class is derived from the id."""
    from quantide.strategies.templates.scaffold import class_name_for, render_template

    return render_template(name, class_name=class_name_for(strategy_id))
