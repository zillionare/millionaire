"""Check real sample scope at each ST acquisition boundary."""

from types import SimpleNamespace

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.samples import load_manifest, read_sample
from quantide.data.datasets.scope import requests_for, scope_payload_rows
from quantide.service import provider_preview, provider_runner, provider_service
from quantide.service.provider_request_plan import _requests_from_scope


@pytest.mark.parametrize("mode", ["isolated_shard", "preview", "direct"])
def test_sparse_st_reads_exact_days_and_preserves_all_rows(tmp_path, mode):
    sample = read_sample("st_status")
    cap = DatasetCapability(dataset="st_status", markets=("SZ",))
    expected = sample.filter(pl.col("asset").str.ends_with(".SZ"))
    calls = []

    def read(request):
        calls.append(request)
        return expected.drop("case", "layer")

    ports = SimpleNamespace(read=read)
    provider = SimpleNamespace(
        ports=lambda: ports,
        provider_id="pit",
        capabilities=(cap,),
        env_requirements=(),
        unavailable_reasons={},
        unavailable_reason=lambda _: None,
    )
    if mode == "isolated_shard":
        payload = {"st_status": scope_payload_rows(sample)}
        (spec,) = _requests_from_scope([cap], payload)
        path = tmp_path / "out.parquet"
        assert provider_runner._write_one_shard(provider, spec, path, payload)["status"] == "ok"
        frame = pl.read_parquet(path)
    elif mode == "preview":
        state = provider_preview._PreviewState(ports)
        state.collect("st_status", cap)
        assert not state.errors
        frame = state.combined()["st_status"]
    else:
        checks, _, _ = provider_service._run_checks(provider, load_manifest())
        assert all(check.status == "PASS" for check in checks)
        assert any(check.sample_size == expected.height for check in checks)
        frame = None

    days = sorted(str(day) for day in expected["date"].unique())
    assert [r.start for r in calls] == [r.end for r in calls] == days
    (full,) = requests_for(cap, {"st_status": sample})
    assert all(r.assets == full.assets and r.markets == ("SZ",) for r in calls)
    if frame is not None:
        assert_frame_equal(frame, expected.drop("case", "layer"), check_row_order=False)


def test_one_failed_snapshot_is_not_inferred_as_non_st():
    def fail(request):
        raise RuntimeError("snapshot missing")

    state = provider_preview._PreviewState(SimpleNamespace(read=fail))
    state.collect("st_status", DatasetCapability(dataset="st_status", markets=("SH",)))
    assert "snapshot missing" in state.errors["st_status"]
    assert not state.frames


def test_empty_st_scope_still_checks_provider():
    from quantide.data.datasets.scope import read_sample_window

    sample = read_sample("st_status")
    cap = DatasetCapability(dataset="st_status", markets=("SZ",))
    (request,) = requests_for(cap, {"st_status": sample})
    with pytest.raises(RuntimeError, match="called"):
        read_sample_window(lambda _: _raise_read_error(), request, sample.clear())


def _raise_read_error():
    raise RuntimeError("called")


@pytest.mark.parametrize("bad", [True, False])
def test_st_partition_concat_preserves_contract_failures(bad):
    from quantide.data.datasets.scope import read_sample_window
    from quantide.data.datasets.validation import validate_frame

    sample = read_sample("st_status")
    cap = DatasetCapability(dataset="st_status", markets=("SZ",))
    (request,) = requests_for(cap, {"st_status": sample})
    expected = sample.filter(pl.col("asset").str.ends_with(".SZ")).drop("case", "layer")

    def read(req):
        if req.start == request.start:
            return expected.clear().with_columns(pl.col("date").cast(pl.String if bad else pl.Null))
        return expected

    frame = read_sample_window(read, request, sample)
    assert bool(validate_frame("st_status", frame)) == bad
    if not bad:
        assert frame.height and frame.schema["date"] == pl.Date


def test_invalid_local_factor_returns_complete_failure(monkeypatch):
    frame = pl.DataFrame({"_invalid": [True]})
    monkeypatch.setattr(provider_preview, "_scope_daily_to_markets", lambda *_: frame)
    provider = SimpleNamespace(capabilities=())
    result = provider_preview._assess_factor(provider, "", frame, None)
    assert not result["ok"] and result["error"]
    assert result["assets"] == result["requests"] == result["errors"] == []
    assert result["rewritten_rows"] == 0
