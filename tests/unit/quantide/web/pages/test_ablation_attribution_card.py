"""FR-6003 #3: the existing ablation card must consume the verified attribution.

The strict CLI envelope already carries a validated ``attribution`` block
(baseline/variant features, slots, coverage).  These tests drive the *existing*
renderer (``studio_cards.ablation_result``) with that real contract shape and
require it to show the verified numbers, distinguish baseline from variant, and
never turn ``partial``/``unavailable`` into a success-looking report.
"""

from __future__ import annotations

import lxml.html

from quantide.service.ablation_contract import attribution_payload
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
from quantide.web.pages.studio_cards import ablation_result
from tests.unit.quantide.service.test_ac6004_decision_attribution import (
    KEPT,
    REMOVED,
    _payload,
    _record,
)

KEPT_INTERVALS = {name: "30m" for name in KEPT}
REMOVED_INTERVALS = {name: "1d" for name in REMOVED}


def _attribution(baseline: list[dict], variant: list[dict], *, limit: int = 100) -> dict:
    return attribution_payload(
        LightGBM30mStrategy,
        baseline_ref="",
        variant_ref="",
        baseline_slots=_payload(baseline, record_limit=limit),
        variant_slots=_payload(variant, record_limit=limit),
        kept_features=KEPT,
        removed_features=REMOVED,
        kept_intervals=KEPT_INTERVALS,
        removed_intervals=REMOVED_INTERVALS,
    )


def _ablation(attribution: dict | None = None, *, legacy: bool = False) -> dict:
    ablation: dict = {
        "baseline": {"metrics": {"annual_return": 0.1}},
        "variants": [
            {
                "annual_return": 0.12,
                "annual_excess": 0.02,
                "max_drawdown": -0.05,
                "turnover": 2.0,
                "total_fees": 100.0,
                "equity_curve": [{"total": 1_000_000.0}],
                "shap_top_features": [{"feature": "legacy_only"}] if legacy else [],
            }
        ],
    }
    if attribution is not None:
        ablation["attribution"] = attribution
    return {"ablation": ablation}


def _variant_block(html: str) -> str:
    tree = lxml.html.fromstring(html)
    block = tree.get_element_by_id("attribution-variant")
    return " ".join(block.text_content().split())


def _baseline_block(html: str) -> str:
    tree = lxml.html.fromstring(html)
    block = tree.get_element_by_id("attribution-baseline")
    return " ".join(block.text_content().split())


def test_available_attribution_renders_verified_baseline_and_variant() -> None:
    attribution = _attribution(
        [_record(slot="2024-05-06T10:00:00", asset="000000.SZ", prediction=0.2)],
        [_record(slot="2024-05-06T10:00:00", asset="000000.SZ", factors=KEPT, prediction=0.1)],
    )
    assert attribution["status"] == "available"
    html = str(ablation_result(_ablation(attribution)))

    assert "槽位归因" in html
    assert "可用" in html
    assert "PASS" not in html
    # The old misleading "无可用归因" must not appear when numbers are present.
    assert "无可用归因" not in html
    # Baseline keeps kept+removed factors; the variant only the kept ones.
    baseline = _baseline_block(html)
    variant = _variant_block(html)
    assert KEPT[0] in baseline and REMOVED[0] in baseline
    assert KEPT[0] in variant
    assert REMOVED[0] not in variant
    # Slots and coverage come from the same contract, not a guess.
    assert "2024-05-06T10:00:00" in baseline
    assert "1 槽" in baseline or "槽" in baseline


def test_partial_attribution_is_labelled_partial_not_success() -> None:
    records = [
        _record(slot="2024-05-06T10:00:00"),
        _record(slot="2024-05-06T10:30:00"),
    ]
    attribution = _attribution(records, [_record(factors=KEPT)], limit=1)
    assert attribution["status"] == "partial"
    html = str(ablation_result(_ablation(attribution)))
    assert "部分覆盖" in html
    assert "PASS" not in html
    assert "可用" not in html.replace("部分覆盖", "")


def test_unavailable_attribution_shows_reason_not_a_pass() -> None:
    attribution = _attribution([_record()], [_record(factors=(*KEPT, "bias_5"))])
    assert attribution["status"] == "unavailable"
    html = str(ablation_result(_ablation(attribution)))
    assert "不可用" in html
    assert "已删除因子" in html
    assert "PASS" not in html


def test_legacy_report_without_attribution_is_unchanged() -> None:
    html = str(ablation_result(_ablation(None, legacy=True)))
    assert "槽位归因" not in html
    assert "SHAP：legacy_only" in html


def test_legacy_date_based_attribution_block_keeps_the_old_line() -> None:
    legacy_block = {
        "status": "decision_slot_only",
        "reason": "legacy",
        "kind": "shap",
        "features": {"baseline": [], "variant": []},
    }
    html = str(ablation_result(_ablation(legacy_block, legacy=True)))
    assert "槽位归因" not in html
    assert "SHAP：legacy_only" in html
    assert "decision_slot_only" not in html
