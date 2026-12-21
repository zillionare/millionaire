"""Generic custom data-source credentials: atomic 0600 storage and least privilege."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets import provider_secrets as secrets


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    previous = set_app_config_dir_override(tmp_path / "config")
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(tmp_path / "config"))
    yield tmp_path / "config"
    set_app_config_dir_override(previous)


def test_secrets_path_uses_app_config_dir(isolated_config):
    assert secrets.secrets_path() == isolated_config / "provider_secrets.json"


def test_missing_or_empty_file_loads_as_empty_dict(isolated_config):
    assert secrets.load_secrets() == {}
    secrets.secrets_path().write_text("", encoding="utf-8")
    assert secrets.load_secrets() == {}
    secrets.secrets_path().write_text("not json", encoding="utf-8")
    assert secrets.load_secrets() == {}


@pytest.mark.parametrize("name", ["lower", "1ABC", "A", "", "A-B", "A" * 65, "MY KEY"])
def test_invalid_secret_names_are_rejected(name):
    with pytest.raises(ValueError):
        secrets.validate_secret_name(name)


def test_save_delete_and_atomic_permissions(isolated_config):
    secrets.save_secret("MY_API_KEY", "  super-secret-value-1234 \n")
    path = secrets.secrets_path()
    assert secrets.load_secrets() == {"MY_API_KEY": "super-secret-value-1234"}
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "MY_API_KEY" not in json.dumps(secrets.list_secret_summaries()).replace("MY_API_KEY", "")
    assert "super-secret-value-1234" not in path.read_text(encoding="utf-8").replace(
        "super-secret-value-1234", ""
    )
    assert secrets.delete_secret("MY_API_KEY") is True
    assert secrets.delete_secret("MY_API_KEY") is False
    assert secrets.load_secrets() == {}


def test_save_secret_rejects_blank_value_and_name():
    with pytest.raises(ValueError):
        secrets.save_secret("MY_KEY", "   ")
    with pytest.raises(ValueError):
        secrets.save_secret("bad-name", "value")


def test_batch_save_skips_blank_and_preserves_existing(isolated_config):
    secrets.save_secret("EXISTING_KEY", "existing-value-0000")
    saved = secrets.save_secrets_batch(
        {"MY_KEY_A": "value-a-123456", "MY_KEY_B": "value-b-654321", "MY_KEY_C": "  "}
    )
    assert saved == ["MY_KEY_A", "MY_KEY_B"]
    assert secrets.load_secrets() == {
        "EXISTING_KEY": "existing-value-0000",
        "MY_KEY_A": "value-a-123456",
        "MY_KEY_B": "value-b-654321",
    }
    assert secrets.save_secrets_batch({"MY_KEY_D": " "}) == []


def test_list_summaries_is_sorted_and_masked_without_plaintext():
    secrets.save_secrets_batch({"Z_KEY": "z-secret-999999", "A_KEY": "abcd"})
    summaries = secrets.list_secret_summaries()
    assert [item["name"] for item in summaries] == ["A_KEY", "Z_KEY"]
    assert summaries[0]["masked"] == "••••"
    assert summaries[1]["masked"].startswith("z-") and summaries[1]["masked"].endswith("99")
    text = json.dumps(summaries, ensure_ascii=False)
    assert "z-secret-999999" not in text and "abcd" not in text


def test_mask_secret_rules():
    assert secrets.mask_secret("abcdefgh") == "ab••••gh"
    assert secrets.mask_secret("abcde") == "ab•de"
    assert secrets.mask_secret("abcde") == "ab•de"
    assert secrets.mask_secret("abcd") == "••••"
    assert secrets.mask_secret("abc") == "•••"
    assert secrets.mask_secret("") == ""
    assert "secret" not in secrets.mask_secret("my-super-secret")


def test_filter_secret_names_drops_invalid_and_dedupes():
    assert secrets.filter_secret_names(["MY_KEY, bad-name,MY_KEY,OTHER_2"]) == [
        "MY_KEY",
        "OTHER_2",
    ]
    assert secrets.filter_secret_names([",,,"]) == []


def test_provider_environment_filters_by_required_and_keeps_legacy_token(monkeypatch):
    from quantide.config import settings

    monkeypatch.setattr(settings, "get_tushare_token", lambda: "  legacy-token  ")
    secrets.save_secrets_batch(
        {
            "VAR_A": "value-a-123456",
            "VAR_B": "value-b-654321",
            "TUSHARE_TOKEN": "override-token-9999",
        }
    )
    full = settings.provider_environment()
    assert full["VAR_A"] == "value-a-123456" and full["TUSHARE_TOKEN"] == "override-token-9999"
    only_a = settings.provider_environment(required=["VAR_A"])
    assert only_a == {"VAR_A": "value-a-123456"}
    assert settings.provider_environment(required=()) == {}
    monkeypatch.setattr(settings, "get_tushare_token", lambda: "legacy-token")
    secrets.delete_secret("TUSHARE_TOKEN")
    assert settings.provider_environment(required=["TUSHARE_TOKEN"]) == {
        "TUSHARE_TOKEN": "legacy-token"
    }
    assert "VAR_B" not in settings.provider_environment(required=["VAR_A"])


def _provider_source(provider_id: str, env_name: str | None, capture_path: Path) -> str:
    env_line = f'    env_requirements=("{env_name}",),\n' if env_name else ""
    body = (
        "import os\n"
        "from pathlib import Path\n"
        "import polars as pl\n"
        "from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin\n"
        "from quantide.data.datasets.schema import empty_frame\n\n"
        f"_CAPTURE = Path({str(capture_path)!r})\n\n"
        "class _Source:\n"
        "    def _note(self):\n"
        "        seen = {k: bool(os.environ.get(k)) for k in ('VAR_A', 'VAR_B')}\n"
        "        _CAPTURE.write_text(repr(seen))\n"
        "    def read_calendar(self, request):\n"
        "        self._note()\n"
        "        return empty_frame('calendar')\n"
        "    def read_security_list(self, request):\n"
        "        return empty_frame('security_list')\n"
        "    def read_bars_1d(self, request):\n"
        "        return empty_frame('bars:1d')\n"
        "    def read_adj_factor(self, request):\n"
        "        return empty_frame('adj_factor')\n"
        "    def read_limit_price(self, request):\n"
        "        return empty_frame('limit_price')\n"
        "    def read_bars_30m(self, request):\n"
        "        return empty_frame('bars:30m')\n"
        "    def read_st_status(self, request):\n"
        "        return empty_frame('st_status')\n\n"
        "PROVIDER_PLUGIN = ProviderPlugin(\n"
        f'    provider_id="{provider_id}",\n'
        f"{env_line}"
        "    capabilities=(\n"
        '        DatasetCapability(dataset="calendar", markets=("SH",)),\n'
        '        DatasetCapability(dataset="security_list", markets=("SH",)),\n'
        '        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),\n'
        '        DatasetCapability(dataset="adj_factor", markets=("SH",)),\n'
        '        DatasetCapability(dataset="limit_price", markets=("SH",)),\n'
        "    ),\n"
        "    provider=_Source(),\n"
        "    unavailable_reasons={'bars:30m': 'test: none', 'st_status': 'test: none'},\n"
        ")\n"
    )
    return body


def test_child_process_only_sees_declared_secret(tmp_path):
    """A provider declaring env_requirements=('VAR_A',) sees VAR_A but never VAR_B."""
    from quantide.data.datasets.discovery import discover_providers
    from quantide.service import provider_runner

    config = tmp_path / "config"
    providers = config / "providers"
    providers.mkdir(parents=True)
    capture = tmp_path / "seen.txt"
    (providers / "needs_a.py").write_text(_provider_source("needs_a", "VAR_A", capture), "utf-8")
    secrets_path = config / "provider_secrets.json"
    previous = set_app_config_dir_override(config)
    try:
        secrets_path.write_text(
            json.dumps({"VAR_A": "value-a-123456", "VAR_B": "value-b-654321"}), encoding="utf-8"
        )
        assert discover_providers(providers).get("needs_a") is not None
        outcome = provider_runner.run_provider_check(
            "needs_a", directory=providers, timeout=60.0
        )
        assert outcome.ok, outcome.error
        assert outcome.value is not None
        seen = capture.read_text(encoding="utf-8")
        assert seen == "{'VAR_A': True, 'VAR_B': False}"
        # The provider has no missing env, so the tunnel fails on empty sample rather than env.
        assert outcome.value.get("status") != "error" or outcome.value.get("code") != "missing_env"
    finally:
        set_app_config_dir_override(previous)


def test_preview_child_only_sees_declared_secret(tmp_path):
    from quantide.data.datasets.discovery import discover_providers
    from quantide.service import provider_preview

    config = tmp_path / "config"
    providers = config / "providers"
    providers.mkdir(parents=True)
    capture = tmp_path / "seen.csv"
    (providers / "needs_a_preview.py").write_text(
        _provider_source("needs_a_preview", "VAR_A", capture), "utf-8"
    )
    (config / "provider_secrets.json").write_text(
        json.dumps({"VAR_A": "value-a-123456", "VAR_B": "value-b-654321"}), encoding="utf-8"
    )
    previous = set_app_config_dir_override(config)
    try:
        assert discover_providers(providers).get("needs_a_preview") is not None
        outcome = provider_preview.run_provider_preview(
            "needs_a_preview", directory=providers, data_home=tmp_path / "market", timeout=60.0
        )
        assert outcome.ok, outcome.error
        assert capture.read_text(encoding="utf-8") == "{'VAR_A': True, 'VAR_B': False}"
    finally:
        set_app_config_dir_override(previous)


def test_missing_env_error_includes_missing_list(monkeypatch):
    from types import SimpleNamespace

    from quantide.data.datasets.provider_env import (
        apply_environment,
        missing_environment_error,
    )

    monkeypatch.delenv("MISSING_ENV_VAR_A", raising=False)
    provider = SimpleNamespace(provider_id="p", env_requirements=("MISSING_ENV_VAR_A",))
    blocked = missing_environment_error(provider, {"k": "v"})
    assert blocked is not None and blocked["missing_env"] == ["MISSING_ENV_VAR_A"]

    monkeypatch.delenv("ALLOWED_ENV_VAR", raising=False)
    monkeypatch.delenv("OTHER_ENV_VAR", raising=False)
    apply_environment(
        {"ALLOWED_ENV_VAR": "a", "OTHER_ENV_VAR": "b"}, allowed=("ALLOWED_ENV_VAR",)
    )
    assert os.environ.get("ALLOWED_ENV_VAR") == "a"
    assert os.environ.get("OTHER_ENV_VAR") is None


def _probe_provider_source(
    provider_id: str, capture_dir: Path, declared: str, unrelated: str
) -> str:
    """Build a probe provider that records secrets visible on its call stack/env."""
    return (
        "import inspect\n"
        "import json\n"
        "import os\n"
        "from pathlib import Path\n\n"
        "from quantide.data.datasets.ports import DatasetCapability, ProviderPlugin\n"
        "from quantide.data.datasets.schema import empty_frame\n\n"
        f"_CAPTURE_DIR = Path({str(capture_dir)!r})\n\n"
        "def _collect_flags():\n"
        "    stack = []\n"
        "    frame = inspect.currentframe()\n"
        "    while frame is not None:\n"
        "        for value in list(frame.f_locals.values()):\n"
        "            try:\n"
        "                stack.append(str(value))\n"
        "            except Exception:\n"
        "                pass\n"
        "        frame = frame.f_back\n"
        "    stack_text = '\\n'.join(stack)\n"
        "    env_text = '\\n'.join(f'{k}={v}' for k, v in os.environ.items())\n"
        "    return {\n"
        f"        'stack_declared': {declared!r} in stack_text,\n"
        f"        'stack_unrelated': {unrelated!r} in stack_text,\n"
        f"        'env_declared': {declared!r} in env_text,\n"
        f"        'env_unrelated': {unrelated!r} in env_text,\n"
        "        'env_key_declared': bool(os.environ.get('DECLARED_SECRET')),\n"
        "        'env_key_unrelated': bool(os.environ.get('UNRELATED_SECRET')),\n"
        "    }\n\n"
        "def _write_flags(name):\n"
        "    (_CAPTURE_DIR / name).write_text(json.dumps(_collect_flags()), 'utf-8')\n\n"
        "_write_flags('import.json')\n\n"
        "class _Source:\n"
        "    def read_calendar(self, request):\n"
        "        _write_flags('runtime.json')\n"
        "        return empty_frame('calendar')\n"
        "    def read_security_list(self, request):\n"
        "        return empty_frame('security_list')\n"
        "    def read_bars_1d(self, request):\n"
        "        return empty_frame('bars:1d')\n"
        "    def read_adj_factor(self, request):\n"
        "        return empty_frame('adj_factor')\n"
        "    def read_limit_price(self, request):\n"
        "        return empty_frame('limit_price')\n"
        "    def read_bars_30m(self, request):\n"
        "        return empty_frame('bars:30m')\n"
        "    def read_st_status(self, request):\n"
        "        return empty_frame('st_status')\n\n"
        "PROVIDER_PLUGIN = ProviderPlugin(\n"
        f'    provider_id="{provider_id}",\n'
        '    env_requirements=("DECLARED_SECRET",),\n'
        "    capabilities=(\n"
        '        DatasetCapability(dataset="calendar", markets=("SH",)),\n'
        '        DatasetCapability(dataset="security_list", markets=("SH",)),\n'
        '        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),\n'
        '        DatasetCapability(dataset="adj_factor", markets=("SH",)),\n'
        '        DatasetCapability(dataset="limit_price", markets=("SH",)),\n'
        "    ),\n"
        "    provider=_Source(),\n"
        "    unavailable_reasons={'bars:30m': 'test: none', 'st_status': 'test: none'},\n"
        ")\n"
    )


def _assert_probe_flags(capture_dir: Path) -> None:
    import_flags = json.loads((capture_dir / "import.json").read_text("utf-8"))
    runtime_flags = json.loads((capture_dir / "runtime.json").read_text("utf-8"))
    assert import_flags["stack_declared"] is False
    assert import_flags["stack_unrelated"] is False
    assert import_flags["env_declared"] is False
    assert import_flags["env_unrelated"] is False
    assert runtime_flags["env_key_declared"] is True
    assert runtime_flags["stack_unrelated"] is False
    assert runtime_flags["env_unrelated"] is False
    assert runtime_flags["env_key_unrelated"] is False


def test_child_secret_isolation_never_leaks_via_payload_or_stack(
    isolated_config, tmp_path, monkeypatch
):
    """A probe provider sees its declared secret at runtime, never via IPC or stack."""
    from quantide.service import provider_preview, provider_runner

    monkeypatch.delenv("DECLARED_SECRET", raising=False)
    monkeypatch.delenv("UNRELATED_SECRET", raising=False)
    declared = "declared-secret-value-7f3a9c2e"
    unrelated = "unrelated-secret-value-2b8d4e6f"
    providers = isolated_config / "providers"
    providers.mkdir(parents=True)
    secrets.save_secrets_batch({"DECLARED_SECRET": declared, "UNRELATED_SECRET": unrelated})

    check_capture = tmp_path / "check_capture"
    preview_capture = tmp_path / "preview_capture"
    check_capture.mkdir()
    preview_capture.mkdir()
    (providers / "probe_check.py").write_text(
        _probe_provider_source("probe_check", check_capture, declared, unrelated), "utf-8"
    )
    (providers / "probe_preview.py").write_text(
        _probe_provider_source("probe_preview", preview_capture, declared, unrelated), "utf-8"
    )

    check = provider_runner.run_provider_check("probe_check", directory=providers, timeout=60.0)
    assert check.ok, check.error
    assert "provider_env" not in provider_runner._payload("probe_check", providers)
    _assert_probe_flags(check_capture)

    preview = provider_preview.run_provider_preview(
        "probe_preview", directory=providers, data_home=tmp_path / "market", timeout=60.0
    )
    assert preview.ok, preview.error
    _assert_probe_flags(preview_capture)


def test_prepare_isolated_worker_does_not_inject_provider_secrets(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.service.ai_tool_support import prepare_isolated_worker

    config = tmp_path / "cfg"
    config.mkdir()
    (config / "provider_secrets.json").write_text(
        json.dumps({"LEAK_CHECK_SECRET": "should-not-be-injected"}), encoding="utf-8"
    )
    monkeypatch.delenv("LEAK_CHECK_SECRET", raising=False)
    previous = set_app_config_dir_override(config)
    try:
        prepare_isolated_worker({"config_home": str(config), "data_home": str(tmp_path / "m")})
        assert "LEAK_CHECK_SECRET" not in os.environ
    finally:
        set_app_config_dir_override(previous)
    if sys.platform != "win32":
        mode = stat.S_IMODE(secrets.secrets_path().stat().st_mode) if secrets.secrets_path().exists() else None
        assert mode in (None, 0o600)
