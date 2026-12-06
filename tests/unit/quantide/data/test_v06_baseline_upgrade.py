"""AC-5118 / AC-5109: a frozen v0.6 v1 baseline survives a real successor upgrade.

The committed fixture under ``tests/assets/upgrade/v06_v1_baseline`` is a real,
sanitized, byte-stable paired v1 profile. Every test copies it into ``tmp_path``
first, so the committed bytes are read-only. A test-only ``v1 -> v2`` registry
(non-additive: rename, backfill, type normalization) is registered on the test
side only; the production registry must still expose just the v1 baseline.

After the upgrade the tests read the business facts through the same production
read paths the app uses: the SQLite data layer, the auth repository, the model
store, external factor discovery and the durable strategy report store. Expected
values come from the fixture's own ``expected.json`` oracle, never from the
migration code.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pickle
import shutil
import sqlite3
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState, inspect_database
from quantide.data.sqlite import SQLiteDB
from quantide.factors import plugins
from quantide.migrations import (
    BASELINE_CHECKSUM,
    PRODUCTION_REGISTRY,
    Migration,
    MigrationContext,
    MigrationError,
    MigrationRegistry,
    apply_migrations,
    compute_checksum,
    plan_migrations,
)
from quantide.migrations.profile import inspect_production_profile
from quantide.service.model_store import ModelStore
from quantide.service.strategy_reports import current_badge, load_report
from quantide.service.strategy_wind_tunnel import Status
from quantide.web.auth.database import AuthDatabase
from quantide.web.auth.repository import UserRepository

FIXTURE = Path(__file__).resolve().parents[3] / "assets" / "upgrade" / "v06_v1_baseline"
V2_NAME = "v2_normalize_review_ledger"
V2_CHECKSUM = compute_checksum("test-only-v2-nonadditive")
DATE = dt.date(2024, 1, 2)


def _expected() -> dict[str, object]:
    return json.loads((FIXTURE / "expected.json").read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _copy_fixture(tmp_path: Path) -> Path:
    target = tmp_path / "profile"
    shutil.copytree(FIXTURE, target)
    return target


def _apply_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
    connection.execute(
        "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
    )
    connection.execute(
        "UPDATE review_ledger SET status_code = CASE status "
        "WHEN 'new' THEN 0 WHEN 'filled' THEN 1 ELSE -1 END"
    )
    connection.execute(
        "ALTER TABLE review_ledger ADD COLUMN gross_cents INTEGER NOT NULL DEFAULT 0"
    )
    connection.execute("UPDATE review_ledger SET gross_cents = quantity * unit_price_cents")
    connection.execute("CREATE INDEX idx_review_ledger_status_code ON review_ledger(status_code)")


def _ledger_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return connection.execute(
        "SELECT id, label, quantity, unit_price_cents, status, status_code, gross_cents "
        "FROM review_ledger ORDER BY id"
    ).fetchall()


def _ledger_storage_types(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return connection.execute(
        "SELECT id, typeof(label), typeof(quantity), typeof(unit_price_cents), "
        "typeof(status), typeof(status_code), typeof(gross_cents) "
        "FROM review_ledger ORDER BY id"
    ).fetchall()


def _verify_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    """Verify against the frozen pre-migration facts, not the apply formula.

    The expected values come from the fixture's committed ``expected.json``
    oracle (the pre-migration ledger plus its documented target). A wrong apply
    can therefore never satisfy its own output: a dropped row, a wrong
    ``filled`` mapping, a text-typed ``status_code``, a NULL or a wrong amount
    each fail here.
    """
    del context
    oracle = _expected()
    before = [tuple(row) for row in oracle["ledger_v1"]]
    expected = [tuple(row) for row in oracle["ledger_v2"]]
    columns = {row[1] for row in connection.execute("PRAGMA table_info(review_ledger)")}
    if columns != {
        "id",
        "label",
        "quantity",
        "unit_price_cents",
        "status",
        "status_code",
        "gross_cents",
    }:
        raise AssertionError(f"unexpected ledger columns: {columns}")
    actual = _ledger_rows(connection)
    if len(actual) != len(before):
        raise AssertionError(f"ledger row count changed: {len(actual)} != {len(before)}")
    if [row[0] for row in actual] != [row[0] for row in before]:
        raise AssertionError("ledger identifiers changed")
    if connection.execute(
        "SELECT COUNT(*) FROM review_ledger "
        "WHERE label IS NULL OR status_code IS NULL OR gross_cents IS NULL"
    ).fetchone()[0]:
        raise AssertionError("ledger contains NULL in a required column")
    for row in _ledger_storage_types(connection):
        if row[1:] != ("text", "integer", "integer", "text", "integer", "integer"):
            raise AssertionError(f"ledger storage types are wrong: {row}")
    # Relation check derived from the oracle, never from the apply statement:
    # equal original statuses must map to one status code.
    mapping: dict[object, object] = {}
    for row, original in zip(expected, before, strict=True):
        mapping.setdefault(original[4], row[5])
        if mapping[original[4]] != row[5]:
            raise AssertionError("oracle maps one status to two codes")
    original_status = {item[0]: item[4] for item in before}
    for row in actual:
        if row[5] != mapping[original_status[row[0]]]:
            raise AssertionError(f"{row[0]} status_code does not match its status")
        # The retained old text column must still agree with the new code.
        if mapping.get(row[4]) != row[5]:
            raise AssertionError(f"{row[0]} status and status_code disagree")
    if actual != expected:
        raise AssertionError(f"ledger values do not match the frozen oracle: {actual}")
    # The rename must preserve each original display name exactly.
    for row, original in zip(actual, before, strict=True):
        if row[1] != original[1]:
            raise AssertionError(f"{row[0]} label does not preserve display_name")


def _registry() -> MigrationRegistry:
    return PRODUCTION_REGISTRY.with_migration(
        Migration(2, V2_NAME, V2_CHECKSUM, _apply_v2, _verify_v2)
    )


def _upgrade(profile: Path) -> None:
    apply_migrations(
        profile / "quantide.db",
        registry=_registry(),
        lock_path=profile / "migrate.lock",
        app_version="0.6.0",
    )


def _ledger(path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT id, label, quantity, unit_price_cents, status, status_code, "
            "gross_cents FROM review_ledger ORDER BY id"
        ).fetchall()


def test_committed_fixture_matches_its_frozen_oracle() -> None:
    expected = _expected()

    assert expected["fixture_version"] == 1
    assert expected["profile_id"] == "profile-00000000000000000000000000000001"
    assert _sha256(FIXTURE / "quantide.db") == expected["database_sha256"]
    assert _sha256(FIXTURE / "config_manifest.json") == (expected["config_manifest_sha256"])
    assert _sha256(FIXTURE / "data_manifest.json") == (expected["data_manifest_sha256"])
    assert _sha256(FIXTURE / "factors" / "review_close_open.py") == (expected["factor_sha256"])
    # The fixture must not carry a live token or a real account name.
    assert "tushare_token" not in (FIXTURE / "data_manifest.json").read_text()
    assert expected["admin"] == {
        "username": "review-admin",
        "password": "review-pass",
        "role": "admin",
    }


def test_frozen_fixture_is_a_current_paired_v1_profile(tmp_path: Path) -> None:
    profile = _copy_fixture(tmp_path)
    expected = _expected()

    inspection = inspect_production_profile(
        profile / "quantide.db",
        config_manifest_path=profile / "config_manifest.json",
        data_manifest_path=profile / "data_manifest.json",
        config_dir=profile,
        data_home=profile,
    )

    assert inspection.state is StorageState.CURRENT
    assert inspection.checksums_verified is True
    with sqlite3.connect(profile / "quantide.db") as connection:
        history = connection.execute(
            "SELECT version, name, checksum FROM schema_migrations"
        ).fetchall()
        assert history == [(1, "v1_baseline", BASELINE_CHECKSUM)]
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
    assert expected["migration_history_v1"][0][2] == BASELINE_CHECKSUM


def test_production_registry_still_exposes_only_the_v1_baseline() -> None:
    assert len(PRODUCTION_REGISTRY.migrations) == 1
    assert PRODUCTION_REGISTRY.latest_version == 1
    assert PRODUCTION_REGISTRY.migrations[0].version == 1
    assert PRODUCTION_REGISTRY.migrations[0].name == "v1_baseline"
    assert V2_CHECKSUM not in set(PRODUCTION_REGISTRY.expected_checksums().values())
    assert PRODUCTION_REGISTRY.get(2) is None


def test_test_only_v2_plans_without_writing_then_upgrades(tmp_path: Path) -> None:
    profile = _copy_fixture(tmp_path)
    database = profile / "quantide.db"
    before = database.read_bytes()

    plan = plan_migrations(database, registry=_registry())

    assert plan.state is StorageState.MIGRATION_REQUIRED
    assert plan.current_version == 1
    assert plan.target_version == 2
    assert [item.name for item in plan.pending] == [V2_NAME]
    assert database.read_bytes() == before

    _upgrade(profile)

    with sqlite3.connect(database) as connection:
        history = connection.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert history == [(1, "v1_baseline", BASELINE_CHECKSUM), (2, V2_NAME, V2_CHECKSUM)]
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    assert plan_migrations(database, registry=_registry()).pending == ()


def test_non_additive_migration_matches_the_independent_ledger_oracle(
    tmp_path: Path,
) -> None:
    profile = _copy_fixture(tmp_path)
    expected = _expected()

    _upgrade(profile)

    assert _ledger(profile / "quantide.db") == [tuple(row) for row in expected["ledger_v2"]]
    with sqlite3.connect(profile / "quantide.db") as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review_ledger)")}
        assert "display_name" not in columns
        assert "label" in columns
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'review_ledger'"
            )
        }
        assert "idx_review_ledger_status_code" in indexes


def test_v2_verify_failure_rolls_the_frozen_fixture_back(tmp_path: Path) -> None:
    profile = _copy_fixture(tmp_path)
    expected = _expected()

    def verify_then_fail(connection: sqlite3.Connection, context: MigrationContext) -> None:
        _verify_v2(connection, context)
        raise RuntimeError("simulated post-upgrade verification failure")

    registry = PRODUCTION_REGISTRY.with_migration(
        Migration(2, V2_NAME, V2_CHECKSUM, _apply_v2, verify_then_fail)
    )

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            profile / "quantide.db",
            registry=registry,
            lock_path=profile / "migrate.lock",
            app_version="0.6.0",
        )

    assert caught.value.rolled_back is True
    _assert_v1_untouched(profile, expected)


def _assert_v1_untouched(profile: Path, expected: dict[str, object]) -> None:
    """Assert the failed step left schema, rows, history and user_version at v1."""
    with sqlite3.connect(profile / "quantide.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute(
            "SELECT version, name, checksum FROM schema_migrations"
        ).fetchall() == [(1, "v1_baseline", BASELINE_CHECKSUM)]
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review_ledger)")}
        assert columns == {
            "id",
            "display_name",
            "quantity",
            "unit_price_cents",
            "status",
        }
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'review_ledger'"
            )
        }
        assert "idx_review_ledger_status_code" not in indexes
        rows = connection.execute(
            "SELECT id, display_name, quantity, unit_price_cents, status "
            "FROM review_ledger ORDER BY id"
        ).fetchall()
    assert rows == [tuple(row) for row in expected["ledger_v1"]]


def _mutated_apply(name: str):
    """Return a wrong v2 apply step matching one independent red mutation."""

    def apply(connection: sqlite3.Connection, context: MigrationContext) -> None:
        del context
        connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
        if name == "wrong_type":
            connection.execute(
                "ALTER TABLE review_ledger ADD COLUMN status_code TEXT NOT NULL DEFAULT 'x'"
            )
            connection.execute(
                "UPDATE review_ledger SET status_code = CASE status "
                "WHEN 'new' THEN '0' WHEN 'filled' THEN '1' ELSE 'x' END"
            )
        else:
            connection.execute(
                "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
            )
            connection.execute(
                "UPDATE review_ledger SET status_code = CASE status "
                "WHEN 'new' THEN 0 WHEN 'filled' THEN 1 ELSE -1 END"
            )
        if name == "mapping":
            connection.execute("UPDATE review_ledger SET status_code = 0 WHERE status = 'filled'")
        if name == "stale_status":
            # Old text column retained but no longer agrees with its new code.
            connection.execute("UPDATE review_ledger SET status = 'new' WHERE id = 'acc-2'")
        if name == "row_loss":
            connection.execute("DELETE FROM review_ledger WHERE id = 'acc-2'")
        if name == "null_value":
            connection.execute("ALTER TABLE review_ledger ADD COLUMN gross_cents INTEGER")
        else:
            connection.execute(
                "ALTER TABLE review_ledger ADD COLUMN gross_cents INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute("UPDATE review_ledger SET gross_cents = quantity * unit_price_cents")
        if name == "wrong_amount":
            connection.execute(
                "UPDATE review_ledger SET gross_cents = gross_cents + 1 WHERE id = 'acc-1'"
            )
        if name == "null_value":
            connection.execute("UPDATE review_ledger SET gross_cents = NULL WHERE id = 'acc-3'")
        connection.execute(
            "CREATE INDEX idx_review_ledger_status_code ON review_ledger(status_code)"
        )

    return apply


@pytest.mark.parametrize(
    "mutation",
    ["row_loss", "mapping", "wrong_type", "wrong_amount", "null_value", "stale_status"],
)
def test_wrong_v2_apply_is_rejected_by_verify_and_rolled_back(
    mutation: str, tmp_path: Path
) -> None:
    """The frozen-oracle verify must reject each independent red mutation.

    ``ac5118-frozen-independent`` showed row loss, a wrong ``filled`` mapping
    and a text ``status_code`` all committing v2; a verify that recomputes the
    apply formula cannot see them. Here each wrong apply runs inside the real
    migration transaction and the strict verify must fail, rolling all four
    parts back.
    """
    profile = _copy_fixture(tmp_path)
    expected = _expected()
    registry = PRODUCTION_REGISTRY.with_migration(
        Migration(2, V2_NAME, V2_CHECKSUM, _mutated_apply(mutation), _verify_v2)
    )

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            profile / "quantide.db",
            registry=registry,
            lock_path=profile / "migrate.lock",
            app_version="0.6.0",
        )

    assert caught.value.rolled_back is True
    assert caught.value.stage == "verify"
    _assert_v1_untouched(profile, expected)


def test_correct_apply_passes_the_frozen_oracle_verify(tmp_path: Path) -> None:
    """Prove the strict oracle verify is satisfiable by the real apply.

    The mutation tests fail because of the mutation, not because verify can
    never pass.
    """
    profile = _copy_fixture(tmp_path)

    _upgrade(profile)

    with sqlite3.connect(profile / "quantide.db") as connection:
        _verify_v2(connection, MigrationContext("0.6.0", "", "", ""))
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2


def test_upgraded_fixture_is_readable_through_the_business_data_layer(
    tmp_path: Path,
) -> None:
    profile = _copy_fixture(tmp_path)
    expected = _expected()

    _upgrade(profile)

    database = SQLiteDB()
    try:
        database.open_existing(profile / "quantide.db")
        orders = database.get_orders().sort("qtoid")
        assert orders.row(0, named=True)["qtoid"] == "o1"
        assert orders.row(0, named=True)["portfolio_id"] == "review-acct"
        assert orders.row(0, named=True)["asset"] == "000001.SZ"
        assert orders.row(0, named=True)["shares"] == 50.0
        trades = database.get_trades().sort("tid")
        assert trades.row(0, named=True)["tid"] == "t1"
        assert trades.row(0, named=True)["price"] == 11.25
        assert trades.row(0, named=True)["fee"] == 1.5
        positions = database.query_positions(portfolio_id="review-acct")
        assert positions.row(0, named=True)["asset"] == "000001.SZ"
        assert positions.row(0, named=True)["shares"] == 50.0
        assert positions.row(0, named=True)["avail"] == 40.0
        asset = database.get_asset(dt=DATE, portfolio_id="review-acct")
        assert asset is not None
        assert asset.cash == 440.75
        assert asset.total == 1003.25
        portfolios = database.portfolios_all()
        assert portfolios.row(0, named=True)["portfolio_id"] == "review-acct"
        assert portfolios.row(0, named=True)["name"] == expected["strategy_id"]
    finally:
        database.close()


def test_upgraded_fixture_still_authenticates_and_loads_its_artifacts(
    tmp_path: Path,
) -> None:
    profile = _copy_fixture(tmp_path)
    expected = _expected()

    _upgrade(profile)

    auth = AuthDatabase(profile / "quantide.db")
    try:
        repository = UserRepository(auth.initialize_auth_tables())
        admin = expected["admin"]
        user = repository.authenticate(admin["username"], admin["password"])
        assert user is not None
        assert user.role == "admin"
        assert repository.authenticate(admin["username"], "wrong-password") is None
    finally:
        auth.close()

    store = ModelStore(profile / "models")
    model, metadata = store.load_ref(expected["model_ref"])
    assert model == expected["model_weights"]
    assert metadata is not None
    assert metadata.model_key == "review_key"

    discovery = plugins.discover_factor_plugins(profile / "factors")
    assert [item.factor_id for item in discovery.external_plugins] == ["review_close_open"]
    assert discovery.skipped == ()

    report = load_report(
        expected["strategy_id"],
        start="2024-01-01",
        end="2024-01-31",
        path=profile / "strategies" / "strategy_reports.json",
    )
    assert report is not None
    assert report["status"] == "PASS"
    assert report["fingerprint"] == expected["strategy_fingerprint"]
    badge = current_badge(
        expected["strategy_id"],
        current_fingerprint=expected["strategy_fingerprint"],
        path=profile / "strategies" / "strategy_reports.json",
    )
    assert badge is Status.PASS


def test_v06_production_guard_refuses_the_upgraded_database(tmp_path: Path) -> None:
    """A shipped v0.6 program must not silently accept a v2 database."""
    profile = _copy_fixture(tmp_path)

    _upgrade(profile)

    inspection = inspect_database(
        profile / "quantide.db",
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=PRODUCTION_REGISTRY.latest_version,
    )

    assert inspection.state is StorageState.DATABASE_NEWER
    assert inspection.migration_version == 2


def test_committed_fixture_bytes_are_never_mutated_by_a_run(tmp_path: Path) -> None:
    before = {
        path.relative_to(FIXTURE).as_posix(): path.read_bytes()
        for path in sorted(FIXTURE.rglob("*"))
        if path.is_file()
    }

    profile = _copy_fixture(tmp_path)
    _upgrade(profile)
    assert (profile / "quantide.db").read_bytes() != (FIXTURE / "quantide.db").read_bytes()

    after = {
        path.relative_to(FIXTURE).as_posix(): path.read_bytes()
        for path in sorted(FIXTURE.rglob("*"))
        if path.is_file()
    }
    assert after == before
    # The model artifact is a pickle of a plain fixture dict, not user code.
    assert (
        pickle.loads(
            (FIXTURE / "models" / "review_key" / "versions" / "deadbeefcafe0001.pkl").read_bytes()
        )
        == _expected()["model_weights"]
    )


def test_fixture_market_data_reads_through_the_real_market_layer(
    tmp_path: Path,
) -> None:
    """The v1 data manifest's minimal Parquet is readable by the real readers."""
    from quantide.data.models.calendar import Calendar
    from quantide.data.models.daily_bars import DailyBars

    profile = _copy_fixture(tmp_path)

    calendar = Calendar().load(profile / "data" / "calendar.parquet", fetch_missing=False)
    bars = DailyBars()
    bars.connect(
        profile / "data" / "bars" / "daily",
        profile / "data" / "calendar.parquet",
        fetch_missing=False,
    )
    frame = bars.get_bars_in_range(DATE, DATE, ["000001.SZ"], adjust="raw")

    assert frame.height == 1
    row = frame.row(0, named=True)
    assert row["asset"] == "000001.SZ"
    assert row["close"] == 11.25
    assert calendar.path.is_file()
