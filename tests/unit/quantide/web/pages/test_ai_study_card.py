"""User-visible propagation of compact PIT research diagnostics."""

from quantide.factors.universe import UniverseFilterConfig
from quantide.service.ai_cards import study_card
from quantide.service.ai_factor_tools import _study_summary
from quantide.web.pages.studio_cards import card as _card


def test_study_diagnostics_reach_visible_user_card() -> None:
    config = UniverseFilterConfig(max_universe_size=20).as_dict()
    report = {
        "factor_id": "bias_5",
        "universe_filter": config,
        "universe_diagnostics": {
            "applied": True,
            "config": config,
            "by_date": {
                "2024-01-02": {
                    "warnings": ["st_history_unavailable", "market_cap_unavailable_amount_20d_cap"],
                    "size_basis": "amount_20d",
                    "assets": ["PRIVATE_ASSET_A", "PRIVATE_ASSET_B"],
                    "exclusion_counts": {"st": 1},
                    "capped": True,
                },
                "2024-01-03": {
                    "warnings": ["st_history_unavailable"],
                    "size_basis": "none",
                    "assets": ["PRIVATE_ASSET_A"],
                    "exclusion_counts": {"st": 2},
                    "capped": False,
                },
            },
        },
    }
    summary = _study_summary(report)
    assert summary["universe"]["size_bases"] == ["amount_20d", "none"]
    assert summary["universe"]["exclusion_counts"] == {"st": 3}
    card = study_card({"ok": True, **summary}, {})
    assert card["universe_filter"] == config
    assert card["universe"] == summary["universe"]
    html = str(_card(card, "session", "bias_5"))
    for text in (
        "证券池与数据质量",
        "缺少历史 ST 状态",
        "已改按 20 日成交额",
        "生效过滤条件",
        "排除 ST：启用",
        "上市至少 60 个交易日",
        "证券池上限：20 只",
        "2 个信号日",
        "3 个合格股票日期样本",
        "20 日成交额、未截取",
    ):
        assert text in html
    assert "PRIVATE_ASSET" not in html
    assert len(str(summary)) < 3000


def test_failed_study_card_states_ic_is_missing() -> None:
    """A timeout must not leave the user with only a red badge."""
    card = study_card(
        {"ok": False, "code": "timeout", "message": "计算超时，已终止受控子进程。"},
        {},
    )
    html = str(_card(card, "session", "bias_5"))
    assert card["status"] == "failed"
    assert "未通过" in html and "failed" not in html
    assert "IC 与十分位研究尚未完成" in html
    assert "计算超时，已终止受控子进程。" in html


def test_completed_study_card_does_not_claim_ic_is_missing() -> None:
    summary = _study_summary(
        {
            "factor_id": "bias_5",
            "results": [
                {
                    "holding_days": 1,
                    "rank_ic": {"mean": 0.01, "icir": 0.2},
                    "deciles": {"d1_minus_d10": 0.02},
                    "diagnostics": {"as_of_date": "2026-11-18"},
                }
            ],
        }
    )
    html = str(_card(study_card({"ok": True, **summary}, {}), "session", "bias_5"))
    assert "IC 与十分位研究尚未完成" not in html
    assert "0.0100" in html
