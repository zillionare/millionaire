"""The data-provider workbench tool set: four tools, one sandbox, real gates."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.service import ai_provider_tools
from tests.support.provider_fixture import adapt_provider_source, all_caps


def _code(source: str, directory: Path) -> str:
    return adapt_provider_source(textwrap.dedent(source), directory)
from quantide.service.ai_provider_tools import (
    TOOL_HANDLERS,
    TOOL_SCHEMAS,
    execute_tool,
    write_provider_plugin,
)
from quantide.service.ai_tool_support import AIToolError

_GOOD = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="ai_st",
    display_name="AI st_status",
    version="1.0.0",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

_BAD_UNITS = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "bars_1d.parquet")
    return frame.with_columns((pl.col("volume") * 100).alias("volume"))


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="ai_units",
    capabilities=(
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
    ),
    read=read,
)
"""

_WRONG_ID = """
from quantide.data.datasets.ports import DatasetCapability, ProviderPlugin
from quantide.data.datasets.schema import empty_frame


def read(request):
    return empty_frame(request.dataset)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="someone_else",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
    read=read,
)
"""


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    from quantide.data.datasets.samples import read_sample
    from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet

    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    directory = config / "providers"
    directory.mkdir(parents=True)
    write_dataset_parquet(directory, "st_status", read_sample("st_status"))
    write_dataset_parquet(directory, "bars:1d", read_sample("bars:1d"))
    yield directory, market
    set_app_config_dir_override(previous)


def test_tool_set_is_exactly_the_four_provider_tools():
    names = {item["function"]["name"] for item in TOOL_SCHEMAS}
    assert names == {
        "install_provider_dependencies",
        "write_provider_plugin",
        "run_provider_wind_tunnel",
        "register_provider",
    }
    assert set(TOOL_HANDLERS) == names
    assert "enable_provider" not in names and "sync_provider_sample" not in names


def test_no_shell_path_or_url_tool_is_exposed():
    """The tool set must not contain a general-purpose escape hatch."""
    names = {item["function"]["name"] for item in TOOL_SCHEMAS}
    for forbidden in ("shell", "run_command", "read_file", "write_file", "fetch_url", "http_get"):
        assert forbidden not in names
    for item in TOOL_SCHEMAS:
        parameters = item["function"]["parameters"]["properties"]
        assert "url" not in parameters
        assert "path" not in parameters


def test_write_provider_plugin_writes_one_direct_child(workbench):
    directory, _ = workbench
    result = write_provider_plugin({"provider_id": "ai_st", "code": _code(_GOOD, directory)})

    assert result["ok"] is True
    assert (directory / "ai_st.py").read_text(encoding="utf-8") == _code(_GOOD, directory)
    assert result["smoke_check"]["passed"] is True
    assert result["smoke_check"]["provider_id"] == "ai_st"
    assert len(result["source_hash"]) == 16


@pytest.mark.parametrize("provider_id", ["../escape", "/absolute/path", "tushare", "A_Bad"])
def test_write_provider_plugin_rejects_traversal_absolute_and_builtin(workbench, provider_id):
    directory, _ = workbench
    with pytest.raises(AIToolError) as exc:
        write_provider_plugin({"provider_id": provider_id, "code": _code(_GOOD, directory)})
    assert exc.value.code in {"invalid_provider_id", "builtin_conflict", "path_escape"}


def test_write_provider_plugin_rejects_symlink_escape(workbench, tmp_path):
    directory, _ = workbench
    outside = tmp_path / "outside.py"
    outside.write_text(_GOOD, encoding="utf-8")
    (directory / "ai_st.py").symlink_to(outside)

    with pytest.raises(AIToolError) as exc:
        write_provider_plugin({"provider_id": "ai_st", "code": _code(_GOOD, directory)})
    assert exc.value.code == "path_escape"
    assert outside.read_text(encoding="utf-8") == _GOOD


def test_write_provider_plugin_rejects_empty_code(workbench):
    with pytest.raises(AIToolError, match="不能为空"):
        write_provider_plugin({"provider_id": "ai_st", "code": " "})


def test_write_provider_plugin_reports_a_mismatched_provider_id(workbench):
    directory, _ = workbench
    result = write_provider_plugin(
        {"provider_id": "ai_st", "code": adapt_provider_source(textwrap.dedent(_WRONG_ID), directory)}
    )
    assert result["smoke_check"]["passed"] is False
    assert "provider_id" in result["smoke_check"]["message"]


def test_execute_tool_returns_a_structured_refusal_for_an_unknown_tool(workbench):
    result = execute_tool("run_shell", {})
    assert result["ok"] is False
    assert result["code"] == "unknown_tool"


def test_execute_tool_surfaces_a_typed_path_refusal(workbench):
    result = execute_tool("write_provider_plugin", {"provider_id": "../x", "code": _GOOD})
    assert result["ok"] is False
    assert result["code"] == "invalid_provider_id"


def test_wind_tunnel_passes_a_correct_provider(workbench, monkeypatch):
    """The wind tunnel runs the real service in a child process."""
    directory, _ = workbench
    write_provider_plugin({"provider_id": "ai_st", "code": _code(_GOOD, directory)})

    result = ai_provider_tools.run_provider_wind_tunnel({"provider_id": "ai_st"})

    assert result["status"] == "PASS", result["diagnostics"]
    assert result["ok"] is True
    assert result["fingerprint"]
    from quantide.data.datasets.samples import SAMPLE_VERSION

    assert result["sample_version"] == SAMPLE_VERSION
    assert (directory / "ai_st.py").is_file()


def test_wind_tunnel_fails_a_unit_error_with_a_first_difference(workbench):
    directory, _ = workbench
    write_provider_plugin({"provider_id": "ai_units", "code": _code(_BAD_UNITS, directory)})

    result = ai_provider_tools.run_provider_wind_tunnel({"provider_id": "ai_units"})

    assert result["status"] == "FAIL"
    assert result["ok"] is False
    assert result["first_difference"]["field"] == "volume"
    assert "手" in (result["first_difference"]["hint"] or "")


def test_wind_tunnel_refuses_a_missing_file(workbench):
    with pytest.raises(AIToolError) as exc:
        ai_provider_tools.run_provider_wind_tunnel({"provider_id": "ghost"})
    assert exc.value.code == "provider_missing"


def test_register_refuses_a_provider_that_did_not_pass(workbench):
    directory, _ = workbench
    write_provider_plugin({"provider_id": "ai_units", "code": _code(_BAD_UNITS, directory)})

    result = ai_provider_tools.register_provider({"provider_id": "ai_units"})

    assert result["registered"] is False
    assert result["status"] == "FAIL"
    assert "PASS" in result["message"]


def test_register_then_sync_writes_the_enabled_key(workbench):
    from quantide.data.datasets.registry import enable_provider, load_registry
    from quantide.data.datasets.store import read_aux

    directory, market = workbench
    write_provider_plugin({"provider_id": "ai_st", "code": _code(_GOOD, directory)})
    registered = ai_provider_tools.register_provider({"provider_id": "ai_st"})
    assert registered["registered"] is True
    assert load_registry().providers["ai_st"].status == "PASS"

    for capability in all_caps(("SH", "SZ")):
        for name in ("SH", "SZ"):
            enable_provider(
                "ai_st",
                dataset=capability.dataset,
                market=name,
                interval=capability.interval,
            )
    result = ai_provider_tools.sync_provider_sample(
        {"provider_id": "ai_st", "start": "2024-01-01", "end": "2024-12-31"}
    )

    assert result["ok"] is True, result
    assert result["rows_written"] > 0
    assert result["diagnostics"] == []
    frame = read_aux("st_status", market)
    assert frame.height > 0
    assert set(frame["asset"].str.split(".").list.last().unique()) == {"SH", "SZ"}


def test_sync_reports_not_enabled_without_overwriting(workbench):
    from quantide.data.datasets.registry import enable_provider
    from quantide.data.datasets.store import read_aux

    directory, market = workbench
    write_provider_plugin({"provider_id": "ai_st", "code": _code(_GOOD, directory)})
    ai_provider_tools.register_provider({"provider_id": "ai_st"})
    enable_provider("ai_st", dataset="st_status", market="SH")

    result = ai_provider_tools.sync_provider_sample(
        {"provider_id": "ai_st", "start": "2024-01-01", "end": "2024-12-31"}
    )

    # The SZ key was never enabled, so that slice is refused, not silently written.
    assert result["ok"] is False
    assert any(item["code"] == "not_enabled" for item in result["diagnostics"])
    stored = read_aux("st_status", market)
    assert not stored.is_empty()
    assert set(stored["asset"].str.split(".").list.last().unique()) == {"SH"}


def test_sync_validates_the_window(workbench):
    directory, _ = workbench
    write_provider_plugin({"provider_id": "ai_st", "code": _code(_GOOD, directory)})
    with pytest.raises(AIToolError) as exc:
        ai_provider_tools.sync_provider_sample(
            {"provider_id": "ai_st", "start": "2024-12-31", "end": "2024-01-01"}
        )
    assert exc.value.code == "invalid_window"


def test_tools_never_place_a_token_in_the_result(workbench, monkeypatch):
    """A declared env requirement is reported by name, never by value."""
    directory, _ = workbench
    monkeypatch.setenv("MY_PROVIDER_TOKEN", "sk-super-secret-9999")
    code = adapt_provider_source(textwrap.dedent(_GOOD), directory).replace(
        'display_name="AI st_status",',
        'display_name="AI st_status",\n    env_requirements=("MY_PROVIDER_TOKEN",),',
    )
    result = write_provider_plugin({"provider_id": "ai_st", "code": code})
    assert result["smoke_check"]["env_requirements"] == ["MY_PROVIDER_TOKEN"]
    assert "sk-super-secret-9999" not in repr(result)


_PROMPT_EXAMPLE = """
from __future__ import annotations

import datetime
import os
import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_csv(os.environ["ST_CSV"], try_parse_dates=True)
    if frame.is_empty():
        return empty_frame(request.dataset)
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="my_source",
    env_requirements=("ST_CSV",),
    display_name="我的数据源",
    version="0.1.0",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""


def test_prompt_example_with_stdlib_imports_does_not_trigger_dependency_install(workbench):
    directory, _ = workbench
    result = write_provider_plugin({"provider_id": "my_source", "code": _code(_PROMPT_EXAMPLE, directory)})
    assert result["ok"] is True
    assert result["smoke_check"]["passed"] is True
    assert result["dependencies"] == {"ok": True, "dependencies": []}
    assert (directory / "my_source.py").is_file()


def test_dependency_extraction_uses_only_declared_dependencies():
    code = (
        "import os\nimport datetime as dt\nimport csv\n"
        "PROVIDER_PLUGIN = ProviderPlugin(provider_id='a', dependencies=('x==1.0',))\n"
    )
    assert ai_provider_tools._declared_dependencies(code) == ("x==1.0",)
    assert ai_provider_tools._declared_dependencies("import nobody_uses_this\n") == ()


@pytest.mark.parametrize("provider_id", ["tushare", "baostock", "../escape", "A_Bad", ""])
def test_install_dependencies_rejects_reserved_or_malformed_provider_id(workbench, provider_id):
    with pytest.raises(AIToolError) as exc:
        ai_provider_tools.install_provider_dependencies(
            {"provider_id": provider_id, "dependencies": ["requests==2.31.0"]}
        )
    assert exc.value.code in {"invalid_provider_id", "builtin_conflict"}


@pytest.mark.parametrize("dependency", ["requests", "x==1.0 --extra", "", "a;rm", "pkg==1.0\nrm"])
def test_install_dependencies_requires_version_constraint(workbench, dependency):
    with pytest.raises(AIToolError) as exc:
        ai_provider_tools.install_provider_dependencies(
            {"provider_id": "ai_st", "dependencies": [dependency]}
        )
    assert exc.value.code == "invalid_dependencies"


def test_install_dependencies_runs_in_cancellable_child_with_budget(workbench, monkeypatch):
    calls = []

    def fake_run_process(worker, payload, *, timeout, cancel):
        calls.append((worker, payload, timeout, cancel))
        return {"ok": False, "returncode": 1, "message": "refused"}

    monkeypatch.setattr(ai_provider_tools, "run_process", fake_run_process)
    cancel = __import__("threading").Event()
    result = ai_provider_tools.execute_tool(
        "install_provider_dependencies",
        {"provider_id": "ai_st", "dependencies": ["requests==2.31.0"]},
        cancel=cancel,
    )
    assert result["code"] == "dependency_install_failed"
    assert calls and calls[0][2] == ai_provider_tools.INSTALL_BUDGET_SECONDS
    assert calls[0][3] is cancel
    assert "site-packages" in calls[0][1]["site"]


def test_undeclared_missing_module_is_not_auto_installed(workbench, monkeypatch):
    directory, _ = workbench
    code = textwrap.dedent(_GOOD).replace(
        "import polars as pl",
        "import polars as pl\nimport not_declared_pkg_xyz",
    )
    (directory / "ai_st.py").write_text(code, encoding="utf-8")
    installs = []

    def fake_run_process(worker, payload, *, timeout, cancel):
        if worker is ai_provider_tools._install_worker:
            installs.append(payload)
            return {"ok": True}
        if payload.get("dependency_env"):
            raise AssertionError("dependency_env must not be set before installation")
        raise AIToolError(
            "provider_load_failed",
            "ProviderLoadError: ImportError: No module named 'not_declared_pkg_xyz'",
        )

    monkeypatch.setattr(ai_provider_tools, "run_process", fake_run_process)
    with pytest.raises(AIToolError) as exc:
        ai_provider_tools.run_provider_wind_tunnel({"provider_id": "ai_st"})
    assert exc.value.code == "dependency_undeclared"
    assert "not_declared_pkg_xyz" in exc.value.message
    assert not installs


def test_missing_module_declared_by_plugin_is_installed_once_then_retried(workbench, monkeypatch):
    directory, _ = workbench
    code = textwrap.dedent(_GOOD).replace(
        "import polars as pl",
        "import polars as pl\nimport declared_pkg_abc",
    ).replace(
        'display_name="AI st_status",',
        'display_name="AI st_status",\n    dependencies=("declared-pkg-abc==1.2.3",),',
    )
    (directory / "ai_st.py").write_text(code, encoding="utf-8")
    installs = []

    def fake_run_process(worker, payload, *, timeout, cancel):
        if worker is ai_provider_tools._install_worker:
            installs.append(payload)
            return {"ok": True}
        if len(installs) == 0:
            raise AIToolError(
                "provider_load_failed",
                "ProviderLoadError: ImportError: No module named 'declared_pkg_abc'",
            )
        assert payload["dependency_env"].endswith("site-packages")
        return {
            "provider_id": "ai_st",
            "status": "PASS",
            "fingerprint": "fp",
            "checks": [],
            "coverage": {},
        }

    monkeypatch.setattr(ai_provider_tools, "run_process", fake_run_process)
    result = ai_provider_tools.run_provider_wind_tunnel({"provider_id": "ai_st"})
    assert result["status"] == "PASS"
    assert len(installs) == 1
    assert installs[0]["dependencies"] == ["declared-pkg-abc==1.2.3"]


def test_missing_module_that_is_not_an_safe_identifier_is_not_installed(workbench, monkeypatch):
    directory, _ = workbench
    (directory / "ai_st.py").write_text(textwrap.dedent(_GOOD), encoding="utf-8")
    monkeypatch.setattr(
        ai_provider_tools,
        "run_process",
        lambda *a, **k: (_ for _ in ()).throw(AIToolError("provider_load_failed", "No module named ''")),
    )
    with pytest.raises(AIToolError) as exc:
        ai_provider_tools.run_provider_wind_tunnel({"provider_id": "ai_st"})
    assert exc.value.code == "provider_load_failed"


def test_check_summary_exposes_minor_only_and_merged_difference_summary():
    report = {
        "status": "FAIL",
        "provider_id": "ai_st",
        "fingerprint": "fp",
        "sample_version": "v3",
        "first_difference": {"field": "volume"},
        "coverage": {"rows_compared": 1000},
        "checks": [
            {"check_id": "L1.contract", "layer": "L1", "required": True, "status": "PASS"},
            {
                "check_id": "L2.sample",
                "layer": "L2",
                "required": True,
                "status": "FAIL",
                "message": "volume expected 1 got 1.0001",
                "details": {
                    "difference_summary": {
                        "rows_compared": 500,
                        "diff_count": 2,
                        "diff_ratio": 0.004,
                        "fields": {"volume": {"count": 2, "max_abs_diff": 0.01, "max_rel_diff": 0.0001}},
                        "samples": [{"date": "2024-05-06", "asset": "600519.SH", "field": "volume", "expected": 1.0, "got": 1.0001}],
                        "minor_only": True,
                    }
                },
            },
            {"check_id": "L3.invariants", "layer": "L3", "required": True, "status": "PASS"},
        ],
    }
    summary = ai_provider_tools._check_summary(report)
    assert summary["minor_only"] is True
    assert summary["difference_summary"]["diff_count"] == 2
    assert summary["difference_summary"]["rows_compared"] == 500
    assert summary["difference_summary"]["samples"]


def test_check_summary_marks_price_failure_as_not_minor_only():
    report = {
        "status": "FAIL",
        "checks": [
            {"check_id": "L1.contract", "layer": "L1", "required": True, "status": "PASS"},
            {
                "check_id": "L2.sample",
                "layer": "L2",
                "required": True,
                "status": "FAIL",
                "details": {
                    "difference_summary": {
                        "rows_compared": 100,
                        "diff_count": 1,
                        "fields": {"close": {"count": 1, "max_abs_diff": 0.01, "max_rel_diff": 0.001}},
                        "samples": [],
                        "minor_only": False,
                    }
                },
            },
            {"check_id": "L3.invariants", "layer": "L3", "required": True, "status": "PASS"},
        ],
    }
    summary = ai_provider_tools._check_summary(report)
    assert summary["minor_only"] is False


def test_sync_provider_sample_is_not_exposed_to_the_model_but_assets_filter_is_safe():
    names = {entry["function"]["name"] for entry in TOOL_SCHEMAS}
    assert "sync_provider_sample" not in names
    assert "enable_provider" not in names
    assert ai_provider_tools._asset_filter({"assets": None}) is None
    assert ai_provider_tools._asset_filter({}) is None
    assert ai_provider_tools._asset_filter({"assets": ["600519.SH", " 000001.SZ "]}) == [
        "600519.SH",
        "000001.SZ",
    ]


def test_check_summary_treats_l2_pass_as_resolved_and_merges_minor_fail():
    report = {
        "status": "FAIL",
        "checks": [
            {"check_id": "L1.contract", "layer": "L1", "required": True, "status": "PASS"},
            {"check_id": "L2.SH", "layer": "L2", "required": True, "status": "PASS"},
            {
                "check_id": "L2.SZ",
                "layer": "L2",
                "required": True,
                "status": "FAIL",
                "message": "volume expected 1 got 1.0001",
                "details": {
                    "difference_summary": {
                        "rows_compared": 500,
                        "diff_count": 2,
                        "diff_ratio": 0.004,
                        "fields": {"volume": {"count": 2, "max_abs_diff": 0.01, "max_rel_diff": 0.0001}},
                        "samples": [{"date": "2025-11-10", "asset": "000001.SZ", "field": "volume"}],
                        "minor_only": True,
                    }
                },
            },
            {"check_id": "L3.invariants", "layer": "L3", "required": True, "status": "PASS"},
        ],
    }
    summary = ai_provider_tools._check_summary(report)
    assert summary["minor_only"] is True
    assert summary["difference_summary"]["diff_count"] == 2
    assert summary["difference_summary"]["rows_compared"] == 500
    assert summary["difference_summary"]["fields"]["volume"]["count"] == 2
    assert summary["difference_summary"]["samples"]
