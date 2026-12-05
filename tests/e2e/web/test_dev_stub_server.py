"""End-to-end evidence for the standalone FR-6007 development launcher.

These tests exercise ``scripts/dev_stub_server.py`` with the production
``dev_stubs`` switch *unset* and without importing ``quantide.config.dev_stubs``
at module load, so they fail if the launcher silently depends on that module or
on the CLI ``--stub`` flag.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from scripts import dev_stub_server
from scripts.dev_stub_server import build_app, running_dev_stub

REPO_ROOT = Path(__file__).resolve().parents[3]
DEV_STUBS_ENV_VAR = "QUANTIDE_ENABLE_DEV_STUBS"


def _clear_dev_stub_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the production stub switch off without importing its module."""
    monkeypatch.delenv(DEV_STUBS_ENV_VAR, raising=False)


def _tree_digest(root: Path) -> dict[str, str]:
    """Return ``relative path -> sha256`` for every file under ``root``."""
    digest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return digest


@pytest.mark.e2e
def test_old_switch_does_not_enable_production_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-6008: the retired switch no longer makes the app read stub settings.

    Exercises the cleaned ``get_settings`` boundary directly: with the switch
    set, effective settings still come only from persisted ``AppState``.
    """
    import quantide.config.settings as settings_module
    from quantide.data.models.app_state import AppState

    monkeypatch.setenv(DEV_STUBS_ENV_VAR, "1")
    monkeypatch.setattr(
        settings_module,
        "_load_app_state",
        lambda: AppState(
            app_home="/tmp/ac6008-app-home",
            gateway_enabled=False,
            gateway_server="real-gateway",
            gateway_port=9000,
            gateway_base_url="/real",
            runtime_mode="backtest",
            data_source="csv",
        ),
    )

    settings = settings_module.get_settings()

    assert not hasattr(settings_module, "_apply_dev_stub_overrides")
    assert settings.gateway_enabled is False
    assert settings.gateway_server == "real-gateway"
    assert settings.runtime_mode == "backtest"
    assert settings.data_source == "csv"


def test_launcher_imports_without_dev_stub_module() -> None:
    """Importing the launcher must not pull in the production stub switch."""
    script = (
        "import sys;"
        "import scripts.dev_stub_server;"
        "assert 'quantide.config.dev_stubs' not in sys.modules, 'launcher imported dev_stubs';"
        "assert 'quantide' not in {name.split('.')[0] for name in sys.modules}, "
        "'launcher imported quantide at module load'"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.e2e
def test_standalone_launcher_serves_fixture_market_and_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The launcher serves the real app with stub data while the switch is off."""
    _clear_dev_stub_switch(monkeypatch)

    profile_dir = tmp_path / "profile"
    market_dir = tmp_path / "market"
    with running_dev_stub(profile_dir, market_dir) as profile:
        # The persisted profile points at the live stub gateway, not a placeholder.
        from quantide.config.settings import get_settings

        effective = get_settings()
        assert effective.gateway_enabled is True
        assert effective.gateway_base_url == profile.gateway_base_url
        assert effective.gateway_api_key == dev_stub_server.DEV_GATEWAY_API_KEY

        app = build_app(profile)
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            login = client.post(
                "/auth/login",
                data={
                    "username": dev_stub_server.DEV_ADMIN_USERNAME,
                    "password": dev_stub_server.DEV_ADMIN_PASSWORD,
                    "redirect_to": "/",
                },
                follow_redirects=False,
            )
            assert login.status_code == 303
            assert client.get("/", follow_redirects=True).status_code == 200
            # CE still refuses live trading even though the stub gateway is up.
            assert client.get("/trade/live/", follow_redirects=False).status_code == 503
            assert client.get("/system/gateway/", follow_redirects=False).status_code == 503

        # The patched fetcher serves the committed fixtures with no network.
        from quantide.data.fetchers.registry import get_data_fetcher

        stock_list = get_data_fetcher("tushare").fetch_stock_list()
        assert stock_list is not None
        assert len(stock_list) > 5000

        # The gateway stub answers the same query the runtime broker uses.
        from quantide.core.runtime.gateway_broker import GatewayBrokerAdapter
        from quantide.core.runtime.gateway_client import GatewayClient

        adapter = GatewayBrokerAdapter(
            GatewayClient(
                profile.gateway_base_url,
                username=dev_stub_server.DEV_ADMIN_USERNAME,
                password=dev_stub_server.DEV_ADMIN_PASSWORD,
                timeout=2,
            )
        )
        assets = adapter.query_assets()
        assert assets is not None
        assert assets.total == pytest.approx(100000.0)


@pytest.mark.e2e
def test_default_dirs_are_fresh_temporary_and_outside_checkout() -> None:
    """With no directory arguments the launcher uses a fresh temp root."""
    profile_dir, market_dir, cleanup = dev_stub_server._resolve_dirs(
        None, None, ephemeral=False
    )
    try:
        assert not profile_dir.exists()
        assert not market_dir.exists()
        assert not profile_dir.is_relative_to(REPO_ROOT)
        assert not market_dir.is_relative_to(REPO_ROOT)
        assert not profile_dir.is_relative_to(market_dir)
        assert not market_dir.is_relative_to(profile_dir)
    finally:
        cleanup.cleanup()


def _foreign_profile(root: Path) -> Path:
    """Create an existing profile with a foreign ``quantide.db``."""
    profile = root / "already-in-use"
    profile.mkdir()
    connection = sqlite3.connect(profile / "quantide.db")
    connection.execute("CREATE TABLE app_state (id INTEGER PRIMARY KEY, marker TEXT)")
    connection.execute("INSERT INTO app_state VALUES (1, 'foreign')")
    connection.commit()
    connection.close()
    return profile


def _foreign_market(root: Path) -> Path:
    """Create an existing market dir with a sentinel and fixture-shaped files."""
    market = root / "unrelated-data"
    (market / "data" / "bars" / "daily").mkdir(parents=True)
    (market / "sentinel").write_text("keep me", encoding="utf-8")
    (market / "data" / "calendar.parquet").write_bytes(b"foreign-calendar")
    return market


@pytest.mark.parametrize("which", ["profile", "market"])
def test_existing_foreign_targets_are_rejected_with_zero_writes(
    which: str, tmp_path: Path
) -> None:
    """A pre-existing foreign profile/market is refused without changing a byte."""
    profile = _foreign_profile(tmp_path) if which == "profile" else tmp_path / "fresh-p"
    market = _foreign_market(tmp_path) if which == "market" else tmp_path / "fresh-m"
    protected = profile if which == "profile" else market
    before = _tree_digest(protected)
    entries_before = sum(1 for _ in protected.rglob("*"))

    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._resolve_dirs(str(profile), str(market), ephemeral=False)
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        with running_dev_stub(profile, market):
            pytest.fail("rejected target must not enter the launcher context")

    assert _tree_digest(protected) == before
    assert sum(1 for _ in protected.rglob("*")) == entries_before
    assert not (profile / "quantide.db-wal").exists()


def test_in_checkout_target_is_rejected_with_zero_writes(tmp_path: Path) -> None:
    """A target inside the checkout is refused by the shared boundary."""
    inside = REPO_ROOT / "data" / "dev-stub-probe"
    assert not inside.exists()
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._resolve_dirs(str(inside), str(tmp_path / "market"), ephemeral=False)
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        with running_dev_stub(inside, tmp_path / "market"):
            pytest.fail("in-checkout target must not enter the launcher context")
    assert not inside.exists()


def test_user_symlink_ancestor_is_rejected_with_zero_writes(tmp_path: Path) -> None:
    """A brand-new target under a user symlink is refused before any write."""
    empty = tmp_path / "empty-dir"
    empty.mkdir()
    link = tmp_path / "link"
    link.symlink_to(empty)
    target = link / "newchild"
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._validate_targets(target, tmp_path / "market")
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        with running_dev_stub(target, tmp_path / "market"):
            pytest.fail("symlinked target must not enter the launcher context")
    assert not target.exists()
    assert not (empty / "newchild").exists()


def test_same_or_nested_targets_are_rejected(tmp_path: Path) -> None:
    """Identical or nested profile/market roots are refused before any write."""
    same = tmp_path / "same"
    same.mkdir()
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._resolve_dirs(str(same), str(same), ephemeral=False)

    outer = tmp_path / "outer"
    outer.mkdir()
    nested = outer / "market"
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._resolve_dirs(str(outer), str(nested), ephemeral=False)


def test_symlinked_target_is_rejected(tmp_path: Path) -> None:
    """A symlinked target could redirect writes elsewhere, so it is refused."""
    real = tmp_path / "real-market"
    real.mkdir()
    link = tmp_path / "link-market"
    link.symlink_to(real)
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._resolve_dirs(None, str(link), ephemeral=False)


def test_populated_launcher_directory_is_not_reused(tmp_path: Path) -> None:
    """Non-empty reuse is intentionally unsupported, even for a launcher dir."""
    owned = tmp_path / "owned"
    owned.mkdir()
    (owned / "quantide.db").write_bytes(b"previous")
    with pytest.raises(dev_stub_server.DevStubDestinationError):
        dev_stub_server._resolve_dirs(str(owned), None, ephemeral=False)


def test_cli_rejects_foreign_target_with_zero_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI entry returns a refusal before writing or starting the gateway."""
    profile = _foreign_profile(tmp_path)
    before = _tree_digest(profile)
    code = dev_stub_server.main(
        ["--profile-dir", str(profile), "--market-dir", str(tmp_path / "fresh-m")]
    )
    assert code == 2
    assert "拒绝启动" in capsys.readouterr().err
    assert _tree_digest(profile) == before
