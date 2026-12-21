"""The web data-source page discovers providers without importing them.

A provider that records ``os.getpid()`` at import proves where discovery ran;
the long-lived web process must never be that process. The same page must still
render when a provider file raises, and enable/replace must share the CLI's
registry gate.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

import polars as pl
import pytest

from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.registry import load_registry, record_check, source_hash_for
from quantide.data.datasets.samples import SAMPLE_VERSION
from quantide.data.datasets.schema import schema_for
from quantide.service.cli_exit import EXIT_OK
from quantide.service.provider_service import check_provider

pytestmark = [pytest.mark.e2e]

_PARQUET_FILES = {
    "calendar": "calendar.parquet",
    "security_list": "security_list.parquet",
    "bars:1d": "bars_1d.parquet",
    "adj_factor": "adj_factor.parquet",
    "limit_price": "limit_price.parquet",
    "st_status": "st_status.parquet",
}

_PROVIDER = '''
import datetime as dt
import os
from pathlib import Path

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame

_HERE = Path(__file__).resolve().parent
_EXCHANGES = {{"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}}
Path({marker!r}).write_text(str(os.getpid()))


def _filter(frame: pl.DataFrame, request: DatasetRequest) -> pl.DataFrame:
    if frame.is_empty():
        return frame
    if request.markets:
        if "exchange" in frame.columns and "asset" not in frame.columns:
            wanted = [_EXCHANGES.get(m.upper(), m.upper()) for m in request.markets]
            frame = frame.filter(pl.col("exchange").is_in(wanted))
        elif "asset" in frame.columns:
            wanted = [m.upper() for m in request.markets]
            frame = frame.filter(pl.col("asset").str.split(".").list.last().is_in(wanted))
    if request.assets and "asset" in frame.columns:
        frame = frame.filter(pl.col("asset").is_in(list(request.assets)))
    if request.start and "date" in frame.columns:
        start = dt.date.fromisoformat(str(request.start)[:10])
        frame = frame.filter(pl.col("date").cast(pl.Date) >= start)
    if request.end and "date" in frame.columns:
        end = dt.date.fromisoformat(str(request.end)[:10])
        frame = frame.filter(pl.col("date").cast(pl.Date) <= end)
    return frame


class _IsolatedProvider:
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter(pl.read_parquet(_HERE / "calendar.parquet"), request)

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter(pl.read_parquet(_HERE / "security_list.parquet"), request)

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter(pl.read_parquet(_HERE / "bars_1d.parquet"), request)

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter(pl.read_parquet(_HERE / "adj_factor.parquet"), request)

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter(pl.read_parquet(_HERE / "limit_price.parquet"), request)

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        return _filter(pl.read_parquet(_HERE / "st_status.parquet"), request)


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id={provider_id!r},
    display_name={provider_id!r},
    version="1.0.0",
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH",)),
        DatasetCapability(dataset="security_list", markets=("SH",)),
        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH",)),
        DatasetCapability(dataset="limit_price", markets=("SH",)),
        DatasetCapability(dataset="st_status", markets=("SH",)),
    ),
    provider=_IsolatedProvider(),
    unavailable_reasons={{"bars:30m": "no 30m bars in fixture"}},
)
'''


def _capabilities() -> tuple[DatasetCapability, ...]:
    return (
        DatasetCapability(dataset="calendar", markets=("SH",)),
        DatasetCapability(dataset="security_list", markets=("SH",)),
        DatasetCapability(dataset="bars:1d", markets=("SH",), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH",)),
        DatasetCapability(dataset="limit_price", markets=("SH",)),
        DatasetCapability(dataset="st_status", markets=("SH",)),
    )


def _write_provider(directory: Path, provider_id: str) -> tuple[Path, Path]:
    marker = directory / f"{provider_id}.pid"
    path = directory / f"{provider_id}.py"
    path.write_text(
        _PROVIDER.format(marker=str(marker), provider_id=provider_id), encoding="utf-8"
    )
    _seed_parquets(directory)
    return path, marker


def _seed_parquets(directory: Path) -> None:
    """Seed the six sample frames beside the provider (R-03 forbids the sample API)."""
    from quantide.data.datasets.samples import read_sample

    directory.mkdir(parents=True, exist_ok=True)
    for dataset, filename in _PARQUET_FILES.items():
        frame = read_sample(dataset)  # type: ignore[arg-type]
        if dataset == "bars:1d" and "sec_type" in frame.columns:
            frame = frame.filter(pl.col("sec_type") == "stock")
        columns = list(schema_for(dataset).columns)  # type: ignore[arg-type]
        frame.select(columns).write_parquet(directory / filename)


def _record_pass(provider_id: str, path: Path, *, sample_digest: str | None = None) -> None:
    from quantide.data.datasets.samples import load_manifest
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    capabilities = _capabilities()
    source_hash = source_hash_for(path)
    digest = load_manifest().sample_digest if sample_digest is None else sample_digest
    record_check(
        provider_id=provider_id,
        version="1.0.0",
        source_hash=source_hash,
        sample_version=SAMPLE_VERSION,
        sample_digest=digest,
        checker_version=CHECKER_VERSION,
        fingerprint=provider_fingerprint(
            source_hash=source_hash,
            capabilities=capabilities,
            sample_version=SAMPLE_VERSION,
            sample_digest=digest,
            checker_version=CHECKER_VERSION,
        ),
        status="PASS",
        capabilities=capabilities,
        now=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )


def _imported_modules(provider_id: str) -> list[str]:
    return [name for name in sys.modules if f"quantide_provider_{provider_id}_" in name]


def test_page_discovers_in_a_child_and_shows_real_states(paper_session) -> None:
    client = paper_session.client
    provider_dir = paper_session.app_config_dir / "providers"
    provider_dir.mkdir(parents=True)
    passed_path, passed_marker = _write_provider(provider_dir, "pass_st")
    stale_path, stale_marker = _write_provider(provider_dir, "stale_st")
    _unverified_path, unverified_marker = _write_provider(provider_dir, "unverified_st")
    (provider_dir / "broken_st.py").write_text(
        "raise RuntimeError('boom at import')\n", encoding="utf-8"
    )
    _record_pass("pass_st", passed_path)
    _record_pass("stale_st", stale_path)
    stale_path.write_text(
        stale_path.read_text(encoding="utf-8") + "\n# edited after check\n",
        encoding="utf-8",
    )

    page = client.get("/system/datasource/")
    assert page.status_code == 200
    text = page.text
    assert 'data-provider-status="PASS"' in text
    assert 'data-provider-status="STALE"' in text
    assert 'data-provider-status="UNVERIFIED"' in text
    assert "pass_st" in text and "stale_st" in text and "unverified_st" in text
    # A broken module becomes a skip diagnostic; it never breaks the page.
    assert "broken_st.py" in text
    assert "boom at import" in text

    parent = os.getpid()
    for provider_id, marker in (
        ("pass_st", passed_marker),
        ("stale_st", stale_marker),
        ("unverified_st", unverified_marker),
    ):
        assert marker.is_file(), f"{provider_id} was never imported anywhere"
        assert int(marker.read_text(encoding="utf-8")) != parent
        assert _imported_modules(provider_id) == []

    # The web-facing payload is plain metadata, not the provider object.
    from quantide.service.provider_service import list_providers_isolated

    listing = list_providers_isolated()
    assert listing["providers"]
    assert all("read" not in item for item in listing["providers"])
    assert all(not callable(value) for item in listing["providers"] for value in item.values())


def test_web_page_marks_a_same_version_digest_change_stale(paper_session) -> None:
    """The sample version is unchanged; only the verified content digest moved."""
    client = paper_session.client
    provider_dir = paper_session.app_config_dir / "providers"
    provider_dir.mkdir(parents=True)
    path, _marker = _write_provider(provider_dir, "digest_st")
    _record_pass("digest_st", path, sample_digest="digest-before-the-edit")

    page = client.get("/system/datasource/")
    assert page.status_code == 200
    assert 'data-provider-status="STALE"' in page.text
    assert "data-provider-stale-reason" in page.text
    assert "摘要" in page.text

    response = client.post(
        "/system/datasource/provider/enable",
        data={"provider_id": "digest_st", "dataset": "st_status", "market": "SH"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "启用失败" in response.text
    assert load_registry().enabled == {}


def test_enable_and_replace_share_the_cli_registry(paper_session) -> None:
    from quantide.cli import main

    client = paper_session.client
    provider_dir = paper_session.app_config_dir / "providers"
    provider_dir.mkdir(parents=True)
    first_path, _ = _write_provider(provider_dir, "first_st")
    second_path, _ = _write_provider(provider_dir, "second_st")
    _write_provider(provider_dir, "unverified_st")
    stale_path, _ = _write_provider(provider_dir, "stale_st")
    _record_pass("first_st", first_path)
    _record_pass("second_st", second_path)
    _record_pass("stale_st", stale_path)
    stale_path.write_text(
        stale_path.read_text(encoding="utf-8") + "\n# edited after check\n",
        encoding="utf-8",
    )

    first = client.post(
        "/system/datasource/provider/enable",
        data={"provider_id": "first_st", "dataset": "st_status", "market": "SH"},
        follow_redirects=True,
    )
    assert first.status_code == 200
    assert load_registry().enabled["st_status|SH|-"] == "first_st"

    code = main(
        [
            "provider",
            "enable",
            "second_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ]
    )
    assert code == EXIT_OK
    state = load_registry()
    assert state.enabled["st_status|SH|-"] == "second_st"
    assert any(
        item.get("previous") == "first_st" and item.get("replaced_by") == "second_st"
        for item in state.enable_history
    )

    unverified = client.post(
        "/system/datasource/provider/enable",
        data={"provider_id": "unverified_st", "dataset": "st_status", "market": "SH"},
        follow_redirects=True,
    )
    assert "启用失败" in unverified.text
    assert load_registry().enabled["st_status|SH|-"] == "second_st"

    stale = client.post(
        "/system/datasource/provider/enable",
        data={"provider_id": "stale_st", "dataset": "st_status", "market": "SH"},
        follow_redirects=True,
    )
    assert "已过期" in stale.text
    assert load_registry().enabled["st_status|SH|-"] == "second_st"

    # The CLI applies the same current-PASS gate and leaves the registry alone.
    stale_cli = main(
        [
            "provider",
            "enable",
            "stale_st",
            "--dataset",
            "st_status",
            "--market",
            "SH",
            "--json",
        ]
    )
    assert stale_cli != EXIT_OK
    assert load_registry().enabled["st_status|SH|-"] == "second_st"


def test_isolated_check_does_not_import_in_the_parent(paper_session) -> None:
    provider_dir = paper_session.app_config_dir / "providers"
    provider_dir.mkdir(parents=True, exist_ok=True)
    _path, marker = _write_provider(provider_dir, "pause_st")

    outcome = check_provider("pause_st", isolated=True)
    assert outcome.status.value == "PASS"
    assert int(marker.read_text(encoding="utf-8")) != os.getpid()
    assert _imported_modules("pause_st") == []


def test_discovery_child_failure_is_a_diagnostic(tmp_path, monkeypatch) -> None:
    """A child that dies or exceeds its budget never becomes an empty PASS."""
    from quantide.service import provider_service
    from quantide.service.provider_runner import IsolatedOutcome

    provider_dir = tmp_path / "providers"
    provider_dir.mkdir()
    _write_provider(provider_dir, "hanging_st")

    def fake_discovery(directory, **_kwargs):
        return IsolatedOutcome("timeout", error="provider discovery exceeded its time budget")

    monkeypatch.setattr(
        "quantide.service.provider_runner.run_provider_discovery", fake_discovery
    )
    listing = provider_service.list_providers_isolated(provider_dir)
    assert listing["providers"] == []
    assert listing["skipped"][0]["reason"] == "DiscoveryFailed"
    assert "timeout" in listing["skipped"][0]["detail"]
