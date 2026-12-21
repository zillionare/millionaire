"""Offline end-to-end closed loops for v0.6-006 provider and quote workshops.

These release-gate tests exercise both full user journeys without external
network access (``OpenAIStub`` on loopback, mocked ``quote_transport._get``,
and local sample parquets beside the generated provider):

1. Reference GitHub repo -> URL confirmation -> same-repo directory/raw reads
   (with cross-repo rejection) -> ``write_quote_plan`` -> final-step
   ``check_quote_schema`` PASS -> guaranteed plain-text summary turn.
2. Historical 7-method provider missing env secret -> ``awaiting_input`` with
   prefill link -> Web secret save (``0o600``, masked HTML, minimal env) ->
   13-stock wind tunnel PASS (2.5x cumulative ``adj_factor``) -> register ->
   preview (factor-only, skips delisted) -> atomic switch (rebases in-market
   ``adjust``, preserves existing 30m owners) -> 12-column daily wide-table
   sync read back via ``DailyBars`` with zero joins.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import polars as pl
import pytest

from quantide.data.datasets.provider_secrets import load_secrets, save_secret, secrets_path
from quantide.data.datasets.registry import load_registry, save_registry
from quantide.data.datasets.samples import read_sample
from quantide.data.datasets.schema import DAILY_STORAGE_SCHEMA, REQUIRED_DATASETS, schema_for
from quantide.data.datasets.store import (
    daily_bars_root,
    read_daily_bars,
    write_daily_bars,
    write_security_list,
)
from quantide.data.models.daily_bars import DailyBars
from quantide.service import ai_quote_tools
from quantide.service.ai_studio_store import (
    get_session,
    latest_assistant_cards,
    list_messages,
    list_sessions,
)
from quantide.service.provider_switch import connect_provider, preview_provider
from quantide.service.provider_sync import sync_provider_isolated
from tests.e2e.support.openai_stub import OpenAIStub, _assistant
from tests.e2e.support.system_settings_session import system_settings_e2e_session

pytestmark = [pytest.mark.e2e, pytest.mark.release_gate]

_PARQUET_FILES = {
    "calendar": "calendar.parquet",
    "security_list": "security_list.parquet",
    "bars:1d": "bars_1d.parquet",
    "adj_factor": "adj_factor.parquet",
    "limit_price": "limit_price.parquet",
}


def _wait_until(predicate: Any, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out waiting for AI studio round")


def _save_ai_config(
    session: Any,
    base_url: str,
    api_key: str,
    *,
    max_tool_steps: int = 12,
    max_repair_rounds: int = 3,
) -> None:
    response = session.client.post(
        "/system/ai/save",
        data={
            "provider_preset": "custom",
            "base_url": base_url,
            "model": "mock-model",
            "api_key": api_key,
            "timeout_seconds": "5",
            "max_repair_rounds": str(max_repair_rounds),
            "max_tool_steps": str(max_tool_steps),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def _latest_session_id(artifact_kind: str) -> str:
    matches = [row for row in list_sessions() if row["artifact_kind"] == artifact_kind]
    assert matches, f"no session created for kind={artifact_kind}"
    return str(matches[0]["session_id"])


def _seed_required_parquets(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for dataset, filename in _PARQUET_FILES.items():
        frame = read_sample(dataset)  # type: ignore[arg-type]
        if dataset == "bars:1d" and "sec_type" in frame.columns:
            frame = frame.filter(pl.col("sec_type") == "stock")
        columns = list(schema_for(dataset).columns)  # type: ignore[arg-type]
        frame.select(columns).write_parquet(directory / filename)


@pytest.mark.timeout(300)
def test_e2e_reference_repo_to_realtime_wire_plan_and_summary_turn() -> None:
    """Reference repo URL -> confirm -> same-repo reads -> final-step PASS -> summary turn."""
    repo_url = "https://github.com/example-org/ref-quote-sdk"
    contents_url = "https://api.github.com/repos/example-org/ref-quote-sdk/contents/src"
    raw_url = "https://raw.githubusercontent.com/example-org/ref-quote-sdk/main/src/client.py"
    cross_repo_url = "https://github.com/other-org/secret"

    wire_plan = {
        "source": "wire",
        "endpoint": "https://qt.gtimg.cn/q=",
        "encoding": "gb18030",
        "separator": "~",
        "prefix": "v_",
        "rows_key": "",
        "symbol_style": "prefix",
        "volume": "lots",
        "amount": "wan",
        "fields": {
            "asset": "@",
            "ts": "12",
            "open": "5",
            "high": "6",
            "low": "7",
            "price": "3",
            "prev_close": "4",
            "volume": "8",
            "amount": "9",
            "up_limit": "10",
            "down_limit": "11",
        },
        "sample": (
            'v_sh600000="1~浦发银行~600000~10.50~10.00~10.10~10.80~9.90'
            '~1000~105.0~11.00~9.00~20260601103000";'
        ),
    }

    summary_text = "已完成参考仓库分析并生成离线通过的实时行情方案，尚未启用，请安排一日观察。"
    responses = [
        _assistant(calls=[("read_user_source_url", {"url": repo_url})]),
        _assistant(calls=[("read_user_source_url", {"url": contents_url})]),
        _assistant(calls=[("read_user_source_url", {"url": raw_url})]),
        _assistant(calls=[("read_user_source_url", {"url": cross_repo_url})]),
        _assistant(
            calls=[
                (
                    "write_quote_plan",
                    {"plan": json.dumps(wire_plan, ensure_ascii=False)},
                )
            ]
        ),
        _assistant(calls=[("check_quote_schema", {})]),
        _assistant(content=summary_text),
    ]

    fetched: list[tuple[str, str]] = []

    def fake_get(host: str, path: str) -> bytes:
        fetched.append((host, path))
        if host == "github.com" and path == "/example-org/ref-quote-sdk":
            html = (
                "<!doctype html><html><body><main>"
                "<h1>ref-quote-sdk</h1>"
                "<h2>Reference client wrapping public HTTP quote feeds for A-share tickers.</h2>"
                "<pre>Source code lives under src/client.py and uses endpoint https://qt.gtimg.cn/q= "
                "with gb18030 text records separated by tilde and prefixed by v_.</pre>"
                "</main></body></html>"
            )
            return html.encode("utf-8")
        if host == "api.github.com" and path == "/repos/example-org/ref-quote-sdk/contents/src":
            return json.dumps(
                [
                    {
                        "name": "client.py",
                        "path": "src/client.py",
                        "type": "file",
                        "download_url": raw_url,
                        "description": "Public quote HTTP wire client implementation.",
                    }
                ]
            ).encode("utf-8")
        if (
            host == "raw.githubusercontent.com"
            and path == "/example-org/ref-quote-sdk/main/src/client.py"
        ):
            return (
                "# Reference implementation for A-share realtime snapshot quotes.\n"
                "ENDPOINT = 'https://qt.gtimg.cn/q='\n"
                "ENCODING = 'gb18030'\n"
                "SEPARATOR = '~'\n"
                "PREFIX = 'v_'\n"
                "# Fields: 3=price, 4=prev_close, 5=open, 6=high, 7=low, 8=volume(lots), "
                "9=amount(wan), 10=up_limit, 11=down_limit, 12=ts\n"
            ).encode("utf-8")
        raise AssertionError(f"unexpected external fetch: {host}{path}")

    with (
        patch("quantide.providers.quote_transport._get", side_effect=fake_get),
        patch(
            "quantide.service.source_references.validate_public_url",
            side_effect=lambda url: url,
        ),
        OpenAIStub(responses) as server,
        system_settings_e2e_session() as session,
    ):
        # Tight budget: 6 tool calls exactly exhaust max_tool_steps on check_quote_schema.
        _save_ai_config(session, server.base_url, server.api_key, max_tool_steps=6)
        created = session.client.get("/factors/studio/?kind=quote_provider")
        assert created.status_code == 200
        session_id = _latest_session_id("quote_provider")

        posted = session.client.post(
            f"/factors/studio/sessions/{session_id}/messages",
            data={"message": f"参考这个开源行情仓库接入实时行情：{repo_url}"},
            follow_redirects=False,
        )
        assert posted.status_code == 303
        assert not fetched, "URL must not be fetched before user confirmation"

        approved = session.client.post(
            f"/factors/studio/sessions/{session_id}/url-confirm/approve",
            follow_redirects=False,
        )
        assert approved.status_code == 303
        _wait_until(lambda: (get_session(session_id) or {}).get("status") in {"completed", "failed"})

        final_session = get_session(session_id)
        assert final_session is not None
        assert final_session["status"] == "completed", list_messages(session_id)

        # Cross-repo URL must never reach the transport layer.
        assert fetched == [
            ("github.com", "/example-org/ref-quote-sdk"),
            ("api.github.com", "/repos/example-org/ref-quote-sdk/contents/src"),
            ("raw.githubusercontent.com", "/example-org/ref-quote-sdk/main/src/client.py"),
        ]

        # The guaranteed plain-text summary turn must have executed after step 6 PASS.
        assistant_messages = [
            str(msg.get("content") or "")
            for msg in list_messages(session_id)
            if msg.get("role") == "assistant"
        ]
        assert any(summary_text in content for content in assistant_messages)

        cards = latest_assistant_cards(session_id)
        assert any(
            card.get("stage") == "wind_tunnel" and card.get("status") == "passed"
            for card in cards
        )

        # Draft JSON and .schema.json must be written without auto-enabling.
        drafts_dir = ai_quote_tools.draft_root()
        schema_files = list(drafts_dir.glob("*.schema.json"))
        assert len(schema_files) == 1
        draft_file = schema_files[0].with_suffix("").with_suffix(".json")
        assert draft_file.is_file()
        assert json.loads(draft_file.read_text(encoding="utf-8"))["source"] == "wire"
        assert load_registry().enabled == {}


_HIST_PLUGIN_TEMPLATE = """
import datetime as dt
import json
import os
import pathlib

import polars as pl

from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, ProviderPlugin
from quantide.data.datasets.schema import empty_frame

_HERE = pathlib.Path(__file__).resolve().parent
_CALL_LOG = pathlib.Path({call_log!r})
_EXCHANGES = {{"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}}


def _log(method: str, request: DatasetRequest) -> None:
    entry = {{
        "method": method,
        "dataset": request.dataset,
        "markets": list(request.markets),
        "assets": list(request.assets),
        "start": request.start,
        "end": request.end,
        "has_e2e_key": os.environ.get("E2E_CUSTOM_KEY") == {secret_value!r},
        "has_unrelated_key": "UNRELATED_E2E_SECRET" in os.environ,
    }}
    with _CALL_LOG.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\\n")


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


class _HistE2EProvider:
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_calendar", request)
        return _filter(pl.read_parquet(_HERE / "calendar.parquet"), request)

    def read_security_list(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_security_list", request)
        return _filter(pl.read_parquet(_HERE / "security_list.parquet"), request)

    def read_bars_1d(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_bars_1d", request)
        return _filter(pl.read_parquet(_HERE / "bars_1d.parquet"), request)

    def read_adj_factor(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_adj_factor", request)
        frame = _filter(pl.read_parquet(_HERE / "adj_factor.parquet"), request)
        return frame.with_columns((pl.col("adjust") * 2.5).alias("adjust"))

    def read_limit_price(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_limit_price", request)
        return _filter(pl.read_parquet(_HERE / "limit_price.parquet"), request)

    def read_bars_30m(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_bars_30m", request)
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest) -> pl.DataFrame:
        _log("read_st_status", request)
        return empty_frame("st_status")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="hist_e2e",
    display_name="Historical E2E Provider",
    version="1.0.0",
    env_requirements=("E2E_CUSTOM_KEY",),
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH", "SZ")),
        DatasetCapability(dataset="limit_price", markets=("SH", "SZ")),
    ),
    provider=_HistE2EProvider(),
    unavailable_reasons={{
        "bars:30m": "source has no 30m bars",
        "st_status": "source has no PIT ST status",
    }},
)
"""


def _read_call_log(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _seed_existing_local_state(
    market_home: Path,
) -> tuple[list[str], str, dt.date, dict[str, float]]:
    """Seed local 12-col daily bars (2 active + 1 delisted) and stock_list.parquet."""
    shutil.rmtree(daily_bars_root(market_home), ignore_errors=True)
    stock_list_path = market_home / "data" / "stock_list.parquet"
    stock_list_path.unlink(missing_ok=True)

    adj_sample = read_sample("adj_factor")
    bars_sample = read_sample("bars:1d")
    last_day = max(adj_sample["date"].to_list())
    day_adj = adj_sample.filter(pl.col("date") == last_day)
    sz_asset = str(day_adj.filter(pl.col("asset").str.ends_with(".SZ"))["asset"][0])
    sh_asset = str(day_adj.filter(pl.col("asset").str.ends_with(".SH"))["asset"][0])
    active_assets = [sz_asset, sh_asset]
    delisted_asset = "000040.SZ"
    delist_date = dt.date(2025, 4, 30)

    old_adjust_by_asset: dict[str, float] = {}
    daily_rows: list[dict[str, Any]] = []
    for asset in active_assets:
        adj_val = float(day_adj.filter(pl.col("asset") == asset)["adjust"][0])
        old_adjust_by_asset[asset] = adj_val
        bar_row = bars_sample.filter((pl.col("asset") == asset) & (pl.col("date") == last_day))
        row = bar_row.row(0, named=True)
        daily_rows.append(
            {
                "date": last_day,
                "asset": asset,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "amount": float(row["amount"]),
                "adjust": adj_val,
                "is_st": False,
                "up_limit": float(row["close"]) * 1.1,
                "down_limit": float(row["close"]) * 0.9,
            }
        )
    daily_rows.append(
        {
            "date": dt.date(2025, 4, 29),
            "asset": delisted_asset,
            "open": 5.0,
            "high": 5.2,
            "low": 4.9,
            "close": 5.1,
            "volume": 100.0,
            "amount": 51.0,
            "adjust": 1.25,
            "is_st": False,
            "up_limit": 5.6,
            "down_limit": 4.6,
        }
    )
    write_daily_bars(pl.DataFrame(daily_rows, schema=DAILY_STORAGE_SCHEMA), market_home)

    stock_list = pl.DataFrame(
        [
            {
                "asset": sz_asset,
                "exchange": "SZSE",
                "sec_type": "stock",
                "list_date": dt.date(2010, 1, 1),
                "delist_date": None,
                "list_status": "L",
                "name": "ActiveSZ",
                "pinyin": "ASZ",
            },
            {
                "asset": sh_asset,
                "exchange": "SSE",
                "sec_type": "stock",
                "list_date": dt.date(2010, 1, 1),
                "delist_date": None,
                "list_status": "L",
                "name": "ActiveSH",
                "pinyin": "ASH",
            },
            {
                "asset": delisted_asset,
                "exchange": "SZSE",
                "sec_type": "stock",
                "list_date": dt.date(2000, 1, 1),
                "delist_date": delist_date,
                "list_status": "D",
                "name": "DelistedSZ",
                "pinyin": "DSZ",
            },
        ],
        schema=schema_for("security_list").columns,
    )
    write_security_list(stock_list, market_home)
    return active_assets, delisted_asset, last_day, old_adjust_by_asset


@pytest.mark.timeout(300)
def test_e2e_historical_missing_env_secret_save_wind_tunnel_preview_switch_and_wide_table() -> None:
    """Full historical onboarding: missing_env -> secret save -> wind tunnel -> switch -> sync."""
    secret_value = "e2e-custom-key-val-12345"
    unrelated_value = "unrelated-secret-value-999"

    with system_settings_e2e_session() as session:
        provider_dir = session.app_config_dir / "providers"
        _seed_required_parquets(provider_dir)
        active_assets, delisted_asset, last_day, old_adjust_by_asset = _seed_existing_local_state(
            session.market_home
        )

        # Pre-seed existing 30m slice owners and an unrelated secret.
        state = load_registry()
        state.enabled["bars:30m|SH|30m"] = "existing_30m_owner"
        state.enabled["bars:30m|SZ|30m"] = "existing_30m_owner"
        save_registry(state)
        save_secret("UNRELATED_E2E_SECRET", unrelated_value)

        call_log = session.app_config_dir / "hist_e2e_calls.jsonl"
        plugin_code = _HIST_PLUGIN_TEMPLATE.format(
            call_log=str(call_log),
            secret_value=secret_value,
        )

        responses = [
            # Round 1: write plugin + wind tunnel -> missing_env -> awaiting_input.
            _assistant(
                calls=[("write_provider_plugin", {"provider_id": "hist_e2e", "code": plugin_code})]
            ),
            _assistant(calls=[("run_provider_wind_tunnel", {"provider_id": "hist_e2e"})]),
            # Round 2 (after saving E2E_CUSTOM_KEY): re-run wind tunnel -> register -> summary.
            _assistant(calls=[("run_provider_wind_tunnel", {"provider_id": "hist_e2e"})]),
            _assistant(calls=[("register_provider", {"provider_id": "hist_e2e"})]),
            _assistant(content="数据源已通过 7 接口风洞并完成注册。"),
        ]

        with OpenAIStub(responses) as server:
            _save_ai_config(session, server.base_url, server.api_key)
            created = session.client.get("/factors/studio/?kind=data_provider")
            assert created.status_code == 200
            session_id = _latest_session_id("data_provider")

            # Round 1: missing E2E_CUSTOM_KEY -> awaiting_input (never failed).
            posted = session.client.post(
                f"/factors/studio/sessions/{session_id}/messages",
                data={"message": "接入历史数据源 hist_e2e"},
                follow_redirects=False,
            )
            assert posted.status_code == 303
            _wait_until(
                lambda: (get_session(session_id) or {}).get("status")
                in {"awaiting_input", "completed", "failed"}
            )
            s1 = get_session(session_id)
            assert s1 is not None and s1["status"] == "awaiting_input"
            link = "/system/datasource/?secret_names=E2E_CUSTOM_KEY#provider-secrets"
            cards_r1 = latest_assistant_cards(session_id)
            assert any(link in json.dumps(card, ensure_ascii=False) for card in cards_r1)
            replies_r1 = [
                str(msg.get("content") or "")
                for msg in list_messages(session_id)
                if msg.get("role") == "assistant"
            ]
            assert any(link in text for text in replies_r1)

            # Visit prefill URL and save E2E_CUSTOM_KEY through the real Web routes.
            prefill_page = session.client.get(
                "/system/datasource/?secret_names=E2E_CUSTOM_KEY#provider-secrets"
            )
            assert prefill_page.status_code == 200
            assert 'name="secret_E2E_CUSTOM_KEY"' in prefill_page.text

            saved = session.client.post(
                "/system/datasource/secrets/save",
                data={
                    "prefill_names": "E2E_CUSTOM_KEY",
                    "secret_E2E_CUSTOM_KEY": secret_value,
                },
                follow_redirects=True,
            )
            assert saved.status_code == 200
            assert secret_value not in saved.text
            assert unrelated_value not in saved.text
            assert "E2E_CUSTOM_KEY" in saved.text
            assert "•" in saved.text
            assert load_secrets()["E2E_CUSTOM_KEY"] == secret_value
            if os.name != "nt":
                mode = stat.S_IMODE(secrets_path().stat().st_mode)
                assert mode == 0o600

            # Round 2: continue the same session after saving the credential.
            resumed = session.client.post(
                f"/factors/studio/sessions/{session_id}/messages",
                data={"message": "已保存"},
                follow_redirects=False,
            )
            assert resumed.status_code == 303
            _wait_until(
                lambda: (get_session(session_id) or {}).get("status") in {"completed", "failed"}
            )
            s2 = get_session(session_id)
            assert s2 is not None and s2["status"] == "completed", list_messages(session_id)
            cards_r2 = latest_assistant_cards(session_id)
            assert any(
                card.get("stage") == "wind_tunnel" and card.get("status") == "passed"
                for card in cards_r2
            )
            assert any(
                card.get("stage") == "register" and card.get("registered") is True
                for card in cards_r2
            )

        # Verify least-privilege Secret injection in the wind-tunnel child.
        wt_calls = _read_call_log(call_log)
        assert wt_calls, "plugin was never called in wind tunnel"
        assert all(entry["has_e2e_key"] is True for entry in wt_calls)
        assert all(entry["has_unrelated_key"] is False for entry in wt_calls)

        # Preview: record calls separately to assert factor pre-check only invokes read_adj_factor
        # for in-market stocks, skipping delisted_asset and never pulling full local bars:1d.
        call_log.unlink(missing_ok=True)
        preview = preview_provider("hist_e2e", data_home=session.market_home, use_cache=False)
        assert preview["status"] == "ok", preview
        assert preview["factor"]["ok"] is True, preview["factor"]
        factor_requests = preview["factor"]["requests"]
        assert factor_requests
        assert all(req["dataset"] == "adj_factor" for req in factor_requests)
        requested_assets = {asset for req in factor_requests for asset in req["assets"]}
        assert requested_assets == set(active_assets)
        assert delisted_asset not in requested_assets
        preview_calls = _read_call_log(call_log)
        factor_day_calls = [
            entry
            for entry in preview_calls
            if entry["assets"] and set(entry["assets"]) <= set(active_assets)
            and entry["start"] == last_day.isoformat()
            and entry["end"] == last_day.isoformat()
        ]
        assert factor_day_calls
        assert all(entry["method"] == "read_adj_factor" for entry in factor_day_calls)
        assert all(delisted_asset not in entry["assets"] for entry in preview_calls)

        # Atomic switch: rebase local active adjust by 2.5x while preserving OHLCVA and 30m owners.
        before_daily = read_daily_bars(session.market_home)
        switched = connect_provider("hist_e2e", data_home=session.market_home, start_sync=False)
        assert switched["status"] == "succeeded", switched

        after_daily = read_daily_bars(session.market_home)
        for asset in active_assets:
            before_row = before_daily.filter(pl.col("asset") == asset).row(0, named=True)
            after_row = after_daily.filter(pl.col("asset") == asset).row(0, named=True)
            expected_adjust = old_adjust_by_asset[asset] * 2.5
            assert after_row["adjust"] == pytest.approx(expected_adjust, rel=1e-6)
            for col in ("open", "high", "low", "close", "volume", "amount"):
                assert after_row[col] == pytest.approx(before_row[col], rel=1e-9)

        reg = load_registry()
        assert reg.enabled["bars:30m|SH|30m"] == "existing_30m_owner"
        assert reg.enabled["bars:30m|SZ|30m"] == "existing_30m_owner"
        for dataset in REQUIRED_DATASETS:
            interval = "1d" if dataset == "bars:1d" else "-"
            for market in ("SH", "SZ"):
                assert reg.enabled[f"{dataset}|{market}|{interval}"] == "hist_e2e"

        # Daily wide-table sync: every partition has exact 12 columns and DailyBars reads zero-join.
        sync_start = (last_day - dt.timedelta(days=5)).isoformat()
        sync_end = last_day.isoformat()
        synced = sync_provider_isolated(
            "hist_e2e",
            start=sync_start,
            end=sync_end,
            datasets=["bars:1d"],
            data_home=session.market_home,
        )
        assert synced.ok, synced.error
        partition_files = sorted(daily_bars_root(session.market_home).rglob("*.parquet"))
        assert partition_files
        expected_cols = list(DAILY_STORAGE_SCHEMA)
        for part in partition_files:
            assert pl.read_parquet_schema(part).names() == expected_cols

        # Calendar file needed by DailyBars.connect (write minimal calendar under data_home).
        cal_path = session.market_home / "data" / "calendar.parquet"
        cal_path.parent.mkdir(parents=True, exist_ok=True)
        read_sample("calendar").select(list(schema_for("calendar").columns)).write_parquet(
            cal_path
        )
        reader = DailyBars()
        reader._initialized = False
        reader.connect(
            daily_bars_root(session.market_home),
            cal_path,
            fetch_missing=False,
        )
        loaded = reader.get_bars_in_range(
            start=dt.date.fromisoformat(sync_start),
            end=dt.date.fromisoformat(sync_end),
            adjust=None,
        )
        assert loaded is not None
        assert list(loaded.columns) == expected_cols
        # Newly synced rows (outside the pre-seeded day) must keep is_st=NULL and real adjust.
        new_rows = loaded.filter(pl.col("date") < last_day)
        assert new_rows.height > 0
        assert new_rows["is_st"].null_count() == new_rows.height
        non_null_adj = new_rows.filter(pl.col("asset").is_in(active_assets))["adjust"]
        assert non_null_adj.null_count() == 0
        assert (non_null_adj != 1.0).any()
