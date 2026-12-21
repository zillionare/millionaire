"""Prompt and Skill generalization: no vendor recipes, valid golden template, repo guidance."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from quantide.data.datasets.discovery import SkippedProviderReason, load_provider
from quantide.data.datasets.registry import source_hash_for
from quantide.data.datasets.static_scan import scan_file
from quantide.service import ai_provider_context, ai_quote_tools, ai_workbench, source_references

ROOT = Path(__file__).resolve().parents[4]
SKILL = ROOT / "skills" / "millionaire-provider-authoring" / "SKILL.md"
SKILL_MIRROR = ROOT / ".github" / "skills" / "millionaire-provider-authoring" / "SKILL.md"

BANNED_VENDORS = (
    "tushare",
    "baostock",
    "akshare",
    "axdata",
    "tencent",
    "腾讯",
    "electkismet",
)

PROMPT_TEXTS = {
    "PROVIDER_PROMPT": ai_workbench.PROVIDER_PROMPT,
    "provider_contract": ai_provider_context.provider_contract(),
    "ai_quote_tools.PROMPT": ai_quote_tools.PROMPT,
    "source_references.INSTRUCTIONS": source_references.INSTRUCTIONS,
}


@pytest.mark.parametrize(("name", "text"), sorted(PROMPT_TEXTS.items()))
def test_prompts_contain_no_vendor_hardcoding(name, text):
    lowered = text.lower()
    for vendor in BANNED_VENDORS:
        assert vendor not in lowered, f"{name} still mentions {vendor}"


def test_skill_contains_no_vendor_hardcoding_and_mirror_is_identical():
    source = SKILL.read_text(encoding="utf-8")
    lowered = source.lower()
    for vendor in BANNED_VENDORS:
        assert vendor not in lowered, f"SKILL.md still mentions {vendor}"
    assert SKILL.read_bytes() == SKILL_MIRROR.read_bytes()


@pytest.mark.parametrize(
    "name",
    [
        "PROVIDER_PROMPT",
        "provider_contract",
        "ai_quote_tools.PROMPT",
        "source_references.INSTRUCTIONS",
    ],
)
def test_prompts_include_open_source_reference_repository_guidance(name):
    text = PROMPT_TEXTS[name]
    assert "开源参考实现仓库" in text
    assert "不是在线" in text or "不是在线行情接口端点" in text or "不是在线行情接口" in text
    assert "拒绝接入" in text or "不得拒接" in text


def test_skill_includes_open_source_reference_repository_guidance():
    text = SKILL.read_text(encoding="utf-8")
    assert "开源参考实现" in text.lower() or "open-source reference implementation" in text.lower()
    assert "/system/datasource/#provider-secrets" in text
    assert "七个" in text or "7" in text and "read_calendar" in text and "read_st_status" in text


def _prompt_template() -> str:
    prompt = ai_workbench.PROVIDER_PROMPT
    blocks = re.findall(r"```python\n(.*?)```", prompt, re.S)
    assert blocks, "PROVIDER_PROMPT must include a runnable Python golden template"
    return blocks[0]


def test_prompt_golden_template_loads_with_seven_methods_and_required_datasets(tmp_path):
    code = _prompt_template()
    provider_file = tmp_path / "my_source.py"
    provider_file.write_text(code, encoding="utf-8")
    provider = load_provider(provider_file, source_hash_for(provider_file))
    assert provider.provider_id == "my_source"
    assert scan_file(provider_file).ok
    declared = {capability.dataset for capability in provider.capabilities}
    assert declared == {"calendar", "security_list", "bars:1d", "adj_factor", "limit_price"}
    assert set(provider.unavailable_reasons) == {"bars:30m", "st_status"}
    assert provider.env_requirements == ("MY_SOURCE_API_KEY",)
    for method in (
        "read_calendar",
        "read_security_list",
        "read_bars_1d",
        "read_adj_factor",
        "read_limit_price",
        "read_bars_30m",
        "read_st_status",
    ):
        assert callable(getattr(provider.provider, method))
    # The optional datasets return legal empty standard frames.
    from quantide.data.datasets.ports import DatasetRequest

    request = DatasetRequest(dataset="bars:30m", markets=("SH",))
    frame = provider.ports().read(request)
    assert frame.is_empty()
    assert list(frame.columns) == list(
        __import__("quantide.data.datasets.schema", fromlist=["empty_frame"])
        .empty_frame("bars:30m")
        .columns
    )


def test_prompt_template_is_not_a_retired_single_read_example():
    prompt = ai_workbench.PROVIDER_PROMPT
    assert "def read(request" not in prompt
    assert "CsvSource" not in prompt
    assert "price_status" not in prompt
    assert "unavailable_reasons" in prompt
    assert "env_requirements" in prompt
    assert "read_bars_1d" in prompt and "read_st_status" in prompt


def test_skill_retires_old_single_read_contract():
    text = SKILL.read_text(encoding="utf-8")
    assert "def read(request" not in text
    assert "read=read" not in text
    assert 'price_status="suspended"' not in text
    assert "单数据集 Provider 合法" not in text
    assert "unavailable_reasons" in text
    assert "read_calendar" in text and "read_adj_factor" in text
    assert "13" in text and "1e-4" in text


def test_provider_contract_names_all_seven_methods_and_secret_page():
    contract = ai_provider_context.provider_contract()
    for method in (
        "read_calendar",
        "read_security_list",
        "read_bars_1d",
        "read_adj_factor",
        "read_limit_price",
        "read_bars_30m",
        "read_st_status",
    ):
        assert method in contract
    assert "/system/datasource/#provider-secrets" in contract
    assert "env_requirements" in contract


def test_quote_prompt_keeps_vendor_neutral_builtin_channel_wording():
    prompt = ai_quote_tools.PROMPT
    assert "内置通道" in prompt
    assert "Tushare" not in prompt and "tushare" not in prompt


def test_optional_required_missing_is_invalid_provider_interface_reason():
    # A provider omitting a method is refused; the golden template check above
    # covers the valid counterpart.
    import tempfile

    from tests.unit.quantide.data.datasets.test_provider_contract_phase1 import _provider_source

    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "bad_template.py"
        path.write_text(
            _provider_source("bad_template", omit_method="read_bars_1d"), encoding="utf-8"
        )
        with pytest.raises(Exception) as exc:
            load_provider(path, source_hash_for(path))
        assert getattr(exc.value, "reason", None) is SkippedProviderReason.INVALID_PROVIDER_INTERFACE
