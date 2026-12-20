"""Provider child credential plumbing: names only, values from settings."""

from __future__ import annotations

import os
from types import SimpleNamespace

from quantide.data.datasets.provider_env import (
    apply_environment,
    missing_environment,
    missing_environment_error,
)


def test_missing_environment_reports_unset_and_blank_values(monkeypatch):
    monkeypatch.delenv("PROVIDER_TEST_TOKEN", raising=False)
    monkeypatch.setenv("PROVIDER_TEST_EMPTY", "   ")
    monkeypatch.setenv("PROVIDER_TEST_SET", "value")

    missing = missing_environment(
        ("PROVIDER_TEST_TOKEN", "PROVIDER_TEST_EMPTY", "PROVIDER_TEST_SET")
    )

    assert missing == ("PROVIDER_TEST_TOKEN", "PROVIDER_TEST_EMPTY")


def test_apply_environment_sets_only_absent_values(monkeypatch):
    monkeypatch.setenv("PROVIDER_TEST_SET", "explicit")
    monkeypatch.delenv("PROVIDER_TEST_TOKEN", raising=False)
    monkeypatch.delenv("PROVIDER_TEST_BLANK", raising=False)

    apply_environment(
        {
            "PROVIDER_TEST_SET": "from-settings",
            "PROVIDER_TEST_TOKEN": "secret",
            "PROVIDER_TEST_BLANK": "",
            "PROVIDER_TEST_NUMBER": 1,
        }
    )

    assert os.environ["PROVIDER_TEST_SET"] == "explicit"
    assert os.environ["PROVIDER_TEST_TOKEN"] == "secret"
    assert "PROVIDER_TEST_BLANK" not in os.environ
    assert "PROVIDER_TEST_NUMBER" not in os.environ


def test_missing_environment_error_names_the_variable(monkeypatch):
    monkeypatch.delenv("PROVIDER_TEST_TOKEN", raising=False)
    provider = SimpleNamespace(
        provider_id="needs_token", env_requirements=("PROVIDER_TEST_TOKEN",)
    )

    blocked = missing_environment_error(provider, {"source_hash": "hash"})

    assert blocked is not None
    assert blocked["code"] == "missing_env"
    assert blocked["message"] == "缺少环境变量 PROVIDER_TEST_TOKEN"
    assert blocked["metadata"] == {"source_hash": "hash"}
    assert blocked["provider_id"] == "needs_token"
    assert missing_environment_error(SimpleNamespace(env_requirements=()), {}) is None
