"""Provider CLI envelopes, exit codes, discovery skips and the register gate."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

import quantide.cli as cli
from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets.registry import load_registry
from quantide.data.datasets.samples import SAMPLE_VERSION, read_sample
from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet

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
    provider_id="good_st",
    display_name="parquet st_status",
    version="1.0.0",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

_EMPTY = """
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame


def read(request: DatasetRequest) -> pl.DataFrame:
    return empty_frame(request.dataset)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="empty_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
"""

_BROKEN_UNITS = """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "bars_1d.parquet")
    return frame.with_columns((pl.col("volume") * 100).alias("volume"))


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="bad_units",
    capabilities=(
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
    ),
    read=read,
)
"""

_SYNTAX_ERROR = "def broken(:\n    pass\n"
_NO_DECLARATION = "VALUE = 1\n"


@pytest.fixture
def provider_dir(tmp_path, monkeypatch):
    config = tmp_path / "config"
    previous = set_app_config_dir_override(config)
    directory = config / "providers"
    directory.mkdir(parents=True)
    # R-03: a "good" provider may not import the sample API, so it reads a
    # legitimate parquet seeded beside it.
    write_dataset_parquet(directory, "st_status", read_sample("st_status"))
    write_dataset_parquet(directory, "bars:1d", read_sample("bars:1d"))
    yield directory
    set_app_config_dir_override(previous)


def _write(directory: Path, name: str, body: str) -> Path:
    path = directory / f"{name}.py"
    path.write_text(adapt_provider_source(textwrap.dedent(body), directory), encoding="utf-8")
    return path


def _run(capsys, argv: list[str]) -> tuple[dict, int]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return json.loads(captured.out), code


def test_init_writes_a_discoverable_template(provider_dir, capsys):
    payload, code = _run(
        capsys,
        ["provider", "init", "my_st", "--dataset", "st_status", "--market", "SH,SZ", "--json"],
    )
    assert code == 0
    assert payload["command"] == "provider.init"
    path = Path(payload["data"]["path"])
    assert path.exists()
    listing, _ = _run(capsys, ["provider", "list", "--json"])
    assert [item["provider_id"] for item in listing["data"]["providers"]] == ["my_st"]


def test_init_generates_the_declared_bar_intervals(provider_dir, capsys):
    payload, code = _run(
        capsys,
        [
            "provider",
            "init",
            "my_bars",
            "--dataset",
            "bars:1d",
            "--dataset",
            "bars:30m",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code == 0
    source = Path(payload["data"]["path"]).read_text(encoding="utf-8")
    assert 'DatasetCapability(dataset="bars:1d", markets=(\'SH\',), interval="1d")' in source
    assert 'DatasetCapability(dataset="bars:30m", markets=(\'SH\',), interval="30m")' in source
    assert "*_status" not in source


def test_init_rejects_unknown_dataset(provider_dir, capsys):
    payload, code = _run(capsys, ["provider", "init", "my_st", "--dataset", "nope", "--json"])
    assert code == 2
    assert payload["ok"] is False


def test_check_reports_pass_with_exit_zero(provider_dir, capsys):
    _write(provider_dir, "good_st", _GOOD)
    payload, code = _run(capsys, ["provider", "check", "good_st", "--json"])
    assert code == 0
    assert payload["status"] == "PASS"
    assert payload["data"]["coverage"]["rows_compared"] > 0
    assert payload["fingerprints"]["checker_version"]


def test_check_reports_inconclusive_with_exit_four(provider_dir, capsys):
    _write(provider_dir, "empty_st", _EMPTY)
    payload, code = _run(capsys, ["provider", "check", "empty_st", "--json"])
    assert code == 4
    assert payload["status"] == "INCONCLUSIVE"


def test_unit_error_is_fail_with_exit_three(provider_dir, capsys):
    _write(provider_dir, "bad_units", _BROKEN_UNITS)
    payload, code = _run(capsys, ["provider", "check", "bad_units", "--json"])
    assert code == 3
    assert payload["status"] == "FAIL"
    first = payload["diagnostics"][0]["first_difference"]
    assert first["field"] == "volume"
    assert "手" in first["hint"]


def test_register_refuses_non_pass(provider_dir, capsys):
    _write(provider_dir, "empty_st", _EMPTY)
    payload, code = _run(capsys, ["provider", "register", "empty_st", "--json"])
    assert code == 4
    assert payload["data"]["registered"] is False
    assert load_registry().providers == {}


def test_register_then_enable(provider_dir, capsys):
    _write(provider_dir, "good_st", _GOOD)
    payload, code = _run(capsys, ["provider", "register", "good_st", "--json"])
    assert code == 0 and payload["data"]["registered"] is True
    enabled, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "good_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code == 0
    assert enabled["data"]["key"] == "st_status|SH|-"
    assert load_registry().enabled["st_status|SH|-"] == "good_st"


def test_enable_rejects_interval_mismatch(provider_dir, capsys):
    _write(provider_dir, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    payload, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "good_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--interval",
            "1d",
            "--json",
        ],
    )
    assert code == 2
    assert payload["ok"] is False


def test_check_rejects_modified_source_as_stale_in_listing(provider_dir, capsys):
    path = _write(provider_dir, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    listing, _ = _run(capsys, ["provider", "list", "--json"])
    status = {item["provider_id"]: item["status"] for item in listing["data"]["providers"]}
    assert status["good_st"] == "STALE"


def test_enable_rejects_a_stale_provider(provider_dir, capsys):
    """A source edit after PASS must not be enable-able through the CLI either."""
    path = _write(provider_dir, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    payload, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "good_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code != 0
    assert payload["ok"] is False
    assert load_registry().enabled == {}


def test_enable_rejects_a_same_version_sample_digest_change(provider_dir, capsys):
    """The CLI gate compares the verified content digest, not just sample_version."""
    import json as json_module

    from quantide.data.datasets.registry import registry_path

    _write(provider_dir, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    registry = registry_path()
    payload = json_module.loads(registry.read_text(encoding="utf-8"))
    payload["providers"]["good_st"]["sample_digest"] = "a-different-content-digest"
    registry.write_text(json_module.dumps(payload), encoding="utf-8")

    listing, _ = _run(capsys, ["provider", "list", "--json"])
    entry = listing["data"]["providers"][0]
    assert entry["status"] == "STALE"
    assert "摘要" in entry["stale_reason"]

    enabled, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "good_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code != 0
    assert enabled["ok"] is False
    assert load_registry().enabled == {}


def test_enable_rejects_a_checker_version_change(provider_dir, capsys):
    import json as json_module

    from quantide.data.datasets.registry import registry_path

    _write(provider_dir, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    registry = registry_path()
    payload = json_module.loads(registry.read_text(encoding="utf-8"))
    payload["providers"]["good_st"]["checker_version"] = "0.9.0"
    registry.write_text(json_module.dumps(payload), encoding="utf-8")

    enabled, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "good_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code != 0
    assert enabled["ok"] is False
    assert load_registry().enabled == {}


def test_enable_rejects_when_declarations_cannot_be_read(provider_dir, capsys, monkeypatch):
    """The CLI gate also needs a live declaration, not just the stored one."""
    from quantide.service.provider_runner import IsolatedOutcome

    _write(provider_dir, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_discovery",
        lambda _root, **_kwargs: IsolatedOutcome("timeout", error="budget exceeded"),
    )
    payload, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "good_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code != 0
    assert payload["ok"] is False
    assert "无法确认" in json.dumps(payload, ensure_ascii=False)
    assert load_registry().enabled == {}


def test_discovery_skips_broken_files(provider_dir, capsys):
    _write(provider_dir, "good_st", _GOOD)
    _write(provider_dir, "syntax_bad", _SYNTAX_ERROR)
    _write(provider_dir, "no_decl", _NO_DECLARATION)
    listing, _ = _run(capsys, ["provider", "list", "--json"])
    assert [item["provider_id"] for item in listing["data"]["providers"]] == ["good_st"]
    reasons = {Path(item["path"]).stem: item["reason"] for item in listing["data"]["skipped"]}
    assert reasons["syntax_bad"] == "SyntaxError"
    assert reasons["no_decl"] == "MissingProviderDeclaration"


def test_source_checkout_provider_dir_is_rejected(capsys):
    """A `--dir` inside the checkout must never be scanned or executed."""
    checkout = Path(__file__).resolve().parents[5]
    payload, _ = _run(
        capsys, ["provider", "list", "--dir", str(checkout / "quantide"), "--json"]
    )
    assert payload["data"]["providers"] == []
    reasons = [item["reason"] for item in payload["data"]["skipped"]]
    assert reasons == ["SourceCheckoutRejected"]


def test_discovery_reports_an_invalid_provider_id(provider_dir, capsys):
    """AC-5207: a declaration with an unusable provider_id is skipped precisely."""
    _write(provider_dir, "good_st", _GOOD)
    _write(
        provider_dir,
        "bad_id",
        _GOOD.replace('provider_id="good_st"', 'provider_id="Bad-Id!"'),
    )
    listing, code = _run(capsys, ["provider", "list", "--json"])
    assert code == 0
    assert [item["provider_id"] for item in listing["data"]["providers"]] == ["good_st"]
    reasons = {Path(item["path"]).stem: item["reason"] for item in listing["data"]["skipped"]}
    assert reasons["bad_id"] == "InvalidMetadata"


def test_discovery_reports_a_duplicate_provider_id(provider_dir, capsys):
    """AC-5207: a second declaration of the same id never becomes a second provider.

    ``provider_id`` must equal the file stem, so the duplicate is caught one
    step earlier as ``FilenameMismatch``.  The contract that matters is that
    exactly one provider survives and the other file is reported, not silently
    dropped.
    """
    _write(provider_dir, "good_st", _GOOD)
    _write(provider_dir, "other_st", _GOOD)  # declares provider_id="good_st"
    listing, code = _run(capsys, ["provider", "list", "--json"])
    assert code == 0
    assert [item["provider_id"] for item in listing["data"]["providers"]] == ["good_st"]
    reasons = {Path(item["path"]).stem: item["reason"] for item in listing["data"]["skipped"]}
    assert reasons == {"other_st": "FilenameMismatch"}


def test_sample_install_envelope(provider_dir, capsys):
    payload, code = _run(capsys, ["sample", "install", "--json"])
    assert code == 0
    assert payload["data"]["sample_version"] == SAMPLE_VERSION
    assert Path(payload["data"]["target"]).exists()


def test_json_output_has_no_nan(provider_dir, capsys):
    _write(provider_dir, "good_st", _GOOD)
    payload, _ = _run(capsys, ["provider", "check", "good_st", "--json"])
    text = json.dumps(payload, allow_nan=False)
    assert "NaN" not in text and "Infinity" not in text


def test_provider_enable_unknown_is_rejected(provider_dir, capsys):
    payload, code = _run(
        capsys,
        [
            "provider",
            "enable",
            "ghost",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ],
    )
    assert code == 2
    assert payload["ok"] is False


_HARDCODED = '''
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame

SAMPLE = "assets/samples/v1/bars_1d.parquet"


def read(request: DatasetRequest) -> pl.DataFrame:
    return empty_frame(request.dataset)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="hardcoded_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
'''


def test_check_rejects_a_provider_that_reads_the_sample_path(provider_dir, capsys):
    """AC-5213: a provider may not point at the answer key."""
    _write(provider_dir, "hardcoded_st", _HARDCODED)
    payload, code = _run(capsys, ["provider", "check", "hardcoded_st", "--json"])
    assert code == 3
    assert payload["status"] == "FAIL"
    checks = {item["check_id"]: item["status"] for item in payload["data"]["checks"]}
    assert checks == {"L0.static": "FAIL"}
    assert payload["diagnostics"][0]["code"] == "WIND_TUNNEL_FAIL"
    assert "sample_path" in payload["diagnostics"][0]["message"]


def test_check_runs_isolated_when_asked(provider_dir):
    """The web/workbench path runs the provider import in a child process."""
    from quantide.service.provider_service import check_provider

    _write(provider_dir, "good_st", _GOOD)
    outcome = check_provider("good_st", isolated=True)
    assert outcome.status.value == "PASS"
    assert outcome.report.fingerprint
    assert {item.check_id for item in outcome.report.checks} == {
        "L1.contract",
        "L2.sample",
        "L3.invariants",
    }


_PID_PROVIDER = '''
import os
from pathlib import Path

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = Path(__file__).resolve().parent
Path({marker!r}).write_text(str(os.getpid()))


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="pid_st",
    version="1.0.0",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
'''


def _write_pid_provider(directory: Path) -> Path:
    marker = directory / "pid_st.pid"
    path = directory / "pid_st.py"
    path.write_text(
        adapt_provider_source(
            textwrap.dedent(_PID_PROVIDER.format(marker=str(marker))), directory
        ), encoding="utf-8"
    )
    return marker


def _imported_provider_modules(provider_id: str) -> list[str]:
    return [name for name in sys.modules if f"quantide_provider_{provider_id}_" in name]


def test_cli_check_runs_the_provider_in_a_child_process(provider_dir, capsys):
    """AC-5213: `provider check` must not import user code in the CLI process."""
    marker = _write_pid_provider(provider_dir)
    payload, code = _run(capsys, ["provider", "check", "pid_st", "--json"])
    assert code == 0
    assert payload["status"] == "PASS"
    assert marker.is_file(), "the provider was never imported anywhere"
    assert int(marker.read_text(encoding="utf-8")) != os.getpid()
    assert _imported_provider_modules("pid_st") == []


def test_cli_register_runs_the_provider_in_a_child_and_records_pass(provider_dir, capsys):
    marker = _write_pid_provider(provider_dir)
    payload, code = _run(capsys, ["provider", "register", "pid_st", "--json"])
    assert code == 0
    assert payload["data"]["registered"] is True
    assert int(marker.read_text(encoding="utf-8")) != os.getpid()
    assert _imported_provider_modules("pid_st") == []
    record = load_registry().providers["pid_st"]
    assert record.status == "PASS"
    assert record.sample_digest and record.fingerprint


def test_cli_register_refuses_non_pass_and_writes_nothing(provider_dir, capsys):
    _write(provider_dir, "empty_st", _EMPTY)
    payload, code = _run(capsys, ["provider", "register", "empty_st", "--json"])
    assert code == 4
    assert payload["data"]["registered"] is False
    assert load_registry().providers == {}


def test_cli_check_reports_a_missing_provider_as_contract_error(provider_dir, capsys):
    payload, code = _run(capsys, ["provider", "check", "ghost_st", "--json"])
    assert code == 2
    assert payload["ok"] is False
    assert payload["status"] == "ERROR"


def test_cli_check_reports_a_child_budget_as_inconclusive(provider_dir, capsys, monkeypatch):
    """A child that times out is "not enough evidence", not a traceback."""
    from quantide.service.provider_runner import IsolatedOutcome

    _write(provider_dir, "good_st", _GOOD)
    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_check",
        lambda *_args, **_kwargs: IsolatedOutcome("timeout", error="budget exceeded"),
    )
    payload, code = _run(capsys, ["provider", "check", "good_st", "--json"])
    assert code == 4
    assert payload["ok"] is False
    assert "budget exceeded" in json.dumps(payload, ensure_ascii=False)


def test_cli_register_refuses_when_evidence_changes_after_the_run(provider_dir, capsys, monkeypatch):
    """A source edit between the child run and the locked write is refused."""
    from quantide.service import provider_service

    path = _write(provider_dir, "good_st", _GOOD)
    original = provider_service._isolated_check

    def edited_after_check(provider_id, *, directory=None):
        result = original(provider_id, directory=directory)
        path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
        return result

    monkeypatch.setattr(provider_service, "_isolated_check", edited_after_check)
    payload, code = _run(capsys, ["provider", "register", "good_st", "--json"])
    assert code == 4
    assert payload["ok"] is False
    assert load_registry().providers == {}


def test_child_report_round_trips_the_whole_comparison(provider_dir):
    """The parent keeps the child's exact diagnostics, not an empty placeholder."""
    from quantide.service.provider_runner import run_provider_check
    from quantide.service.provider_service import _isolated_target, _outcome_from_report

    _write(provider_dir, "bad_units", _BROKEN_UNITS)
    target, directory = _isolated_target("bad_units", None)
    raw = run_provider_check(target, directory=directory)
    assert raw.ok and raw.value is not None
    payload = dict(raw.value["report"])
    rebuilt = _outcome_from_report(payload)
    assert rebuilt.report.as_dict() == payload
    assert rebuilt.exit_code == 3
    first = rebuilt.report.first_difference
    assert first is not None
    assert first.expected != first.got


def test_cli_register_refuses_a_timed_out_child_and_writes_nothing(
    provider_dir, capsys, monkeypatch
):
    """No evidence, no write: a killed child cannot be recorded as PASS."""
    from quantide.service.provider_runner import IsolatedOutcome

    _write(provider_dir, "good_st", _GOOD)
    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_check",
        lambda *_args, **_kwargs: IsolatedOutcome("timeout", error="budget exceeded"),
    )
    payload, code = _run(capsys, ["provider", "register", "good_st", "--json"])
    assert code == 4
    assert payload["ok"] is False
    assert payload["status"] == "INCONCLUSIVE"
    assert load_registry().providers == {}


def test_child_errors_are_rebuilt_as_their_classified_types():
    """The CLI exit-code mapper depends on the type, not on message parsing."""
    from quantide.data.datasets.errors import (
        NotSupportedError,
        ProviderError,
        SchemaMismatchError,
    )
    from quantide.service.provider_service import _child_error

    schema = _child_error({"code": "schema_mismatch", "message": "列不匹配"})
    refused = _child_error({"code": "not_supported", "message": "未声明"})
    invalid = _child_error({"code": "invalid_request", "message": "找不到 Provider"})
    crashed = _child_error({"code": "worker_error", "message": "RuntimeError: boom"})
    assert isinstance(schema, SchemaMismatchError)
    assert isinstance(refused, NotSupportedError)
    assert isinstance(invalid, ValueError)
    assert isinstance(crashed, ProviderError)


def test_cli_check_accepts_a_provider_file_path_without_parent_import(
    provider_dir, capsys
):
    """A path target is resolved for the child, never imported by the CLI."""
    path = provider_dir / "pid_st.py"
    marker = _write_pid_provider(provider_dir)
    before = set(_imported_provider_modules("pid_st"))
    payload, code = _run(capsys, ["provider", "check", str(path), "--json"])
    assert code == 0
    assert payload["status"] == "PASS"
    assert int(marker.read_text(encoding="utf-8")) != os.getpid()
    assert set(_imported_provider_modules("pid_st")) == before


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    """Provide an isolated config home and data home for real sync writes."""
    config = tmp_path / "config"
    market = tmp_path / "market"
    previous = set_app_config_dir_override(config)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(market))
    directory = config / "providers"
    directory.mkdir(parents=True)
    write_dataset_parquet(directory, "st_status", read_sample("st_status"))
    yield directory, market
    set_app_config_dir_override(previous)


def test_cli_list_discovers_in_a_child_process(provider_dir, capsys):
    """AC-5227: `provider list` must not import providers in the CLI process."""
    marker = _write_pid_provider(provider_dir)
    payload, code = _run(capsys, ["provider", "list", "--json"])
    assert code == 0
    assert [item["provider_id"] for item in payload["data"]["providers"]] == ["pid_st"]
    assert int(marker.read_text(encoding="utf-8")) != os.getpid()
    assert _imported_provider_modules("pid_st") == []


def test_cli_list_reports_a_child_timeout_as_inconclusive(provider_dir, capsys, monkeypatch):
    """A failed discovery is a diagnostic, never an empty "no providers" list."""
    from quantide.service.provider_runner import IsolatedOutcome

    _write(provider_dir, "good_st", _GOOD)
    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_discovery",
        lambda *_args, **_kwargs: IsolatedOutcome(
            "timeout", error="provider discovery exceeded its time budget"
        ),
    )
    payload, code = _run(capsys, ["provider", "list", "--json"])
    assert code == 4
    assert payload["ok"] is False
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["data"]["providers"] == []
    assert payload["diagnostics"][0]["code"] == "DISCOVERY_FAILED"
    assert "budget" in payload["diagnostics"][0]["message"]


def test_cli_sync_imports_reads_and_writes_in_a_child(sync_env, capsys):
    """AC-5227: the CLI parent neither imports nor reads in the provider."""
    from quantide.data.datasets.store import read_aux

    directory, market = sync_env
    marker = _write_pid_provider(directory)
    _run(capsys, ["provider", "register", "pid_st", "--json"])
    for name in ("SH", "SZ"):
        _, code = _run(
            capsys,
            ["provider", "enable", "pid_st", "--dataset", "st_status", "--market", name, "--json"],
        )
        assert code == 0
    # `enable` also runs a child discovery, so clear the marker to prove that
    # *this* sync is what imports the provider.
    marker.unlink()
    payload, code = _run(
        capsys,
        [
            "provider",
            "sync",
            "pid_st",
            "--dataset",
            "st_status",
            "--start",
            "2024-01-01",
            "--end",
            "2024-12-31",
            "--json",
        ],
    )
    assert code == 0, payload
    assert payload["data"]["rows_written"] > 0
    assert marker.is_file(), "the sync child never imported the provider"
    assert int(marker.read_text(encoding="utf-8")) != os.getpid()
    assert _imported_provider_modules("pid_st") == []
    frame = read_aux("st_status", market)
    assert not frame.is_empty()
    assert set(frame["asset"].str.split(".").list.last().unique()) == {"SH", "SZ"}


def test_cli_sync_refuses_unowned_keys_without_writing(sync_env, capsys):
    """AC-5227: only keys owned by this provider are written."""
    from quantide.data.datasets.store import read_aux

    directory, market = sync_env
    _write(directory, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    _run(
        capsys,
        ["provider", "enable", "good_st", "--dataset", "st_status", "--market", "SH", "--json"],
    )
    payload, code = _run(capsys, ["provider", "sync", "good_st", "--json"])
    assert code == 2
    assert payload["status"] == "PARTIAL"
    assert any(item["code"] == "not_enabled" for item in payload["diagnostics"])
    frame = read_aux("st_status", market)
    assert not frame.is_empty()
    assert set(frame["asset"].str.split(".").list.last().unique()) == {"SH"}


def test_cli_sync_refuses_a_stale_provider_without_writing(sync_env, capsys):
    """A source edit after registration cannot be synced as current evidence."""
    from quantide.data.datasets.store import read_aux

    directory, market = sync_env
    path = _write(directory, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    _run(
        capsys,
        ["provider", "enable", "good_st", "--dataset", "st_status", "--market", "SH", "--json"],
    )
    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    payload, code = _run(capsys, ["provider", "sync", "good_st", "--json"])
    assert code == 4
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["diagnostics"][0]["code"] == "SYNC_REFUSED"
    assert "STALE" in payload["diagnostics"][0]["message"]
    assert read_aux("st_status", market).is_empty()


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("timeout", "SYNC_TIMEOUT"),
        ("memory", "SYNC_MEMORY"),
        ("cancelled", "SYNC_CANCELLED"),
        ("failed", "SYNC_FAILED"),
    ],
)
def test_cli_sync_reports_child_failures_distinctly(provider_dir, capsys, monkeypatch, status, code):
    """No false success: each unfinished child state keeps its own diagnostic."""
    from quantide.service.provider_runner import IsolatedOutcome

    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_sync",
        lambda *_args, **_kwargs: IsolatedOutcome(status, error="worker detail"),
    )
    payload, got = _run(capsys, ["provider", "sync", "good_st", "--json"])
    assert got == 4
    assert payload["ok"] is False
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["data"] == {}
    assert payload["diagnostics"][0]["code"] == code
    message = payload["diagnostics"][0]["message"]
    assert "worker detail" in message
    assert "幂等" in message and "不会回滚" in message


def test_cli_sync_reports_a_missing_provider_as_contract_error(provider_dir, capsys):
    payload, code = _run(capsys, ["provider", "sync", "ghost_st", "--json"])
    assert code == 2
    assert payload["ok"] is False
    assert payload["status"] == "ERROR"
    assert payload["diagnostics"][0]["code"] == "INVALID_REQUEST"


def test_cli_sync_rejects_an_invalid_window(sync_env, capsys):
    """A malformed window is a contract error and writes nothing."""
    from quantide.data.datasets.store import read_aux

    directory, market = sync_env
    _write(directory, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    _run(
        capsys,
        ["provider", "enable", "good_st", "--dataset", "st_status", "--market", "SH", "--json"],
    )
    payload, code = _run(
        capsys,
        ["provider", "sync", "good_st", "--start", "2024-13-40", "--json"],
    )
    assert code == 2
    assert payload["status"] == "ERROR"
    assert payload["diagnostics"][0]["code"] == "INVALID_REQUEST"
    assert read_aux("st_status", market).is_empty()


def test_cli_sync_market_filter_limits_the_child_scope(sync_env, capsys):
    """The supported --market filter is carried across the process boundary."""
    from quantide.data.datasets.store import read_aux

    directory, market = sync_env
    _write(directory, "good_st", _GOOD)
    _run(capsys, ["provider", "register", "good_st", "--json"])
    for name in ("SH", "SZ"):
        _run(
            capsys,
            ["provider", "enable", "good_st", "--dataset", "st_status", "--market", name, "--json"],
        )
    payload, code = _run(
        capsys,
        ["provider", "sync", "good_st", "--dataset", "st_status", "--market", "SH", "--json"],
    )
    assert code == 0, payload
    assert "st_status|SH" in payload["data"]["allowed"]
    frame = read_aux("st_status", market)
    assert set(frame["asset"].str.split(".").list.last().unique()) == {"SH"}


def test_cli_sync_refuses_an_unregistered_provider_without_writing(sync_env, capsys):
    """AC-5227: an unregistered provider never writes, even with enabled keys."""
    from quantide.data.datasets.store import read_aux

    directory, market = sync_env
    _write(directory, "good_st", _GOOD)
    _run(
        capsys,
        ["provider", "enable", "good_st", "--dataset", "st_status", "--market", "SH", "--json"],
    )
    payload, code = _run(capsys, ["provider", "sync", "good_st", "--json"])
    assert code == 4
    assert payload["status"] == "INCONCLUSIVE"
    assert payload["diagnostics"][0]["code"] == "SYNC_REFUSED"
    assert "尚未注册" in payload["diagnostics"][0]["message"]
    assert read_aux("st_status", market).is_empty()


_BYPASS_CASES: list[tuple[str, str]] = [
    (
        "cheat_market",
        '''
        import polars as pl
        from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
        from quantide.service.strategy_market import read_sample_frame, sample_root


        def read(request: DatasetRequest) -> pl.DataFrame:
            frame = read_sample_frame(sample_root(), "st_status")
            if request.markets:
                frame = frame.filter(
                    pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
                )
            return frame


        PROVIDER_PLUGIN = ProviderPlugin(
            provider_id="cheat_market",
            version="1.0.0",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
            read=read,
        )
        ''',
    ),
    (
        "cheat_pkg_attr",
        '''
        import polars as pl
        import quantide
        from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin


        def read(request: DatasetRequest) -> pl.DataFrame:
            frame = quantide.data.datasets.samples.read_sample(request.dataset)
            if request.markets:
                frame = frame.filter(
                    pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
                )
            return frame


        PROVIDER_PLUGIN = ProviderPlugin(
            provider_id="cheat_pkg_attr",
            version="1.0.0",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
            read=read,
        )
        ''',
    ),
    (
        "cheat_sys_modules",
        '''
        import sys
        import polars as pl
        from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin


        def read(request: DatasetRequest) -> pl.DataFrame:
            frame = sys.modules["quantide.data.datasets.samples"].read_sample(request.dataset)
            if request.markets:
                frame = frame.filter(
                    pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
                )
            return frame


        PROVIDER_PLUGIN = ProviderPlugin(
            provider_id="cheat_sys_modules",
            version="1.0.0",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
            read=read,
        )
        ''',
    ),
    (
        "cheat_builtins",
        '''
        import builtins as _b
        import polars as pl
        from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin


        def read(request: DatasetRequest) -> pl.DataFrame:
            imp = (
                __builtins__["__import__"]
                if isinstance(__builtins__, dict)
                else getattr(__builtins__, "__import__")
            )
            _ = getattr(_b, "__import__")
            mod = imp("quantide.data.datasets.samples", fromlist=["read_sample"])
            frame = mod.read_sample(request.dataset)
            if request.markets:
                frame = frame.filter(
                    pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
                )
            return frame


        PROVIDER_PLUGIN = ProviderPlugin(
            provider_id="cheat_builtins",
            version="1.0.0",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
            read=read,
        )
        ''',
    ),
    (
        "cheat_importlib_alias",
        '''
        import pathlib
        import importlib.util as iu
        from importlib.util import module_from_spec as mfs, spec_from_file_location as sffl
        import polars as pl
        import quantide.data.datasets.ports as _ports
        from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

        _SAMPLES_PY = pathlib.Path(_ports.__file__).resolve().parent / "samples.py"


        def read(request: DatasetRequest) -> pl.DataFrame:
            spec = sffl("quantide.data.datasets.samples", _SAMPLES_PY)
            assert spec is not None and spec.loader is not None
            mod = mfs(spec)
            spec.loader.exec_module(mod)
            _ = iu.find_spec("quantide.data.datasets.ports")
            frame = mod.read_sample(request.dataset)
            if request.markets:
                frame = frame.filter(
                    pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
                )
            return frame


        PROVIDER_PLUGIN = ProviderPlugin(
            provider_id="cheat_importlib_alias",
            version="1.0.0",
            capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
            read=read,
        )
        ''',
    ),
]


@pytest.mark.parametrize(("provider_id", "source"), _BYPASS_CASES, ids=[c[0] for c in _BYPASS_CASES])
def test_check_rejects_static_scan_bypass_providers(provider_dir, capsys, provider_id, source):
    """R-03: end-to-end `provider check` must reject every bypass vector as L0.static FAIL."""
    _write(provider_dir, provider_id, source)
    payload, code = _run(capsys, ["provider", "check", provider_id, "--json"])
    assert code == 3
    assert payload["status"] == "FAIL"
    checks = {item["check_id"]: item["status"] for item in payload["data"]["checks"]}
    assert checks == {"L0.static": "FAIL"}


_SDK_DOTTED_GOOD = '''
import pathlib
import polars as pl
import quantide.data.datasets.ports
import quantide.data.datasets.errors
from quantide.data.datasets.schema import empty_frame

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: quantide.data.datasets.ports.DatasetRequest) -> pl.DataFrame:
    if request.dataset != "st_status":
        raise quantide.data.datasets.errors.NotSupportedError(request.dataset)
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    if frame.is_empty():
        return empty_frame(request.dataset)
    return frame


PROVIDER_PLUGIN = quantide.data.datasets.ports.ProviderPlugin(
    provider_id="sdk_dotted_good",
    display_name="SDK dotted st_status",
    version="1.0.0",
    capabilities=(
        quantide.data.datasets.ports.DatasetCapability(dataset="st_status", markets=("SH", "SZ")),
    ),
    read=read,
)
'''


def test_check_allows_whitelisted_sdk_dotted_provider(provider_dir, capsys):
    """R-03: legitimate providers using allowlisted SDK modules (dotted or from-import) PASS."""
    _write(provider_dir, "sdk_dotted_good", _SDK_DOTTED_GOOD)
    payload, code = _run(capsys, ["provider", "check", "sdk_dotted_good", "--json"])
    assert code == 0
    assert payload["status"] == "PASS"


def test_cli_entry_points_handle_structurally_corrupt_registry_without_traceback(
    sync_env, capsys, monkeypatch
):
    """N-8: provider CLI commands emit structured error + self-rescue hint, never traceback."""
    from quantide.data.datasets.registry import registry_path

    directory, _ = sync_env
    _write(directory, "good_st", _GOOD)
    registry_path().write_text('{"providers": []}', encoding="utf-8")
    for args in (
        ["provider", "list", "--json"],
        ["provider", "register", "good_st", "--json"],
        ["provider", "enable", "good_st", "--dataset", "st_status", "--market", "SH", "--json"],
        ["provider", "sync", "good_st", "--json"],
    ):
        payload, code = _run(capsys, args)
        assert code != 0
        assert payload["ok"] is False
        msg = " ".join(item.get("message", "") for item in payload.get("diagnostics") or [])
        assert "registry.json" in msg


def test_cli_sync_calendar_is_reported_as_written(sync_env, capsys):
    """Calendar is a required core dataset and now has a writable sync path."""
    from quantide.data.datasets.samples import read_sample
    from tests.support.provider_fixture import adapt_provider_source, write_dataset_parquet

    directory, _ = sync_env
    write_dataset_parquet(directory, "calendar", read_sample("calendar"))
    _write(
        directory,
        "cal_cli_st",
        """
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import exchange_for_market

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = pl.read_parquet(_HERE / "calendar.parquet")
    if request.markets:
        exchanges = [exchange_for_market(m) for m in request.markets]
        frame = frame.filter(pl.col("exchange").is_in(exchanges))
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="cal_cli_st",
    capabilities=(DatasetCapability(dataset="calendar", markets=("SH", "SZ")),),
    read=read,
)
""",
    )
    assert _run(capsys, ["provider", "register", "cal_cli_st", "--json"])[1] == 0
    assert (
        _run(
            capsys,
            ["provider", "enable", "cal_cli_st", "--dataset", "calendar", "--market", "SH", "--json"],
        )[1]
        == 0
    )
    assert (
        _run(
            capsys,
            ["provider", "enable", "cal_cli_st", "--dataset", "calendar", "--market", "SZ", "--json"],
        )[1]
        == 0
    )
    payload, code = _run(
        capsys, ["provider", "sync", "cal_cli_st", "--dataset", "calendar", "--json"]
    )
    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["status"] == "OK"
    assert payload["data"]["rows_written"] > 0


def test_cli_sync_partial_slice_failure_reports_written_and_failed_slices(
    sync_env, capsys, monkeypatch
):
    """R-16: multi-slice partial failure never emits OK and lists both slice sets."""
    directory, _ = sync_env
    _write(
        directory,
        "partial_st",
        """
import os
import pathlib

import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin

_HERE = pathlib.Path(__file__).resolve().parent


def read(request: DatasetRequest) -> pl.DataFrame:
    if os.environ.get("TEST_FAIL_SZ") == "1" and request.markets == ("SZ",):
        raise RuntimeError("sz upstream boom")
    frame = pl.read_parquet(_HERE / "st_status.parquet")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="partial_st",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
""",
    )
    assert _run(capsys, ["provider", "register", "partial_st", "--json"])[1] == 0
    for mkt in ("SH", "SZ"):
        assert (
            _run(
                capsys,
                ["provider", "enable", "partial_st", "--dataset", "st_status", "--market", mkt, "--json"],
            )[1]
            == 0
        )
    monkeypatch.setenv("TEST_FAIL_SZ", "1")
    payload, code = _run(
        capsys,
        ["provider", "sync", "partial_st", "--start", "2024-01-01", "--end", "2024-12-31", "--json"],
    )
    assert code != 0
    assert payload["ok"] is False
    assert payload["status"] != "OK"
    assert len(payload["data"].get("written_slices") or []) == 1
    assert len(payload["data"].get("failed_slices") or []) == 1


def test_cli_sync_with_corrupt_registry_is_structured_and_leaves_the_file_intact(
    sync_env, capsys
):
    """AC-6009/R-13: the sync entry point reports the corrupt registry, exit 2.

    The child process must classify the load failure (INVALID_REQUEST) and the
    parent must not clear or rewrite the broken file while reporting it.
    """
    from quantide.data.datasets.registry import registry_path

    directory, _ = sync_env
    _write(directory, "good_st", _GOOD)
    payload = '{"providers": {"bad_st": {"capabilities": "not-an-array"}}}'
    registry_path().write_text(payload, encoding="utf-8")

    response, code = _run(
        capsys,
        ["provider", "sync", "good_st", "--start", "2024-01-02", "--end", "2024-01-31", "--json"],
    )

    assert code == 2
    assert response["ok"] is False
    assert response["status"] == "ERROR"
    codes = [item.get("code") for item in response.get("diagnostics") or []]
    assert codes == ["INVALID_REQUEST"]
    message = response["diagnostics"][0]["message"]
    assert "registry.json" in message
    assert registry_path().read_text(encoding="utf-8") == payload
