"""The realtime step must never fail silently when its saved choice is unusable.

Clicking "下一步" on the realtime step used to return HTTP 500 whenever the
stored ``realtime-source.json`` could not be read or held an unsupported value.
htmx does not swap non-2xx responses, so the user saw a click that did nothing
at all — and re-rendering the step hit the same exception, so the wizard could
not be repaired from the UI.
"""

from __future__ import annotations

import json

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.config.realtime_source import (
    DAMAGED_CHOICE_MESSAGE,
    configure_realtime_source,
    realtime_source,
)
from quantide.web.pages import init_wizard as init_wizard_page
from quantide.web.pages import wizard_data_views, wizard_realtime

CORRUPT_PAYLOADS = {
    "truncated": "{oops",
    "empty": "",
    "json list": "[]",
    "missing key": json.dumps({"other": 1}),
    "unsupported value": json.dumps({"source": "bogus"}),
    "non-string value": json.dumps({"source": 42}),
}


@pytest.fixture
def profile(tmp_path):
    """Point the wizard at a throwaway config directory."""
    previous = set_app_config_dir_override(tmp_path / "config")
    try:
        yield tmp_path / "config"
    finally:
        set_app_config_dir_override(previous)


def _write_choice(profile, content: str) -> None:
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "realtime-source.json").write_text(content, encoding="utf-8")


def test_an_unreadable_file_reads_as_no_choice(profile):
    for payload in ("{oops", "", "[]"):
        _write_choice(profile, payload)
        assert realtime_source() == ""


def test_a_readable_but_unsupported_value_is_still_rejected(profile):
    for payload in (json.dumps({"source": "bogus"}), json.dumps({"other": 1})):
        _write_choice(profile, payload)
        with pytest.raises(ValueError, match="未知实时行情配置"):
            realtime_source()


@pytest.mark.parametrize("payload", ["{oops", "", "[]", json.dumps({"source": "bogus"})])
def test_an_explicit_selection_repairs_a_damaged_file(profile, payload):
    _write_choice(profile, payload)
    configure_realtime_source("tencent")
    assert realtime_source() == "tencent"
    assert json.loads((profile / "realtime-source.json").read_text(encoding="utf-8")) == {
        "source": "tencent"
    }


def test_the_realtime_step_renders_and_explains_a_discarded_choice(profile, monkeypatch):
    _write_choice(profile, json.dumps({"source": "bogus"}))
    monkeypatch.setattr(
        wizard_data_views, "load_access_report", lambda state: {"realtime_ready": False}
    )
    html = str(wizard_data_views.RealtimeSetup())
    assert "启用内置演示行情" in html
    assert "覆盖全部 A 股和主要指数" in html
    assert wizard_data_views.DAMAGED_CHOICE_MESSAGE in html


class _FakeState:
    def __init__(self) -> None:
        self.init_step = 6

    def to_dict(self) -> dict[str, object]:
        return {"init_step": self.init_step, "init_completed": False}


class _FakeWizard:
    def __init__(self) -> None:
        self.state = _FakeState()
        self.steps: list[int] = []

    def get_state(self, force_refresh: bool = False):
        return self.state

    def update_step(self, step: int) -> None:
        self.steps.append(step)
        self.state.init_step = step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, expected_message",
    [
        # Unreadable files read as "no choice", so the ordinary prompt applies.
        ("{oops", "请先选择实时行情方案"),
        # A readable but unsupported value is a configuration error worth naming.
        (json.dumps({"source": "bogus"}), DAMAGED_CHOICE_MESSAGE),
    ],
)
async def test_a_damaged_choice_routes_the_download_back_to_the_realtime_step(
    profile, monkeypatch, payload, expected_message
):
    _write_choice(profile, payload)
    fake = _FakeWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake)
    monkeypatch.setattr(wizard_realtime, "init_wizard", fake)
    monkeypatch.setattr(
        init_wizard_page,
        "load_access_report",
        lambda state: {"history_ready": True, "realtime_ready": True},
    )

    async def fake_check(*, force: bool = False):
        return None

    monkeypatch.setattr(init_wizard_page, "_check_configured_data_source", fake_check)
    render_calls: list[dict[str, object]] = []

    def fake_render(step, state_dict, **kwargs):
        render_calls.append({"step": step, **kwargs})
        return "rerendered"

    monkeypatch.setattr(wizard_realtime, "_render_wizard_main_content", fake_render)
    result = await init_wizard_page._validate_download_source(fake.state)

    assert result == "rerendered"
    assert fake.steps == [6]
    assert render_calls and render_calls[0]["step"] == 6
    assert expected_message in str(render_calls[0]["error_message"])
