"""Provider private dependency directories in real isolated child processes.

A provider may declare third-party dependencies that are installed into its own
``provider-envs/<provider_id>/site-packages``.  Only a controlled child may
mount that directory; the parent process keeps an untouched ``sys.path``.
"""

from __future__ import annotations

import importlib
import sys
import textwrap
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets import discovery
from quantide.data.datasets.samples import read_sample
from quantide.data.datasets.store import read_aux
from quantide.service import ai_provider_tools, provider_runner
from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet

_PRIVATE_DEP = "provider_priv_pkg_rc03b"
_NEEDS_DEP = textwrap.dedent(
    """\
    import pathlib

    import polars as pl
    from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
    from provider_priv_pkg_rc03b import tag

    _HERE = pathlib.Path(__file__).resolve().parent


    def read(request: DatasetRequest) -> pl.DataFrame:
        frame = pl.read_parquet(_HERE / "st_status.parquet")
        assert tag == "private"
        if request.markets:
            frame = frame.filter(
                pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
            )
        return frame


    PROVIDER_PLUGIN = ProviderPlugin(
        provider_id="{provider_id}",
        display_name="私有依赖数据源",
        version="1.0.0",
        capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
        read=read,
    )
    """
)
_LEAK_PROVIDER = textwrap.dedent(
    """\
    import polars as pl
    from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
    import provider_priv_pkg_rc03b


    def read(request: DatasetRequest) -> pl.DataFrame:
        return pl.DataFrame()


    PROVIDER_PLUGIN = ProviderPlugin(
        provider_id="priv_dep_two",
        capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
        read=read,
    )
    """
)


def _seed_site(config: Path, provider_id: str) -> Path:
    site = config / "provider-envs" / provider_id / "site-packages"
    package = site / _PRIVATE_DEP
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text('tag = "private"\n', encoding="utf-8")
    return site


@pytest.fixture
def config(tmp_path):
    config_home = tmp_path / "config"
    config_home.mkdir()
    previous = set_app_config_dir_override(config_home)
    yield config_home
    set_app_config_dir_override(previous)


@pytest.fixture
def directory(config):
    root = config / "providers"
    root.mkdir(parents=True)
    write_dataset_parquet(root, "st_status", read_sample("st_status"))
    return root


def _write(path: Path, provider_id: str) -> Path:
    path.write_text(
        adapt_provider_source(_NEEDS_DEP.format(provider_id=provider_id), path.parent),
        encoding="utf-8",
    )
    return path


def _provider_site_entries(config: Path) -> list[str]:
    root = (config / "provider-envs").resolve()
    entries = []
    for entry in sys.path:
        try:
            candidate = Path(entry).resolve()
        except (OSError, ValueError):
            continue
        if candidate.is_relative_to(root):
            entries.append(str(candidate))
    return entries


def test_symlinked_private_site_is_rejected(config, directory):
    outside = config.parent / "outside-site"
    outside.mkdir()
    (outside / _PRIVATE_DEP).mkdir()
    (outside / _PRIVATE_DEP / "__init__.py").write_text('tag = "private"\n', encoding="utf-8")
    provider_root = config / "provider-envs" / "priv_dep_one"
    provider_root.mkdir(parents=True)
    (provider_root / "site-packages").symlink_to(outside)
    _write(directory / "priv_dep_one.py", "priv_dep_one")

    found = discovery.discover_providers(directory)
    assert found.providers == ()
    skipped = {Path(item.path).stem: item.reason.value for item in found.skipped}
    assert skipped["priv_dep_one"] == "ImportError"
    assert _provider_site_entries(config) == []


def test_parent_process_never_mounts_or_imports_private_dependency(config, directory):
    _seed_site(config, "priv_dep_one")
    _write(directory / "priv_dep_one.py", "priv_dep_one")
    before = list(sys.path)

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(_PRIVATE_DEP)
    assert _provider_site_entries(config) == []
    assert sys.path == before


def test_discover_providers_loads_provider_with_private_dependency(config, directory):
    _seed_site(config, "priv_dep_one")
    target = _write(directory / "priv_dep_one.py", "priv_dep_one")

    found = discovery.discover_providers(directory)
    assert [item.provider_id for item in found.providers] == ["priv_dep_one"]
    assert str(found.providers[0].path) == str(target)
    assert found.skipped == ()
    assert _provider_site_entries(config) == []


def test_run_provider_discovery_child_reads_metadata(config, directory):
    _seed_site(config, "priv_dep_one")
    _write(directory / "priv_dep_one.py", "priv_dep_one")

    outcome = provider_runner.run_provider_discovery(directory)
    assert outcome.ok, outcome.error
    assert [item["provider_id"] for item in outcome.value["providers"]] == ["priv_dep_one"]
    assert outcome.value["skipped"] == []


def test_run_provider_check_runs_provider_with_private_dependency(config, directory):
    _seed_site(config, "priv_dep_one")
    _write(directory / "priv_dep_one.py", "priv_dep_one")

    outcome = provider_runner.run_provider_check("priv_dep_one", directory=directory)
    assert outcome.ok, outcome.error
    assert outcome.value["report"]["status"] == "PASS", outcome.value["report"]
    assert _provider_site_entries(config) == []


def test_ai_provider_tools_load_provider_with_private_dependency(config, directory):
    _seed_site(config, "priv_dep_one")
    code = adapt_provider_source(_NEEDS_DEP.format(provider_id="priv_dep_one"), config / "providers")

    written = ai_provider_tools.write_provider_plugin(
        {"provider_id": "priv_dep_one", "code": code}
    )
    assert written["ok"] is True
    assert written["smoke_check"]["passed"] is True
    result = ai_provider_tools.run_provider_wind_tunnel({"provider_id": "priv_dep_one"})
    assert result["status"] == "PASS", result["diagnostics"]
    assert _provider_site_entries(config) == []


def test_sibling_provider_cannot_import_another_providers_private_dependency(config, directory):
    _seed_site(config, "priv_dep_one")
    _write(directory / "priv_dep_one.py", "priv_dep_one")
    sibling = directory / "priv_dep_two.py"
    sibling.write_text(adapt_provider_source(_LEAK_PROVIDER, directory), encoding="utf-8")

    found = discovery.discover_providers(directory)
    assert [item.provider_id for item in found.providers] == ["priv_dep_one"]
    skipped = {Path(item.path).stem: item.reason.value for item in found.skipped}
    assert skipped["priv_dep_two"] == "ImportError"
    assert _provider_site_entries(config) == []


def test_provider_needing_private_dependency_syncs_through_run_provider_sync(config, directory):
    from quantide.data.datasets.registry import enable_provider
    from quantide.service.provider_service import register_provider

    _seed_site(config, "priv_dep_one")
    _write(directory / "priv_dep_one.py", "priv_dep_one")
    registered = register_provider("priv_dep_one", directory=directory, isolated=True)
    assert registered.status.value == "PASS"
    enable_provider(
        "priv_dep_one",
        dataset="st_status",
        market="SH",
        interval=None,
        path=(config / "providers" / "registry.json"),
    )
    enable_provider(
        "priv_dep_one",
        dataset="st_status",
        market="SZ",
        interval=None,
        path=(config / "providers" / "registry.json"),
    )

    outcome = provider_runner.run_provider_sync(
        "priv_dep_one",
        directory=directory,
        data_home=config / "market",
        start="2024-01-01",
        end="2024-12-31",
    )
    assert outcome.ok, outcome.error
    assert outcome.value["status"] == "plan"
    assert outcome.value["plan"]["rows_written"] > 0
    assert not read_aux("st_status", config / "market").is_empty()
