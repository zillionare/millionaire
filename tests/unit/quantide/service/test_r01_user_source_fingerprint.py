"""R-01 / D-48: the fingerprint identity of user-side strategy code.

The framework (``quantide/``) is trusted and excluded from the fingerprint; only
user-authored strategy files, their user-directory helper modules, and the
source hash of any user factor plugin they use are signed.  A class whose source
cannot be read is ``INCONCLUSIVE`` rather than a silent PASS over an empty hash.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

from quantide.service.strategy_gate import feature_source_hashes
from quantide.service.strategy_wind_tunnel import (
    Status,
    TunnelInputs,
    TunnelScope,
    check_declaration,
    declaration_from_class,
    evaluate_strategy,
    scope_fingerprint,
)

STRATEGY_TEMPLATE = '''
import datetime

from quantide.core.strategy import BaseStrategy

MULTIPLIER = {multiplier}


def _helper(value):
    return value * MULTIPLIER


class UserStrategy(BaseStrategy):
    STRATEGY_ID = "UserStrategy"
    VERSION = "1.0.0"
    DISPLAY_NAME = "user"
    BAR_INTERVAL = "1d"

    async def on_bar(self, tm):
        return _helper(1)
'''


def _load_user_strategy(tmp_path: Path, *, multiplier: int = 1, name: str = "user_strategy"):
    """Write a user strategy file and import it exactly as the loader does."""
    path = tmp_path / f"{name}.py"
    path.write_text(STRATEGY_TEMPLATE.format(multiplier=multiplier), encoding="utf-8")
    module = _reimport(f"quantide_user_strategy_{name}", path)
    return module.UserStrategy, path


def _reimport(module_name: str, path: Path):
    """Freshly import ``path`` under ``module_name`` (bypassing ``reload``)."""
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _unreadable_strategy_class() -> type:
    """A valid strategy class whose source text cannot be recovered."""
    namespace: dict[str, object] = {}
    # Deliberately create a class whose source text cannot be recovered.
    exec(
        textwrap.dedent(
            """
            from quantide.core.strategy import BaseStrategy

            class Sourceless(BaseStrategy):
                STRATEGY_ID = "Sourceless"
                VERSION = "1.0.0"
                DISPLAY_NAME = "sourceless"
                BAR_INTERVAL = "1d"

                async def on_bar(self, tm):
                    return None
            """
        ),
        namespace,
    )
    return namespace["Sourceless"]


def _scope(**overrides) -> TunnelScope:
    payload = {
        "start": dt.date(2024, 1, 2),
        "end": dt.date(2024, 3, 29),
        "data_hash": "local-daily:abc",
        "feature_ids": ("ma20_slope",),
    }
    payload.update(overrides)
    return TunnelScope(**payload)


def test_editing_a_module_level_function_turns_the_fingerprint_stale(tmp_path: Path) -> None:
    """Gap 1: a module-level helper change must move the fingerprint."""
    cls, path = _load_user_strategy(tmp_path, multiplier=1)
    before = declaration_from_class(cls)
    fingerprint_before = scope_fingerprint(before, _scope())

    # Edit the module-level constant/helper body, leaving the class body identical.
    path.write_text(STRATEGY_TEMPLATE.format(multiplier=99), encoding="utf-8")
    module = _reimport(cls.__module__, path)
    after = declaration_from_class(module.UserStrategy)

    assert after.source_hash != before.source_hash
    assert scope_fingerprint(after, _scope()) != fingerprint_before


def test_user_source_hash_covers_an_imported_user_module(tmp_path: Path) -> None:
    """Gap 1: a user helper module imported by the strategy file is signed too."""
    helper = tmp_path / "user_helpers.py"
    helper.write_text("SCALE = 1\n", encoding="utf-8")
    strategy = tmp_path / "uses_helper.py"
    strategy.write_text(
        textwrap.dedent(
            """
            from quantide.core.strategy import BaseStrategy

            import user_helpers


            class UsesHelper(BaseStrategy):
                STRATEGY_ID = "UsesHelper"
                VERSION = "1.0.0"
                DISPLAY_NAME = "uses-helper"
                BAR_INTERVAL = "1d"

                async def on_bar(self, tm):
                    return user_helpers.SCALE
            """
        ),
        encoding="utf-8",
    )
    module_name = "quantide_user_strategy_uses_helper"
    sys.path.insert(0, str(tmp_path))
    try:
        module = _reimport(module_name, strategy)
        before = declaration_from_class(module.UsesHelper)

        helper.write_text("SCALE = 2\n", encoding="utf-8")
        after = declaration_from_class(module.UsesHelper)

        assert after.source_hash != before.source_hash
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(module_name, None)


def test_unreadable_source_is_inconclusive_not_pass() -> None:
    """Gap 3: a class whose source cannot be read fails closed, never a silent PASS."""
    declaration = declaration_from_class(_unreadable_strategy_class())
    assert declaration.source_resolved is False
    assert declaration.source_hash == ""

    check = check_declaration(declaration)
    assert check.status is Status.INCONCLUSIVE

    report = evaluate_strategy(declaration=declaration, inputs=TunnelInputs(), scope=_scope())
    assert report.status is Status.INCONCLUSIVE


def test_framework_version_participates_in_the_fingerprint(monkeypatch) -> None:
    """R-01: a framework upgrade invalidates an old PASS even for user code."""
    import quantide

    declaration = _builtin_declaration()
    base = scope_fingerprint(declaration, _scope())
    monkeypatch.setattr(quantide, "__version__", "9.9.9")
    assert scope_fingerprint(declaration, _scope()) != base


def test_editing_a_plugin_factor_source_moves_the_fingerprint(tmp_path, monkeypatch) -> None:
    """Gap 2: the source hash of a used user factor plugin enters the fingerprint."""
    from quantide.factors import plugins

    plugin = tmp_path / "ai_used.py"
    plugin.write_text(
        '''
from quantide.factors.plugins import FactorPlugin

# version one
FACTOR_PLUGIN = FactorPlugin(
    factor_id="ai_used",
    display_name="used",
    compute=lambda panel: panel["close"],
    required_columns=("close",),
    bar_interval="1d",
)
''',
        encoding="utf-8",
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()

    before = feature_source_hashes(("ai_used", "ma20_slope"))
    assert before == {"ai_used": plugins.discover_factor_plugins().by_id("ai_used").source_hash}

    plugin.write_text(
        plugin.read_text(encoding="utf-8").replace("version one", "version two"),
        encoding="utf-8",
    )
    plugins.clear_plugin_cache()
    after = feature_source_hashes(("ai_used", "ma20_slope"))

    assert after["ai_used"] != before["ai_used"]
    # Built-in factors carry no source hash and are never signed (D-48).
    assert "ma20_slope" not in after


def _builtin_declaration():
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    return declaration_from_class(LightGBM1DStrategy)


def test_builtin_module_uses_the_framework_version_not_a_file_hash() -> None:
    declaration = _builtin_declaration()
    import quantide

    assert declaration.source_hash == f"framework:{quantide.__version__}"
    assert declaration.source_resolved is True


@pytest.mark.parametrize("attr", ["source_hash", "source_resolved"])
def test_declaration_exposes_the_new_identity_fields(attr: str) -> None:
    assert hasattr(_builtin_declaration(), attr)


def test_user_source_hash_covers_multi_import_relative_and_package_modules(tmp_path: Path) -> None:
    """R-01: relative imports, packages/subpackages, and multi-module imports affect hash."""
    pkg = tmp_path / "my_pkg_r01"
    sub = pkg / "nested"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("PKG_VER = 1\n", encoding="utf-8")
    (pkg / "shared.py").write_text("def shared_val():\n    return 10\n", encoding="utf-8")
    (tmp_path / "first_r01_helper.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "second_r01_helper.py").write_text("B = 2\n", encoding="utf-8")
    (sub / "__init__.py").write_text("", encoding="utf-8")
    (sub / "sib.py").write_text("SIB = 1\n", encoding="utf-8")
    (sub / "leaf.py").write_text("def leaf():\n    return 3\n", encoding="utf-8")
    entry = sub / "entry.py"
    entry.write_text(
        textwrap.dedent(
            """
            from quantide.core.strategy import BaseStrategy
            import first_r01_helper, second_r01_helper
            import my_pkg_r01.nested.leaf as leaf_mod
            from . import sib
            from ..shared import shared_val

            class NestedPkgStrategy(BaseStrategy):
                STRATEGY_ID = "NestedPkgStrategy"
                VERSION = "1.0.0"
                DISPLAY_NAME = "nested-pkg"
                BAR_INTERVAL = "1d"

                async def on_bar(self, tm):
                    return shared_val() + leaf_mod.leaf() + sib.SIB + second_r01_helper.B
            """
        ),
        encoding="utf-8",
    )

    mod_name = "my_pkg_r01.nested.entry"
    sys.path.insert(0, str(tmp_path))
    try:
        mod = _reimport(mod_name, entry)
        baseline = declaration_from_class(mod.NestedPkgStrategy).source_hash
        assert baseline.startswith("user:")

        # Editing second module in `import a, b` moves hash.
        (tmp_path / "second_r01_helper.py").write_text("B = 999\n", encoding="utf-8")
        after_multi = declaration_from_class(mod.NestedPkgStrategy).source_hash
        assert after_multi != baseline

        # Editing relative sibling (`from . import sib`) moves hash.
        (sub / "sib.py").write_text("SIB = 2\n", encoding="utf-8")
        after_rel_dot = declaration_from_class(mod.NestedPkgStrategy).source_hash
        assert after_rel_dot != after_multi

        # Editing parent relative (`from ..shared import shared_val`) moves hash.
        (pkg / "shared.py").write_text("def shared_val():\n    return 99\n", encoding="utf-8")
        after_parent_rel = declaration_from_class(mod.NestedPkgStrategy).source_hash
        assert after_parent_rel != after_rel_dot

        # Editing dotted package module (`import my_pkg_r01.nested.leaf as leaf_mod`) moves hash.
        (sub / "leaf.py").write_text("def leaf():\n    return 42\n", encoding="utf-8")
        after_pkg = declaration_from_class(mod.NestedPkgStrategy).source_hash
        assert after_pkg != after_parent_rel

        # Editing package __init__.py moves hash.
        (pkg / "__init__.py").write_text("PKG_VER = 2\n", encoding="utf-8")
        after_init = declaration_from_class(mod.NestedPkgStrategy).source_hash
        assert after_init != after_pkg
    finally:
        sys.path.remove(str(tmp_path))
        for loaded_name in list(sys.modules):
            if loaded_name == "my_pkg_r01" or loaded_name.startswith(
                ("my_pkg_r01.", "first_r01_helper", "second_r01_helper")
            ):
                sys.modules.pop(loaded_name, None)
