import datetime
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import polars as pl
import pyarrow.parquet as pq
import pytest

from scripts.artifact_paths import artifact_root

# Isolate writes before importing application modules with import-time state.
_test_work = artifact_root() / "work"
_test_work.mkdir(parents=True, exist_ok=True)
_test_profile = Path(tempfile.mkdtemp(prefix="pytest-profile-", dir=_test_work))
os.environ["QUANTIDE_CONFIG_HOME"] = str(_test_profile / "config")
os.environ["QUANTIDE_DATA_HOME"] = str(_test_profile / "market")

from quantide.config.paths import normalize_data_home
from quantide.config.settings import DEFAULT_TIMEZONE
from quantide.data.sqlite import db as _db
from quantide.migrations import initialize_v1_profile

# The suite-wide config home is a real v1 profile. Web app factory tests that
# call create_app() without an explicit override therefore exercise the
# accepted-CURRENT startup path instead of accidentally building a legacy
# database in a shared directory. Individual tests still isolate their own
# config directories where the contract requires it.
_test_config_home = Path(os.environ["QUANTIDE_CONFIG_HOME"])
_test_config_home.mkdir(parents=True, exist_ok=True)
initialize_v1_profile(_test_config_home)


@pytest.fixture(scope="session", autouse=True)
def _isolate_baostock_socket_lock():
    """Keep offline SDK doubles out of the running service's interprocess lock."""
    from quantide.data.fetchers import baostock_session

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(baostock_session, "temporary_runtime_dir", lambda: _test_profile / "locks")
        yield


@pytest.fixture(scope="session")
def cfg():
    """Provide a small test-only config object for legacy-style test helpers."""
    yield SimpleNamespace(
        TIMEZONE=DEFAULT_TIMEZONE,
        epoch=datetime.date(2024, 1, 1),
        home=normalize_data_home(),
    )


@pytest.fixture(scope="session")
def db():
    """设置测试数据库 - session作用域"""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        test_db_path = f.name

    try:
        # 初始化数据库
        _db._initialized = False
        _db.init(test_db_path)
        yield _db

    finally:
        try:
            os.unlink(test_db_path)
        except OSError:
            pass


@pytest.fixture
def clean_failed_tasks(db):
    """清理失败任务表"""
    db.execute("DELETE FROM failed_tasks")
    db.execute("DELETE FROM retry_logs")
    yield
    db.execute("DELETE FROM failed_tasks")
    db.execute("DELETE FROM retry_logs")


def _write_canonical_bars_copy(source: Path, target: Path) -> None:
    """Copy a legacy bars fixture in the current 12-column daily schema."""
    from quantide.data.models.daily_bars import DAILY_STORAGE_SCHEMA
    from quantide.data.schema_projection import project_schema

    frame = pl.read_parquet(source).with_columns(pl.col("date").cast(pl.Date))
    # DailyBars is a wide physical store. Keep the adjustment, limit and ST
    # columns in this fixture so model-level adjustment tests exercise the
    # storage contract rather than an intentionally factor-free provider frame.
    project_schema(frame, dict(DAILY_STORAGE_SCHEMA)).write_parquet(target)


@pytest.fixture(scope="session")
def asset_dir():
    with tempfile.TemporaryDirectory() as tmpdir:
        src = Path(__file__).parent / "assets"
        dst = Path(tmpdir) / "assets"
        shutil.copytree(src, dst)
        for name in ("2024_bars.parquet", "2024_bars_ext_cols.parquet"):
            _write_canonical_bars_copy(dst / name, dst / f"canonical_{name}")
        stock_list_src = (
            Path(__file__).resolve().parent.parent
            / "tests"
            / "assets"
            / "market_data"
            / "stock_list.parquet"
        )
        if stock_list_src.exists():
            shutil.copy2(stock_list_src, dst / "stock_list.parquet")

        yield dst
        shutil.rmtree(dst, ignore_errors=True)


@pytest.fixture(scope="session")
def calendar(asset_dir):
    from quantide.data.models.calendar import Calendar

    c = Calendar()
    c.load(asset_dir / "baseline_calendar.parquet")

    return c


@pytest.fixture(scope="session")
def calendar_data(asset_dir):
    file = asset_dir / "baseline_calendar.parquet"
    return pq.read_table(file)


@pytest.fixture(scope="session")
def year_2024_trade_dates(calendar_data):
    start = datetime.date(2024, 1, 1)
    end = datetime.date(2024, 12, 31)
    # Arrow Table 无 query 接口，需转 pandas 并设定索引为 date
    df = calendar_data.to_pandas()
    return df.query("is_open == 1 and index >= @start and index <= @end").index.tolist()


@pytest.fixture(scope="session")
def limit_price(asset_dir):
    file = asset_dir / "2024_limit_price.parquet"
    return pd.read_parquet(file)


@pytest.fixture(scope="session")
def st(asset_dir):
    file = asset_dir / "2024_st_info.parquet"
    return pd.read_parquet(file)


@pytest.fixture(scope="session")
def bars(asset_dir):
    return pd.read_parquet(asset_dir / "2024_bars.parquet")


@pytest.fixture(scope="session")
def adjust_factor(asset_dir):
    df = pd.read_parquet(asset_dir / "2024_adjust_factor.parquet")

    return df


@pytest.fixture(scope="session")
def bars_ext(asset_dir):
    return pd.read_parquet(asset_dir / "2024_bars_ext_cols.parquet")


@pytest.fixture(scope="session")
def bars_mini_set(asset_dir):
    return pd.read_parquet(asset_dir / "bars_2021_2024.small.parquet")
