import os
import sys
import textwrap
from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from quantide.service.discovery import strategy_loader


def _clear_strategy_scan_tables(db: Any) -> None:
    for table in ("strategy_info", "strategy_config"):
        if table in db.tables:
            db.execute(f"DELETE FROM {table}")


@pytest.fixture(autouse=True)
def clean_strategy_scan_tables(db: Any) -> Generator[None]:
    _clear_strategy_scan_tables(db)
    strategy_loader._strategies = {}
    yield
    _clear_strategy_scan_tables(db)
    strategy_loader._strategies = {}


def test_scan_and_cache_includes_builtin_examples_without_user_directory(
    db: Any,
) -> None:
    strategies = strategy_loader.scan_and_cache()

    assert "DualMAStrategy" in strategies

    info = strategy_loader.get_strategy_info("DualMAStrategy")
    assert info is not None
    assert info.module_path == "quantide.strategies.example.dual_ma"
    assert Path(info.scan_dir) == Path(strategy_loader.get_builtin_scan_directory())


def test_scan_and_cache_prefers_user_directory_when_strategy_name_conflicts(
    db: Any,
    tmp_path: Path,
) -> None:
    user_dir = tmp_path / "strategies"
    user_dir.mkdir()

    module_name = f"user_strategy_{uuid4().hex}"
    strategy_file = user_dir / f"{module_name}.py"
    strategy_file.write_text(
        textwrap.dedent(
            '''
            from quantide.core.strategy import BaseStrategy


            class DualMAStrategy(BaseStrategy):
                """用户版双均线策略"""
            '''
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    strategy_loader.set_scan_directory(str(user_dir))
    strategies = strategy_loader.scan_and_cache()

    info = strategy_loader.get_strategy_info("DualMAStrategy")
    assert info is not None
    assert Path(info.scan_dir) == user_dir
    assert info.module_path == module_name
    assert info.description.strip() == "用户版双均线策略"
    assert strategies["DualMAStrategy"].__module__ == module_name

    sys.modules.pop(module_name, None)


def test_load_from_cache_refreshes_stale_docstring_description(db: Any, tmp_path: Path) -> None:
    """加载缓存时应把已修改的 ``__doc__`` 同步回 ``strategy_info``。"""
    from quantide.data.models.strategy_config import StrategyInfo
    from quantide.service.discovery import StrategyLoader

    module_name = f"doc_sync_{uuid4().hex}"
    strategy_file = tmp_path / f"{module_name}.py"

    def write_doc(doc: str) -> None:
        strategy_file.write_text(
            "from quantide.core.strategy import BaseStrategy\n\n\n"
            "class DocSyncStrategy(BaseStrategy):\n"
            f'    """{doc}"""\n',
            encoding="utf-8",
        )

    write_doc("旧简介")
    db["strategy_info"].insert(
        StrategyInfo(
            name="DocSyncStrategy",
            module_path=module_name,
            file_path=str(strategy_file),
            description="旧简介",
            version="1.0.0",
            params="{}",
            scan_dir=str(tmp_path),
            strategy_type="independent",
        ).to_dict(),
        pk=StrategyInfo.__pk__,
    )

    loader = StrategyLoader()
    sys.path.insert(0, str(tmp_path))
    try:
        loader.load_from_cache()
        assert loader.get_strategy_info("DocSyncStrategy").description == "旧简介"

        write_doc("更新后的中文简介")
        stat = strategy_file.stat()
        os.utime(strategy_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        loader.load_from_cache()

        info = loader.get_strategy_info("DocSyncStrategy")
        assert info is not None
        assert info.description == "更新后的中文简介"
    finally:
        sys.modules.pop(module_name, None)
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))


def test_automatic_builtin_registration_keeps_user_override(db: Any, tmp_path: Path) -> None:
    from quantide.service.discovery import StrategyLoader

    user_dir = tmp_path / "strategies"
    user_dir.mkdir()
    strategy_file = user_dir / "custom_dual.py"
    strategy_file.write_text(
        "from quantide.core.strategy import BaseStrategy\n"
        "class DualMAStrategy(BaseStrategy):\n    pass\n",
        encoding="utf-8",
    )
    loader = StrategyLoader()
    loader.set_scan_directory(str(user_dir))
    loader.scan_and_cache()
    # Model an existing cache that contains the user's override only.
    db.execute("DELETE FROM strategy_info WHERE name != ?", ["DualMAStrategy"])
    db.conn.commit()
    loader.ensure_builtin_strategies()
    result = loader.load_from_cache()
    assert result["DualMAStrategy"].__module__ == "custom_dual"
    assert "MLMomentumReversalStrategy" in result
    sys.modules.pop("custom_dual", None)


def test_copy_examples_to_directory_copies_missing_files_and_skips_existing(
    db: Any,
    tmp_path: Path,
) -> None:
    user_dir = tmp_path / "strategies"
    user_dir.mkdir()

    first_result = strategy_loader.copy_examples_to_directory(user_dir)
    assert "dual_ma.py" in first_result.copied_files
    assert (user_dir / "dual_ma.py").exists()
    assert first_result.skipped_count == 0

    second_result = strategy_loader.copy_examples_to_directory(user_dir)
    assert "dual_ma.py" in second_result.skipped_files
    assert second_result.copied_count == 0
