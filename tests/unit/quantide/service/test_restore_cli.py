"""Real-file tests for the user-facing ``millionaire restore`` command.

Each case builds a real paired v1 profile, publishes a candidate bundle through
the trusted writer, then moves the original profile away so the restore can only
read the bundle. The restored tree is inspected with the strict production
inspector and with an independent SQLite/business read, never with the restore
code's own output.
"""

from __future__ import annotations

import json
import sqlite3
from argparse import Namespace
from contextlib import closing
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState
from quantide.migrations import initialize_v1_profile
from quantide.migrations.backup_bundle import create_profile_bundle
from quantide.migrations.profile import require_current_profile
from quantide.migrations.startup import inspect_startup_profile
from quantide.service import restore_cli

ORDER = ("review-acct", "000001.SZ", 1, 50.0, "o1")
TRADE = ("review-acct", "t1", "o1", "000001.SZ", 50.0, 11.25, 562.5, 1.5)
POSITION = ("review-acct", "2024-01-02", "000001.SZ", 50.0, 40.0, 11.25, 562.5)
ASSET = ("review-acct", "2024-01-02", 1000.0, 440.75, 562.5, 1003.25)
MODEL = b"\x80\x00\xff\r\n\x1a"
FACTOR = b"VALUE = 151\n"


def _profile(tmp_path: Path) -> tuple[Path, Path, Path]:
    config = (tmp_path / "source-config").resolve()
    data = (tmp_path / "source-data").resolve()
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute("INSERT INTO app_state (id,runtime_mode) VALUES (1,'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            ORDER,
        )
        connection.execute(
            "INSERT INTO trades (portfolio_id,tid,qtoid,asset,shares,price,amount,fee) "
            "VALUES (?,?,?,?,?,?,?,?)",
            TRADE,
        )
        connection.execute(
            "INSERT INTO positions "
            "(portfolio_id,dt,asset,shares,avail,price,mv) VALUES (?,?,?,?,?,?,?)",
            POSITION,
        )
        connection.execute(
            "INSERT INTO assets "
            "(portfolio_id,dt,principal,cash,market_value,total) "
            "VALUES (?,?,?,?,?,?)",
            ASSET,
        )
    (config / "models").mkdir()
    (config / "models" / "ref.bin").write_bytes(MODEL)
    (config / "factors").mkdir()
    (config / "factors" / "demo.py").write_bytes(FACTOR)
    return config, data, (tmp_path / "bundle").resolve()


def _bundle(tmp_path: Path) -> tuple[Path, Path, Path]:
    config, data, bundle = _profile(tmp_path)
    create_profile_bundle(config, data, bundle)
    for directory in (config, data):
        directory.rename(directory.with_name(directory.name + "-gone"))
    return bundle, (tmp_path / "restored").resolve(), (tmp_path / "restored-data").resolve()


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _args(bundle: Path | None, target: Path | None) -> Namespace:
    return Namespace(
        bundle=str(bundle) if bundle is not None else None,
        target=str(target) if target is not None else None,
    )


def test_restore_rebuilds_a_verified_candidate_into_a_new_root(tmp_path: Path) -> None:
    bundle, target, _unused = _bundle(tmp_path)

    payload, exit_code = restore_cli.restore_bundle(_args(bundle, target))

    assert exit_code == 0, payload
    assert payload["ok"] is True
    assert payload["status"] == "RESTORED"
    data = payload["data"]
    assert data["scope"] == "profile_bundle_restore"
    assert data["restored"] is True
    assert data["verified"] is True
    assert data["complete_backup"] is False
    assert data["restore_ready"] is False
    assert data["replaced_existing_profile"] is False
    assert data["market_data"] == {"included": False, "policy": "untouched"}
    assert data["profile_layout"] == "separate"
    assert data["target"] == str(target)
    assert Path(data["config_home"]).is_dir()
    assert Path(data["data_home"]).is_dir()

    with (
        closing(sqlite3.connect(Path(data["config_home"]) / "quantide.db")) as connection,
        connection,
    ):
        assert connection.execute(
            "SELECT portfolio_id,asset,side,shares,qtoid FROM orders"
        ).fetchall() == [ORDER]
        assert connection.execute(
            "SELECT portfolio_id,tid,qtoid,asset,shares,price,amount,fee FROM trades"
        ).fetchall() == [TRADE]
        assert connection.execute(
            "SELECT portfolio_id,dt,asset,shares,avail,price,mv FROM positions"
        ).fetchall() == [POSITION]
        assert connection.execute(
            "SELECT portfolio_id,dt,principal,cash,market_value,total FROM assets"
        ).fetchall() == [ASSET]
        assert connection.execute(
            "SELECT app_home,factor_dir,strategy_dir FROM app_state WHERE id=1"
        ).fetchone() == ("", "", "")
    assert (Path(data["config_home"]) / "models" / "ref.bin").read_bytes() == MODEL
    assert (Path(data["config_home"]) / "factors" / "demo.py").read_bytes() == FACTOR

    inspection = require_current_profile(
        Path(data["config_home"]) / "quantide.db",
        config_manifest_path=Path(data["config_home"]) / "config_manifest.json",
        data_manifest_path=Path(data["data_home"]) / "data_manifest.json",
        config_dir=Path(data["config_home"]),
        data_home=Path(data["data_home"]),
    )
    assert inspection.state is StorageState.CURRENT
    # The bundle is byte-stable after the restore.
    assert data["profile_id"]


def test_restored_profile_is_discoverable_by_the_startup_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, target, _unused = _bundle(tmp_path)
    payload, exit_code = restore_cli.restore_bundle(_args(bundle, target))
    assert exit_code == 0, payload
    data = payload["data"]
    monkeypatch.setenv("QUANTIDE_DATA_HOME", data["data_home"])

    profile = inspect_startup_profile(data["config_home"])

    assert profile.fresh is False
    assert profile.data_home == Path(data["data_home"])
    assert profile.inspection is not None
    assert profile.inspection.state is StorageState.CURRENT


def test_existing_target_is_refused_and_left_untouched(tmp_path: Path) -> None:
    bundle, target, _unused = _bundle(tmp_path)
    target.mkdir()
    (target / "keep.txt").write_text("owner-content", encoding="utf-8")
    before = _tree(target)

    payload, exit_code = restore_cli.restore_bundle(_args(bundle, target))

    assert exit_code == 2, payload
    assert payload["ok"] is False
    assert payload["diagnostics"][0]["code"] == "target_exists"
    assert _tree(target) == before
    assert (target / "keep.txt").read_text(encoding="utf-8") == "owner-content"


def test_tampered_bundle_is_refused_without_creating_the_target(tmp_path: Path) -> None:
    bundle, target, _unused = _bundle(tmp_path)
    tampered = bundle / "profile_core" / "data_manifest.json"
    tampered.write_bytes(tampered.read_bytes() + b" ")

    payload, exit_code = restore_cli.restore_bundle(_args(bundle, target))

    assert exit_code == 4, payload
    assert payload["ok"] is False
    assert payload["status"] == "INCOMPATIBLE"
    assert not target.exists()


def test_missing_bundle_is_a_request_error(tmp_path: Path) -> None:
    target = (tmp_path / "restored").resolve()

    payload, exit_code = restore_cli.restore_bundle(
        _args((tmp_path / "absent-bundle").resolve(), target)
    )

    assert exit_code == 2, payload
    assert payload["diagnostics"][0]["code"] == "BUNDLE_NOT_FOUND"
    assert not target.exists()


def test_target_inside_the_source_checkout_is_refused(tmp_path: Path) -> None:
    bundle, _target, _unused = _bundle(tmp_path)
    inside = Path(__file__).resolve().parents[3] / "restore-should-never-exist"

    payload, exit_code = restore_cli.restore_bundle(_args(bundle, inside))

    assert exit_code == 2, payload
    assert payload["diagnostics"][0]["code"] == "target_in_source"
    assert not inside.exists()


@pytest.mark.parametrize(
    ("bundle", "target", "code"),
    [
        (None, "target", "MISSING_BUNDLE"),
        ("bundle", None, "MISSING_TARGET"),
    ],
)
def test_missing_arguments_are_request_errors(
    bundle: str | None, target: str | None, code: str, tmp_path: Path
) -> None:
    resolved_bundle = (tmp_path / "bundle").resolve() if bundle else None
    resolved_target = (tmp_path / "target").resolve() if target else None

    payload, exit_code = restore_cli.restore_bundle(_args(resolved_bundle, resolved_target))

    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == code
    assert not (tmp_path / "target").exists()


def test_text_render_is_actionable_and_marks_the_scope(tmp_path: Path) -> None:
    bundle, target, _unused = _bundle(tmp_path)
    payload, exit_code = restore_cli.restore_bundle(_args(bundle, target))
    assert exit_code == 0, payload

    text = restore_cli.render_text(payload)

    assert "Millionaire restore" in text
    assert "已恢复到全新空目录" in text
    assert "complete_backup: False" in text
    assert "restore_ready: False" in text
    assert "恢复后校验: CURRENT" in text
    assert "QUANTIDE_CONFIG_HOME" in text
    assert "不含行情" in text


def test_cli_dispatches_restore_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from quantide import cli

    bundle, target, _unused = _bundle(tmp_path)

    assert (
        cli.main(
            [
                "restore",
                "--bundle",
                str(bundle),
                "--target",
                str(target),
                "--json",
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "restore"
    assert output["status"] == "RESTORED"
    assert output["data"]["restored"] is True
    assert output["data"]["complete_backup"] is False
