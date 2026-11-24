"""Provider CLI envelopes, exit codes, discovery skips and the register gate."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

import quantide.cli as cli
from quantide.config.paths import set_app_config_dir_override
from quantide.data.datasets import registry as registry_module
from quantide.data.datasets.registry import load_registry
from quantide.data.datasets.samples import SAMPLE_VERSION

_GOOD = """
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.samples import read_sample


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = read_sample("st_status")
    if request.markets:
        frame = frame.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
    return frame


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="good_st",
    display_name="sample st_status",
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
import polars as pl
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.samples import read_sample


def read(request: DatasetRequest) -> pl.DataFrame:
    frame = read_sample("bars:1d")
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
    yield directory
    set_app_config_dir_override(previous)


def _write(directory: Path, name: str, body: str) -> Path:
    path = directory / f"{name}.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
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
