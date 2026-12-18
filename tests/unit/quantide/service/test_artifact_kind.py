"""Workbench artifact_kind: three families, fixed at creation, never switched."""

from __future__ import annotations

import pytest

from quantide.service import ai_studio_store


@pytest.fixture
def studio(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.sqlite import db

    previous = set_app_config_dir_override(tmp_path)
    db._initialized = False
    db.init(tmp_path / "app.db")
    ai_studio_store.ensure_ai_studio_tables()
    yield
    set_app_config_dir_override(previous)


def test_default_kind_is_factor(studio):
    session = ai_studio_store.create_session("因子会话")
    assert session["artifact_kind"] == "factor"


@pytest.mark.parametrize("kind", ["data_provider", "strategy"])
def test_non_factor_kinds_are_recorded(studio, kind):
    session = ai_studio_store.create_session("工件会话", artifact_kind=kind)
    assert ai_studio_store.get_session(session["session_id"])["artifact_kind"] == kind


def test_unknown_kind_is_rejected(studio):
    with pytest.raises(ValueError, match="非法工作台类型"):
        ai_studio_store.create_session("x", artifact_kind="portfolio")


@pytest.mark.parametrize("kind", ["data_provider", "strategy"])
def test_kind_cannot_be_changed_after_creation(studio, kind):
    session = ai_studio_store.create_session("x", artifact_kind=kind)
    updated = ai_studio_store.update_session(session["session_id"], artifact_kind="factor")
    assert updated is not None
    assert updated["artifact_kind"] == kind


def test_three_kinds_are_supported():
    assert ai_studio_store.ARTIFACT_KINDS == {
        "factor",
        "data_provider",
        "quote_provider",
        "strategy",
    }
