"""策略扫描与内置示例管理 (v0.2 spec)"""

# ruff: noqa: D205

import importlib
import inspect
import json
import os
import shutil
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from quantide.core.strategy import BaseStrategy, RiskStrategy, Strategy
from quantide.data.models.strategy_config import (
    SKIP_INVALID_CONFIG,
    SKIP_NOT_A_STRATEGY,
    EnumerationResult,
    ParamSpec,
    SkippedEntry,
    StrategyConfig,
    StrategyInfo,
    StrategyMetadata,
)
from quantide.data.sqlite import db


def _cache_strategy_metadata(
    class_name: str,
    strategies: dict[str, type[Strategy]],
    strategy_class: type[Strategy] | None,
) -> None:
    """Publish a validated class into the caller's local cache."""
    if strategy_class and inspect.isclass(strategy_class):
        is_valid = (
            issubclass(strategy_class, BaseStrategy)
            and strategy_class not in (BaseStrategy, Strategy)
        ) or (
            issubclass(strategy_class, RiskStrategy)
            and strategy_class not in (RiskStrategy, Strategy)
        )
        if is_valid:
            strategies[class_name] = strategy_class
            logger.debug(f"Loaded strategy from cache: {class_name}")


@dataclass(frozen=True)
class ScanSource:
    """策略扫描源。"""

    directory: Path
    module_prefix: str | None = None


def _doc_summary(doc: str) -> str:
    """Return the single-line summary used for the strategy list description."""
    return (doc or "").strip().split("\n", 1)[0].strip()


@dataclass(frozen=True)
class ExampleCopyResult:
    """示例策略复制结果。"""

    copied_files: list[str]
    skipped_files: list[str]

    @property
    def copied_count(self) -> int:
        """返回已复制文件数。"""
        return len(self.copied_files)

    @property
    def skipped_count(self) -> int:
        """返回跳过文件数。"""
        return len(self.skipped_files)


class StrategyLoader:
    """管理策略扫描、缓存与内置示例复制。"""

    def __init__(self) -> None:
        self._strategies: dict[str, type[Strategy]] = {}
        self._builtin_example_dir = (
            Path(__file__).resolve().parents[1] / "strategies" / "example"
        ).resolve()
        self._builtin_module_prefix = "quantide.strategies.example"
        self._builtin_generation: int | None = None
        #: Guards import/reload, cache publication and every scan entry point.
        self._lock = threading.RLock()
        #: Source signature of modules imported by this loader.
        self._module_signatures: dict[str, tuple[str, int, int] | None] = {}

    def get_builtin_scan_directory(self) -> str:
        """返回内置示例策略目录。"""
        return str(self._builtin_example_dir)

    def ensure_builtin_strategies(self) -> None:
        """Register shipped examples without replacing a user's same-name strategy."""
        with self._lock:
            generation = db._connection_generation
            if generation == self._builtin_generation:
                return
            self._register_builtin_strategies()
            self._builtin_generation = generation

    def _register_builtin_strategies(self) -> None:
        source = ScanSource(self._builtin_example_dir, self._builtin_module_prefix)
        for name, info in self._scan_source(source).items():
            existing = list(db["strategy_info"].rows_where("name = ?", (name,)))
            if existing and not str(existing[0].get("module_path", "")).startswith(
                self._builtin_module_prefix + "."
            ):
                continue
            if existing:
                info.id = existing[0]["id"]
            db["strategy_info"].upsert(info.to_dict(), pk=StrategyInfo.__pk__)

    def get_user_scan_directory(self) -> str:
        """返回用户配置的策略目录。"""
        try:
            rows = list(db["strategy_config"].rows_where("key = ?", ("scan_directory",)))
            if rows:
                return (rows[0].get("value") or "").strip()
        except Exception as e:
            logger.warning(f"Failed to get scan directory from db: {e}")
        return ""

    def get_workspace_strategy_directory(self) -> str:
        """返回初始化向导明确保存的用户策略目录。

        未保存过的默认路径不参与额外扫描，避免在旧行为上无条件增加目录。
        """
        try:
            row = db["app_state"].get(1)
        except Exception as e:
            logger.warning(f"Failed to get workspace strategy directory: {e}")
            return ""
        if not isinstance(row, dict):
            return ""
        return str(row.get("strategy_dir") or "").strip()

    def get_scan_directory(self) -> str:
        """返回当前主扫描目录。

        优先返回用户配置目录；未配置时回退到内置示例目录。
        """
        return self.get_user_scan_directory() or self.get_builtin_scan_directory()

    def _extra_scan_directories(self) -> list[Path]:
        directories: list[Path] = []
        candidates = (self.get_user_scan_directory(), self.get_workspace_strategy_directory())
        for value in candidates:
            if not str(value or "").strip():
                continue
            resolved = Path(value).expanduser().resolve()
            if resolved != self._builtin_example_dir and resolved not in directories:
                directories.append(resolved)
        return directories

    def get_scan_directories(self) -> list[str]:
        """返回实际参与扫描的目录列表。"""
        return [self.get_builtin_scan_directory()] + [
            str(path) for path in self._extra_scan_directories()
        ]

    def has_scan_directory_config(self) -> bool:
        """判断是否已显式配置扫描目录"""
        try:
            rows = list(db["strategy_config"].rows_where("key = ?", ("scan_directory",)))
            if not rows:
                return False
            return (rows[0].get("value") or "").strip() != ""
        except Exception as e:
            logger.warning(f"Failed to check scan directory config: {e}")
            return False

    def set_scan_directory(self, directory: str) -> None:
        """设置扫描目录"""
        from datetime import datetime

        existing_rows = list(db["strategy_config"].rows_where("key = ?", ("scan_directory",)))
        existing_id = existing_rows[0]["id"] if existing_rows else None

        config = StrategyConfig(
            id=existing_id or StrategyConfig().id,
            key="scan_directory",
            value=directory,
            updated_at=datetime.now(),
        )
        db["strategy_config"].upsert(config.to_dict(), pk="key")
        logger.info(f"Scan directory set to: {directory}")

    def load_from_cache(self) -> dict[str, type[Strategy]]:
        """从数据库缓存加载策略; unchanged modules are reused, not reloaded."""
        with self._lock:
            loaded: dict[str, type[Strategy]] = {}
            try:
                rows = list(db["strategy_info"].rows)
                for row in rows:
                    self._load_cached_row(row, loaded)
            except Exception as e:
                logger.warning(f"Failed to load strategies from cache: {e}")
            self._strategies = loaded
            return self._strategies

    def _load_cached_row(self, row: Mapping[str, Any], loaded: dict[str, type[Strategy]]) -> None:
        """Import one cached row, reusing an unchanged module's class."""
        try:
            module_name = row["module_path"]
            class_name = row["name"]
            scan_dir = str(row.get("scan_dir") or "").strip()
            if scan_dir and not module_name.startswith("quantide."):
                self._add_scan_dir_to_sys_path(scan_dir)

            module = sys.modules.get(module_name)
            expected = self._expected_module_path(module_name, scan_dir)
            if module is None or self._module_changed(module_name, module, expected):
                module = self._import_or_reload(module_name, module, expected)
                self._module_signatures[module_name] = self._module_signature(module)
            cls = getattr(module, class_name, None)
            _cache_strategy_metadata(class_name, loaded, cls)
            self._sync_cached_description(row, cls)
        except Exception as e:
            logger.error(f"Failed to load strategy from cache: {row.get('name', 'unknown')}: {e}")

    @staticmethod
    def _sync_cached_description(row: Mapping[str, Any], cls: Any) -> None:
        """Refresh a cached description when the live ``__doc__`` changed.

        The scan stores ``description`` once.  Editing a shipped example's
        docstring (or a user module's) must not leave ``list_strategies`` serving
        the old text until someone triggers a manual rescan, so loading a cached
        row also reconciles the stored summary with the imported class.
        """
        if cls is None:
            return
        stored = str(row.get("description") or "")
        live = str(getattr(cls, "__doc__", "") or "")
        if _doc_summary(stored) == _doc_summary(live):
            return
        row_id = row.get("id")
        if not row_id:
            return
        try:
            db["strategy_info"].update(row_id, {"description": _doc_summary(live)})
        except Exception as e:
            logger.warning(f"Failed to refresh cached description: {row.get('name', '?')}: {e}")

    @staticmethod
    def _import_or_reload(
        module_name: str, module: Any | None, expected_path: Path | None = None
    ) -> Any:
        if module is not None and expected_path is not None:
            signature = StrategyLoader._module_signature(module)
            expected = os.path.normcase(os.path.abspath(str(expected_path)))
            if signature is None or signature[0] != expected:
                # Same module name from another scan directory: reloading the
                # cached module would keep executing the old file.
                sys.modules.pop(module_name, None)
                module = None
        if module is not None:
            # A shipped module's reload replaces its class objects; remember the
            # ones already imported so strict identity checks keep trusting them.
            from quantide.service.factor_presets import _remember_module_classes

            _remember_module_classes(module)
            return importlib.reload(module)
        return importlib.import_module(module_name)

    @staticmethod
    def _module_signature(module: Any) -> tuple[str, int, int] | None:
        """Return a path/mtime/size fingerprint, or None for file-less modules."""
        path = getattr(module, "__file__", None)
        if not path:
            return None
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return (os.path.normcase(os.path.abspath(path)), stat.st_mtime_ns, stat.st_size)

    def _module_changed(
        self,
        module_name: str,
        module: Any,
        expected_path: str | Path | None = None,
    ) -> bool:
        current = self._module_signature(module)
        if current is None:
            return True
        if expected_path is not None:
            expected = os.path.normcase(os.path.abspath(str(expected_path)))
            if current[0] != expected:
                return True
        return self._module_signatures.get(module_name) != current

    @staticmethod
    def _expected_module_path(module_name: str, scan_dir: str | None) -> Path | None:
        if not scan_dir:
            return None
        return Path(scan_dir).expanduser().resolve() / f"{module_name.rsplit('.', 1)[-1]}.py"

    def scan_and_cache(
        self,
        workspace_path: str | None = None,
    ) -> dict[str, type[Strategy]]:
        """扫描目录并缓存到数据库; holds the same lock as cache publication."""
        with self._lock:
            # 清空现有缓存
            self._clear_cache()

            scanned_strategies: dict[str, StrategyInfo] = {}
            for source in self._get_scan_sources(workspace_path):
                for name, strategy_info in self._scan_source(source).items():
                    existing = scanned_strategies.get(name)
                    if existing is not None:
                        logger.warning(
                            "Duplicate strategy name {} found in {} and {}. Using later source.",
                            name,
                            existing.scan_dir,
                            strategy_info.scan_dir,
                        )
                    scanned_strategies[name] = strategy_info

            # 保存到数据库
            for strategy_info in scanned_strategies.values():
                try:
                    db["strategy_info"].insert(strategy_info.to_dict(), pk=StrategyInfo.__pk__)
                except Exception as e:
                    logger.error(f"Failed to cache strategy {strategy_info.name}: {e}")

            # 重新加载到内存
            return self.load_from_cache()

    def _clear_cache(self) -> None:
        """清空策略缓存"""
        try:
            # 删除所有策略信息
            db["strategy_info"].delete_where("1=1")
            logger.info("Strategy cache cleared")
        except Exception as e:
            logger.error(f"Failed to clear cache: {e}")

    def _add_scan_dir_to_sys_path(self, scan_dir: str) -> None:
        """将扫描目录加入 sys.path。"""
        str_path = str(Path(scan_dir).expanduser().resolve())
        if str_path not in sys.path:
            sys.path.insert(0, str_path)
            logger.info(f"Added {str_path} to sys.path")

    def _get_scan_sources(self, workspace_path: str | None = None) -> list[ScanSource]:
        """构建扫描源列表。"""
        if workspace_path:
            workspace = Path(workspace_path).expanduser().resolve()
            if workspace == self._builtin_example_dir:
                return [
                    ScanSource(
                        directory=workspace,
                        module_prefix=self._builtin_module_prefix,
                    )
                ]
            return [ScanSource(directory=workspace)]

        sources = [
            ScanSource(
                directory=self._builtin_example_dir,
                module_prefix=self._builtin_module_prefix,
            )
        ]
        sources.extend(
            ScanSource(directory=workspace) for workspace in self._extra_scan_directories()
        )
        return sources

    def _scan_source(self, source: ScanSource) -> dict[str, StrategyInfo]:
        """扫描单个目录源。"""
        with self._lock:
            if not source.directory.exists():
                logger.warning(f"Workspace path does not exist: {source.directory}")
                return {}

            if source.module_prefix is None:
                self._add_scan_dir_to_sys_path(str(source.directory))

            scanned: dict[str, StrategyInfo] = {}
            # spec FR-020 AC-020-02: 不递归子目录;仅顶层 .py 文件
            for file in sorted(source.directory.iterdir()):
                if not file.is_file() or not file.name.endswith(".py") or file.name.startswith("_"):
                    continue
                file_path = file
                try:
                    module_name = self._get_module_name(
                        source.directory,
                        file_path,
                        source.module_prefix,
                    )
                    strategies = self._load_module_and_get_info(
                        module_name,
                        str(source.directory),
                    )
                    for strategy_info in strategies:
                        scanned[strategy_info.name] = strategy_info
                except Exception as e:
                    logger.error(f"Failed to process file {file_path}: {e}")
            return scanned

    def _get_module_name(
        self,
        root: Path,
        file_path: Path,
        module_prefix: str | None = None,
    ) -> str:
        """根据文件路径计算模块名。"""
        rel_path = file_path.relative_to(root)
        module_name = str(rel_path).replace(os.sep, ".")[:-3]
        if not module_prefix:
            return module_name
        return f"{module_prefix}.{module_name}"

    def _load_module_and_get_info(self, module_name: str, scan_dir: str) -> list[StrategyInfo]:
        """加载模块并获取策略信息; unchanged files do not trigger a reload."""
        with self._lock:
            strategies = []
            try:
                module = sys.modules.get(module_name)
                expected = self._expected_module_path(module_name, scan_dir)
                if module is None or self._module_changed(module_name, module, expected):
                    module = self._import_or_reload(module_name, module, expected)
                    self._module_signatures[module_name] = self._module_signature(module)

                for name, obj in inspect.getmembers(module):
                    info = _cached_class_info(name, obj, module_name, scan_dir)
                    if info is not None:
                        strategies.append(info)
            except Exception as e:
                # 不抛出异常，以免一个文件错误导致整个加载失败
                logger.debug(f"Failed to load module {module_name}: {e}")

            return strategies

    def load(self, workspace_path: str | None = None) -> dict[str, type[Strategy]]:
        """加载策略（优先从缓存）"""
        # 先尝试从缓存加载
        cached = self.load_from_cache()
        if cached:
            logger.info(f"Loaded {len(cached)} strategies from cache")
            return cached

        # 缓存为空，执行扫描
        logger.info("Cache empty, scanning directory...")
        return self.scan_and_cache(workspace_path)

    def get_strategy_info(self, name: str) -> StrategyInfo | None:
        """获取策略详细信息"""
        try:
            rows = list(db["strategy_info"].rows_where("name = ?", (name,)))
            if rows:
                return StrategyInfo(**rows[0])
        except Exception as e:
            logger.error(f"Failed to get strategy info: {e}")
        return None

    def list_strategies(self) -> list[StrategyInfo]:
        """列出所有已缓存的策略"""
        try:
            rows = list(db["strategy_info"].rows)
            return [StrategyInfo(**row) for row in rows]
        except Exception as e:
            logger.error(f"Failed to list strategies: {e}")
        return []

    def copy_examples_to_directory(self, directory: str | Path) -> ExampleCopyResult:
        """复制内置示例策略到目标目录。

        Args:
            directory: 用户策略目录。

        Returns:
            复制结果。
        """
        destination = Path(directory).expanduser().resolve()
        if not destination.exists():
            raise FileNotFoundError(f"目录不存在: {destination}")
        if not destination.is_dir():
            raise NotADirectoryError(f"路径不是目录: {destination}")

        copied_files: list[str] = []
        skipped_files: list[str] = []
        for source_file in self._iter_copyable_example_files():
            rel_path = source_file.relative_to(self._builtin_example_dir)
            target_file = destination / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            if target_file.exists():
                skipped_files.append(str(rel_path))
                continue

            shutil.copy2(source_file, target_file)
            copied_files.append(str(rel_path))

        return ExampleCopyResult(
            copied_files=copied_files,
            skipped_files=skipped_files,
        )

    def _iter_copyable_example_files(self) -> list[Path]:
        """返回可复制的内置示例文件列表。"""
        if not self._builtin_example_dir.exists():
            raise FileNotFoundError(f"内置示例目录不存在: {self._builtin_example_dir}")

        return [
            file_path
            for file_path in sorted(self._builtin_example_dir.rglob("*"))
            if file_path.is_file()
            and "__pycache__" not in file_path.parts
            and file_path.suffix != ".pyc"
        ]


strategy_loader = StrategyLoader()


# ─────────────────── v0.2 spec FR-020 接口 ───────────────────


_BUILTIN_MODULE_PREFIX = "quantide.examples"


def _classify_strategy(cls: object) -> Literal["independent", "risk"] | None:
    """v0.2 spec: BaseStrategy 子类 → "independent", RiskStrategy 子类 → "risk"
    排除 Strategy/BaseStrategy/RiskStrategy 自身.
    """
    from quantide.core.strategy import BaseStrategy, RiskStrategy, Strategy

    if not inspect.isclass(cls):
        return None
    if cls is BaseStrategy or cls is RiskStrategy or cls is Strategy:
        return None
    try:
        if issubclass(cls, RiskStrategy):
            return "risk"
        if issubclass(cls, BaseStrategy):
            return "independent"
    except TypeError:
        return None
    return None


def _to_param_spec(params: Mapping[str, Any]) -> dict[str, ParamSpec]:
    """v0.2 spec: default_config dict → dict[str, ParamSpec]"""
    result = {}
    for key, value in (params or {}).items():
        result[key] = ParamSpec(
            name=key,
            default=value,
            type_hint=None,
            description=None,
            constraints=None,
        )
    return result


def _is_builtin_class(cls: object) -> bool:
    """v0.2 spec: 框架包内 (quantide.*) 的类视为内置"""
    module = getattr(cls, "__module__", "") or ""
    return module.startswith("quantide.") and not module.startswith("quantide.examples.")


def is_builtin_path(path: str | Path) -> bool:
    """v0.2 spec: 路径在 quantide 框架包内视为内置目录"""
    p = Path(path).expanduser().resolve()
    quantide_root = Path(__file__).resolve().parent.parent
    try:
        p.relative_to(quantide_root)
        return True
    except ValueError:
        return False


def enumerate_strategies(
    root: str | Path | None = None,
    include_builtin: bool = True,
) -> EnumerationResult:
    """v0.2 spec FR-020: 枚举策略类

    Args:
        root: 用户策略目录 (None 表示未配置).
        include_builtin: 是否包含内置策略.

    Returns:
        EnumerationResult(strategies, diagnostics).
    """
    strategies: list[StrategyMetadata] = []
    diagnostics: list[SkippedEntry] = []

    if root is None:
        if include_builtin:
            builtin_root = Path(__file__).resolve().parent.parent / "examples"
            if builtin_root.exists():
                result = _enumerate_dir(builtin_root, is_builtin=True)
                strategies.extend(result[0])
                diagnostics.extend(result[1])
        return EnumerationResult(strategies=strategies, diagnostics=diagnostics)

    root_path = Path(root).expanduser().resolve()
    if not root_path.exists():
        diagnostics.append(
            SkippedEntry(
                path=str(root),
                class_name=None,
                reason="PermissionDenied",
                detail=f"directory does not exist: {root}",
            )
        )
        return EnumerationResult(strategies=strategies, diagnostics=diagnostics)

    user_strategies, user_diags = _enumerate_dir(root_path, is_builtin=False)
    strategies.extend(user_strategies)
    diagnostics.extend(user_diags)

    if include_builtin:
        builtin_root = Path(__file__).resolve().parent.parent / "examples"
        if builtin_root.exists() and builtin_root.resolve() != root_path:
            result = _enumerate_dir(builtin_root, is_builtin=True)
            strategies.extend(result[0])
            diagnostics.extend(result[1])

    return EnumerationResult(strategies=strategies, diagnostics=diagnostics)


def _enumerate_dir(
    directory: Path, is_builtin: bool
) -> tuple[list[StrategyMetadata], list[SkippedEntry]]:
    """扫描单个目录,返回 (strategies, diagnostics)"""
    strategies: list[StrategyMetadata] = []
    diagnostics: list[SkippedEntry] = []

    if not is_builtin:
        sys.path.insert(0, str(directory))

    for file in sorted(directory.iterdir()):
        if not file.is_file() or not file.name.endswith(".py") or file.name.startswith("_"):
            continue
        found, skipped = _enumerate_file(file, is_builtin)
        strategies.extend(found)
        diagnostics.extend(skipped)

    return strategies, diagnostics


def _enumerate_file(
    file: Path, is_builtin: bool
) -> tuple[list[StrategyMetadata], list[SkippedEntry]]:
    """Import one strategy file and retain a diagnostic if importing fails."""
    strategies = []
    diagnostics = []
    file_path = file
    try:
        module_name = f"{_BUILTIN_MODULE_PREFIX}.{file.stem}" if is_builtin else file.stem
        if module_name in sys.modules:
            module = importlib.reload(sys.modules[module_name])
        else:
            module = importlib.import_module(module_name)
    except SyntaxError as e:
        diagnostics.append(
            SkippedEntry(
                path=str(file_path),
                class_name=None,
                reason="SyntaxError",
                detail=f"line {e.lineno}: {e.msg}",
            )
        )
        return [], diagnostics
    except (ImportError, ModuleNotFoundError) as e:
        diagnostics.append(
            SkippedEntry(
                path=str(file_path),
                class_name=None,
                reason="ImportError",
                detail=str(e),
            )
        )
        return [], diagnostics
    except Exception as e:
        diagnostics.append(
            SkippedEntry(
                path=str(file_path),
                class_name=None,
                reason="ModuleInitError",
                detail=str(e),
            )
        )
        return [], diagnostics

    for name, obj in inspect.getmembers(module, inspect.isclass):
        metadata = _enumerated_class(name, obj, module_name, file_path, is_builtin, diagnostics)
        if metadata is not None:
            strategies.append(metadata)
    return strategies, diagnostics


def _enumerated_class(
    name: str,
    obj: type[Strategy],
    module_name: str,
    file_path: Path,
    is_builtin: bool,
    diagnostics: list[SkippedEntry],
) -> StrategyMetadata | None:
    """Validate one class and construct its user-facing strategy metadata."""
    if obj.__module__ != module_name:
        return None
    strategy_type = _classify_strategy(obj)
    if strategy_type is None:
        diagnostics.append(
            SkippedEntry(
                path=str(file_path),
                class_name=name,
                reason=SKIP_NOT_A_STRATEGY,
                detail="class is not a BaseStrategy/RiskStrategy subclass",
            )
        )
        return None
    try:
        params = obj.default_config()
    except Exception as e:
        diagnostics.append(
            SkippedEntry(
                path=str(file_path),
                class_name=name,
                reason=SKIP_INVALID_CONFIG,
                detail=str(e),
            )
        )
        return None
    strategy_id = f"{obj.__module__}.{name}"
    return StrategyMetadata(
        strategy_id=strategy_id,
        name=getattr(obj, "__display_name__", None) or name,
        description=_doc_summary(obj.__doc__ or ""),
        strategy_type=strategy_type,
        module=obj.__module__,
        is_builtin=is_builtin,
        default_config=_to_param_spec(params),
        skipped_reasons=[],
    )


def _cached_class_info(
    name: str, obj: type[Strategy], module_name: str, scan_dir: str
) -> StrategyInfo | None:
    """Recognize a strategy class for the legacy discovery cache."""
    from datetime import datetime

    if not inspect.isclass(obj):
        return None
    is_base = issubclass(obj, BaseStrategy) and obj not in (BaseStrategy, Strategy)
    is_risk = issubclass(obj, RiskStrategy) and obj not in (RiskStrategy, Strategy)
    if not is_base and not is_risk:
        return None
    file_path = inspect.getfile(obj)
    params = {}
    if hasattr(obj, "params") and obj.params:
        params = obj.params
    strategy_type = "risk" if is_risk else "independent"

    strategy_info = StrategyInfo(
        name=name,
        module_path=module_name,
        file_path=file_path,
        description=_doc_summary(getattr(obj, "__doc__", "") or ""),
        version=getattr(obj, "VERSION", "") or getattr(obj, "version", "1.0.0"),
        params=json.dumps(params, ensure_ascii=False),
        scan_dir=scan_dir,
        scanned_at=datetime.now(),
        strategy_type=strategy_type,
    )
    logger.debug(f"Scanned strategy: {name} ({strategy_type}) from {module_name}")
    return strategy_info
