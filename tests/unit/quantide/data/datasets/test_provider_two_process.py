"""AC-6006 / FR-6005: Provider 独立进程样本对照.

The wind tunnel runs in two child processes with disjoint duties:

* the produce child imports the provider and writes one bounded file per
  complete request (dataset, market, interval, start, end);
* the compare child reads only the parent-allocated files plus the bundled
  samples and runs L1/L2/L3, and never imports a provider module.

These tests pin the application-level separation of duties (not an OS
sandbox): the request identity includes the window, the parent allocates a
portable unique file per request, two legal windows get two keys, a missing /
duplicate / unexpected / over-budget set is a stable non-PASS, the produce
child never imports the sample/compare modules, the compare child never
imports a provider, and the Step-1 static scan still refuses a hard-coded
answer key before any data is produced.

The process-boundary and PID assertions run inside the real spawned children,
recording their own ``sys.modules`` and ``os.getpid`` when each duty finishes —
not a same-interpreter diff.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.samples import read_sample
from quantide.service import provider_runner, provider_service
from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet

# A provider that returns the same st_status rows for every market; the tunnel
# must still keep SH and SZ in separate shards instead of overwriting one.
_TWO_MARKETS = """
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
    provider_id="two_markets",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

# Two legal bars:1d declarations for the same SH market over two windows.  The
# request identity must include the window so these are two keys, not one.
_TWO_WINDOWS = """
import pathlib
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "bars_1d.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    if request.start:
        frame = frame.filter(pl.col("date") >= pl.lit(request.start).str.to_date())
    if request.end:
        frame = frame.filter(pl.col("date") <= pl.lit(request.end).str.to_date())
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="two_windows",
    capabilities=(
        DatasetCapability(
            dataset="bars:1d", markets=("SH",), interval="1d",
            start="2024-01-02", end="2024-01-31",
        ),
        DatasetCapability(
            dataset="bars:1d", markets=("SH",), interval="1d",
            start="2024-02-01", end="2024-02-29",
        ),
    ),
    read=read,
)
"""

# A provider that raises for the SZ market only, so a missing shard is real.
_MISSING_MARKET = """
import pathlib
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    if request.markets == ("SZ",):
        raise RuntimeError("no SZ data")
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="missing_market",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

_HARDCODED = """
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame

SAMPLE = "assets/samples/v1/bars_1d.parquet"


def read(request: DatasetRequest) -> pl.DataFrame:
    return empty_frame(request.dataset)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="hardcoded_ac6006",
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
    provider_id="bad_units",
    capabilities=(DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),),
    read=read,
)
"""


@pytest.fixture
def provider_dir(tmp_path: Path):
    config = tmp_path / "config"
    previous = set_app_config_dir_override(config)
    directory = config / "providers"
    directory.mkdir(parents=True)
    write_dataset_parquet(directory, "st_status", read_sample("st_status"))
    write_dataset_parquet(directory, "bars:1d", read_sample("bars:1d"))
    yield directory
    set_app_config_dir_override(previous)


def _write(directory: Path, name: str, body: str) -> Path:
    path = directory / f"{name}.py"
    path.write_text(adapt_provider_source(textwrap.dedent(body), directory), encoding="utf-8")
    return path


def _spec(dataset="st_status", market="SH", interval=None, start=None, end=None):
    return provider_runner.request_identity(dataset, market, interval, start, end)


# ---------------------------------------------------------------------------
# Request identity: window is part of the key; names are portable.
# ---------------------------------------------------------------------------


def test_request_key_includes_the_window():
    jan = _spec("bars:1d", "SH", "1d", "2024-01-02", "2024-01-31")
    feb = _spec("bars:1d", "SH", "1d", "2024-02-01", "2024-02-29")
    assert provider_runner.request_key(jan) != provider_runner.request_key(feb)
    # Same dataset/market/interval but different window ⇒ different key.
    assert provider_runner.request_key(jan) != provider_runner.request_key(
        _spec("bars:1d", "SH", "1d", "2024-01-02", "2024-01-30")
    )


def test_request_key_is_market_and_interval_specific():
    assert provider_runner.request_key(_spec("bars:1d", "SH", "1d")) != provider_runner.request_key(
        _spec("bars:1d", "SZ", "1d")
    )
    assert provider_runner.request_key(
        _spec("st_status", "SH", None)
    ) != provider_runner.request_key(_spec("st_status", "SH", "1d"))


def test_portable_filename_has_no_colon_and_is_unique_per_window():
    jan = _spec("bars:1d", "SH", "1d", "2024-01-02", "2024-01-31")
    feb = _spec("bars:1d", "SH", "1d", "2024-02-01", "2024-02-29")
    name_jan = provider_runner.portable_filename(jan)
    name_feb = provider_runner.portable_filename(feb)
    assert ":" not in name_jan and ":" not in name_feb
    assert name_jan.endswith(".parquet")
    assert name_jan != name_feb
    # A plain SH/SZ dataset name also never leaks a colon.
    assert ":" not in provider_runner.portable_filename(_spec("bars:1d", "SZ", "1d"))


# ---------------------------------------------------------------------------
# Real entry: two windows → two shards; drop one → non-PASS.
# ---------------------------------------------------------------------------


def test_two_windows_produce_two_distinct_shards(provider_dir):
    _write(provider_dir, "two_windows", _TWO_WINDOWS)
    target, directory = provider_service._isolated_target("two_windows", None)
    out = provider_runner.run_provider_check(target, directory=directory)
    assert out.ok, out.error
    plan = provider_runner._plan_requests(out.value["metadata"], Path("/tmp/x"))
    keys = [item["key"] for item in plan]
    assert len(keys) == len(set(keys))
    assert len(keys) >= 2
    two_window_keys = [
        item for item in plan if (item.get("request") or {}).get("dataset") == "bars:1d"
        and (item.get("request") or {}).get("start") in {"2024-01-02", "2024-02-01"}
    ]
    assert len(two_window_keys) == 2


def test_missing_window_is_a_stable_non_pass(provider_dir):
    """A provider that only returns one of two legal windows cannot be PASS."""
    _write(
        provider_dir,
        "one_window",
        """
import pathlib
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "bars_1d.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    # Return rows only for the January window; February comes back empty.
    if request.start and request.start.startswith("2024-02"):
        return frame.head(0)
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="one_window",
    capabilities=(
        DatasetCapability(
            dataset="bars:1d", markets=("SH",), interval="1d",
            start="2024-01-02", end="2024-01-31",
        ),
        DatasetCapability(
            dataset="bars:1d", markets=("SH",), interval="1d",
            start="2024-02-01", end="2024-02-29",
        ),
    ),
    read=read,
)
""",
    )
    from quantide.service.provider_service import check_provider

    outcome = check_provider("one_window", isolated=True)
    assert outcome.status.value != "PASS"


# ---------------------------------------------------------------------------
# Parent verification: complete / metadata / artefact / budget.
# ---------------------------------------------------------------------------


def test_duplicate_shard_key_is_rejected():
    plan = [
        {"key": "a", "request": _spec("st_status", "SH"), "path": "/tmp/x/a.parquet"},
        {"key": "b", "request": _spec("st_status", "SZ"), "path": "/tmp/x/b.parquet"},
    ]
    produced = [
        {"key": "a", "request": plan[0]["request"], "path": plan[0]["path"], "bytes": 1, "rows": 1},
        {"key": "a", "request": plan[0]["request"], "path": plan[0]["path"], "bytes": 1, "rows": 1},
    ]
    problem = provider_runner._verify_plan(plan, produced)
    assert problem is not None and "重复" in problem


def test_missing_shard_key_is_rejected():
    plan = [
        {"key": "a", "request": _spec("st_status", "SH"), "path": "/tmp/x/a.parquet"},
        {"key": "b", "request": _spec("st_status", "SZ"), "path": "/tmp/x/b.parquet"},
    ]
    produced = [
        {"key": "a", "request": plan[0]["request"], "path": plan[0]["path"], "bytes": 1, "rows": 1},
    ]
    problem = provider_runner._verify_plan(plan, produced)
    assert problem is not None and "缺少" in problem


def test_unexpected_shard_key_is_rejected():
    plan = [{"key": "a", "request": _spec("st_status", "SH"), "path": "/tmp/x/a.parquet"}]
    produced = [
        {"key": "a", "request": plan[0]["request"], "path": plan[0]["path"], "bytes": 1, "rows": 1},
        {
            "key": "x",
            "request": _spec("st_status", "SZ"),
            "path": "/tmp/x/x.parquet",
            "bytes": 1,
            "rows": 1,
        },
    ]
    problem = provider_runner._verify_plan(plan, produced)
    assert problem is not None and "未预期" in problem


def test_metadata_mismatch_is_rejected(tmp_path):
    path = tmp_path / "a.parquet"
    path.write_bytes(b"x")
    plan = [{"key": "a", "request": _spec("st_status", "SH"), "path": str(path)}]
    produced = [
        {
            "key": "a",
            "request": _spec("st_status", "SZ"),  # wrong request identity
            "path": str(path),
            "bytes": 1,
            "rows": 1,
        }
    ]
    problem = provider_runner._verify_plan(plan, produced)
    assert problem is not None and "元数据" in problem


def test_artefact_path_mismatch_is_rejected(tmp_path):
    real = tmp_path / "a.parquet"
    real.write_bytes(b"x")
    other = tmp_path / "b.parquet"
    other.write_bytes(b"x")
    plan = [{"key": "a", "request": _spec("st_status", "SH"), "path": str(real)}]
    produced = [
        {"key": "a", "request": plan[0]["request"], "path": str(other), "bytes": 1, "rows": 1}
    ]
    problem = provider_runner._verify_plan(plan, produced)
    assert problem is not None and "位置" in problem


def test_total_budget_is_actually_enforced(provider_dir, monkeypatch):
    """A real over-budget run is refused, not merely a constant assertion."""
    _write(provider_dir, "two_markets", _TWO_MARKETS)
    monkeypatch.setattr(provider_runner, "MAX_TOTAL_OUTPUT_ROWS", 1)
    target, directory = provider_service._isolated_target("two_markets", None)
    out = provider_runner.run_provider_check(target, directory=directory)
    assert not (out.ok and out.value and out.value.get("report", {}).get("status") == "PASS")
    # Either the parent's artefact check or the compare child's budget check fires.
    assert out.error or (out.value or {}).get("status") == "error"


# ---------------------------------------------------------------------------
# Real spawned process boundary: each child records its own modules and PID.
# ---------------------------------------------------------------------------


def test_produce_and_compare_children_record_own_modules_and_pid(provider_dir, tmp_path):
    """Both real spawned children record their own modules and PID when done."""
    import os

    _write(provider_dir, "two_markets", _TWO_MARKETS)
    produce_record = tmp_path / "produce.json"
    compare_record = tmp_path / "compare.json"
    target, directory = provider_service._isolated_target("two_markets", None)
    out = provider_runner.run_provider_check(
        target,
        directory=directory,
        boundary_record={"produce": str(produce_record), "compare": str(compare_record)},
    )
    assert out.ok, out.error
    produce = json.loads(produce_record.read_text())
    compare = json.loads(compare_record.read_text())

    # Each ran in a real spawned child, not this interpreter.
    assert produce["pid"] != os.getpid()
    assert compare["pid"] != os.getpid()
    assert produce["pid"] != compare["pid"]
    # Produce imports the provider but not samples/compare.
    assert produce["has_provider"] is True
    assert produce["has_samples"] is False
    assert produce["has_compare"] is False
    # Compare imports samples/compare but no provider.
    assert compare["has_samples"] is True
    assert compare["has_compare"] is True
    assert compare["has_provider"] is False


# ---------------------------------------------------------------------------
# Step 1 still runs; the real CLI green/red.
# ---------------------------------------------------------------------------


def test_static_scan_still_refuses_before_compare(provider_dir):
    _write(provider_dir, "hardcoded_ac6006", _HARDCODED)
    target, directory = provider_service._isolated_target("hardcoded_ac6006", None)
    out = provider_runner.run_provider_check(target, directory=directory)
    assert out.ok, out.error
    report = out.value["report"]
    assert report["status"] == "FAIL"
    assert [item["check_id"] for item in report["checks"]] == ["L0.static"]


def test_normal_and_bad_units_through_the_real_entry(provider_dir, capsys):
    """Real CLI: a correct provider PASSes; a unit bug FAILs with a volume diff."""
    import quantide.cli as cli

    _write(provider_dir, "two_markets", _TWO_MARKETS)
    _write(provider_dir, "bad_units", _BAD_UNITS)

    code = cli.main(["provider", "check", "two_markets", "--json"])
    good = json.loads(capsys.readouterr().out)
    assert code == 0 and good["status"] == "PASS"

    code = cli.main(["provider", "check", "bad_units", "--json"])
    bad = json.loads(capsys.readouterr().out)
    assert code == 3 and bad["status"] == "FAIL"
    mismatch = [d for d in bad["diagnostics"] if d["code"] == "SAMPLE_MISMATCH"][0]
    first = mismatch["first_difference"]
    assert first and first["field"] == "volume"
    assert first["expected"] != first["got"]
