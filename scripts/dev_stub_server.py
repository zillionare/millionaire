"""Standalone development server with a local gateway and fixture-backed market data.

This is the FR-6007 / AC-6008 development launcher.  It runs the real
application against deterministic local doubles *without* enabling the
``QUANTIDE_ENABLE_DEV_STUBS`` switch or importing ``quantide.config.dev_stubs``:

1. start the scriptable gateway stub from ``tests/e2e/support/gateway_stub.py``;
2. replace the default ``tushare`` fetcher with the fixture-backed one from
   ``tests/e2e/support/tushare_stub.py``;
3. seed an isolated, out-of-checkout profile whose persisted ``AppState`` already
   points at the running stub and whose market data comes from the committed
   fixtures;
4. serve the real ``quantide.app_factory.create_app`` application.

Nothing here writes into the source checkout, opens a real gateway, reads a real
Tushare account or starts a system service.  With no directory arguments the
profile and market data live in a fresh temporary root that is deleted on exit;
an explicit directory is only written when it is a fresh empty target or one this
launcher previously created.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import os
import sys
import threading
import time
import webbrowser
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Running ``python scripts/dev_stub_server.py`` puts ``scripts/`` on ``sys.path``
# and an editable/``.pth`` install could resolve another checkout's ``quantide``
# first.  Pin this checkout's root so the launcher always serves its own code.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DEV_ADMIN_USERNAME = "admin"
DEV_ADMIN_PASSWORD = "admin123"
DEV_ADMIN_EMAIL = "dev-stub@localhost"
DEV_TUSHARE_TOKEN = "dev-stub-token"
DEV_GATEWAY_PREFIX = "/qmt"
DEV_GATEWAY_API_KEY = "stub-api-key"
DEFAULT_PORT = 8130
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Jobs that would call a data source at startup; a deterministic profile disables them.
_NETWORK_JOBS = ("daily_bars_sync", "stock_list_sync", "calendar_sync")


class DevStubDestinationError(ValueError):
    """Raised when a target directory is not safe for this launcher to own."""


@dataclass(slots=True)
class DevStubProfile:
    """A running stub pair plus the isolated profile that points at it."""

    gateway: Any
    tushare_patch: Any
    app_config_dir: Path
    data_home: Path

    @property
    def gateway_base_url(self) -> str:
        """Return the stub's HTTP base URL."""
        return str(self.gateway.base_url)

    def stop(self) -> None:
        """Stop the gateway and restore the patched fetcher."""
        try:
            self.tushare_patch.__exit__(None, None, None)
        finally:
            self.gateway.stop()


def _artifact_root() -> Path:
    """Return the out-of-checkout development artifact root."""
    from scripts.artifact_paths import artifact_root

    return artifact_root()


def default_profile_dirs() -> tuple[Path, Path]:
    """Return the reusable launcher-owned profile and market directories."""
    root = _artifact_root() / "dev-stub"
    return root / "profile", root / "market"


def _seed_app_state(data_home: Path, gateway: Any) -> None:
    """Persist an initialized AppState bound to the running stub gateway."""
    from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP
    from quantide.data.models.app_state import AppState
    from quantide.data.sqlite import db

    now = dt.datetime.now()
    state = AppState(
        app_home=str(data_home),
        init_completed=True,
        init_step=WIZARD_FINAL_STEP,
        init_started_at=now,
        init_completed_at=now,
        data_source="tushare",
        data_source_selected=True,
        tushare_token=DEV_TUSHARE_TOKEN,
        epoch=dt.date(2024, 1, 1),
        history_years=1,
        gateway_enabled=True,
        gateway_base_url=str(gateway.base_url),
        gateway_server=str(gateway.host),
        gateway_scheme="http",
        gateway_port=int(gateway.port),
        gateway_api_key=DEV_GATEWAY_API_KEY,
        runtime_mode="paper",
        runtime_broker_adapter="gateway",
    )
    db["app_state"].upsert(state.to_dict(), pk="id")
    db.db.conn.commit()


def _disable_network_jobs() -> None:
    """Disable startup jobs that would otherwise ask a data source for data."""
    from quantide.data.sqlite import db

    if "job_settings" not in db.table_names():
        db["job_settings"].create({"job_id": str, "enabled": int, "updated_at": str}, pk="job_id")
    for job_id in _NETWORK_JOBS:
        db["job_settings"].upsert(
            {"job_id": job_id, "enabled": 0, "updated_at": dt.datetime.now().isoformat()},
            pk="job_id",
        )
    db.db.conn.commit()


def _seed_market(data_home: Path) -> None:
    """Seed the committed fixtures once, reusing an existing market directory."""
    from tests.e2e.support.market_seed import market_data_ready, seed_market_data

    data_home.mkdir(parents=True, exist_ok=True)
    if not market_data_ready(data_home):
        seed_market_data(data_home)


def prepare_profile(app_config_dir: Path, data_home: Path, gateway: Any) -> None:
    """Create or refresh an isolated profile that points at ``gateway``."""
    from quantide.config.paths import get_app_db_path, set_app_config_dir_override
    from quantide.data.sqlite import db
    from quantide.migrations import initialize_v1_profile

    app_config_dir = Path(app_config_dir)
    data_home = Path(data_home)
    _validate_targets(app_config_dir, data_home)
    os.environ["QUANTIDE_CONFIG_HOME"] = str(app_config_dir)
    os.environ["QUANTIDE_DATA_HOME"] = str(data_home)
    set_app_config_dir_override(app_config_dir)
    app_config_dir.mkdir(parents=True, exist_ok=True)
    data_home.mkdir(parents=True, exist_ok=True)
    db_path = get_app_db_path()
    if not db_path.exists():
        initialize_v1_profile(app_config_dir, data_home=data_home)
    db.init(db_path)
    _seed_market(data_home)
    _seed_app_state(data_home, gateway)
    _disable_network_jobs()


def ensure_dev_admin() -> None:
    """Create the documented development administrator when it is missing."""
    from quantide.web.auth.manager import AuthManager

    manager = AuthManager.get_instance()
    if manager is None or manager.user_repo is None:
        raise RuntimeError("auth manager is not initialized; create_app must run first")
    if manager.user_repo.get_by_username(DEV_ADMIN_USERNAME) is None:
        manager.user_repo.create(
            username=DEV_ADMIN_USERNAME,
            email=DEV_ADMIN_EMAIL,
            password=DEV_ADMIN_PASSWORD,
            role="admin",
        )


def build_app(profile: DevStubProfile, *, warm_cache: bool = False) -> Any:
    """Build the real application against the isolated stub profile."""
    from quantide.app_factory import create_app

    app = create_app(
        app_config_dir=profile.app_config_dir,
        enforce_single_instance=False,
        warm_cache=warm_cache,
    )
    ensure_dev_admin()
    return app


@contextlib.contextmanager
def running_dev_stub(
    app_config_dir: Path,
    data_home: Path,
    *,
    prefix: str = DEV_GATEWAY_PREFIX,
) -> Iterator[DevStubProfile]:
    """Start the stub pair and a prepared profile, then tear both down.

    Targets are validated before any quantide import, gateway start or file
    write, so a rejected directory never opens a socket or touches disk.
    """
    app_config_dir = Path(app_config_dir)
    data_home = Path(data_home)
    _validate_targets(app_config_dir, data_home)

    from quantide.config.paths import set_app_config_dir_override
    from tests.e2e.support.gateway_stub import start_gateway_stub
    from tests.e2e.support.tushare_stub import patched_tushare_fetcher

    previous_config_home = os.environ.get("QUANTIDE_CONFIG_HOME")
    previous_data_home = os.environ.get("QUANTIDE_DATA_HOME")
    # Capture and clear the process override so teardown can restore exactly what
    # the caller had before this launcher ran (important for in-process tests).
    previous_override = set_app_config_dir_override(None)
    gateway = start_gateway_stub(prefix=prefix)
    patch = patched_tushare_fetcher()
    patch.__enter__()
    profile = DevStubProfile(
        gateway=gateway,
        tushare_patch=patch,
        app_config_dir=app_config_dir,
        data_home=data_home,
    )
    try:
        prepare_profile(profile.app_config_dir, profile.data_home, gateway)
        yield profile
    finally:
        profile.stop()
        set_app_config_dir_override(previous_override)
        _restore_env("QUANTIDE_CONFIG_HOME", previous_config_home)
        _restore_env("QUANTIDE_DATA_HOME", previous_data_home)


def _restore_env(name: str, previous: str | None) -> None:
    """Restore one environment variable to its pre-launch value."""
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def _open_browser(url: str) -> None:
    """Open the local app once Uvicorn has had time to bind."""
    time.sleep(1.0)
    webbrowser.open(url)


def _resolve_port(port: int | None) -> int:
    """Resolve the listening port from the argument, environment or default."""
    raw = port if port is not None else os.environ.get("QUANTIDE_PORT") or DEFAULT_PORT
    number = int(raw)
    if not 1 <= number <= 65535:
        raise ValueError(f"端口必须在 1..65535 之间，当前为 {number}")
    return number


def _resolve_host(host: str | None) -> str:
    """Keep the development server on loopback unless explicitly overridden."""
    value = str(host or os.environ.get("QUANTIDE_HOST") or "127.0.0.1").strip()
    if value not in LOOPBACK_HOSTS:
        raise ValueError("开发 stub 服务只允许绑定回环地址（127.0.0.1/localhost/::1）")
    return "127.0.0.1" if value == "localhost" else value


def _resolve_dirs(
    profile_dir: str | None, market_dir: str | None, *, ephemeral: bool
) -> tuple[Path, Path, Any]:
    """Return profile/market directories and an optional cleanup handle.

    Validation happens here, before any gateway, database or fixture write.

    * With no explicit directories (or ``--ephemeral``) the launcher uses a fresh
      temporary root and deletes it on exit, so nothing pre-existing is touched.
    * An explicit ``--profile-dir`` / ``--market-dir`` must be a brand-new or empty
      directory outside the checkout, reached without a user symlink ancestor; the
      two targets may not be the same or nested.
    """
    if ephemeral and (profile_dir or market_dir):
        raise DevStubDestinationError("--ephemeral 不能与 --profile-dir/--market-dir 同时使用")
    if not profile_dir and not market_dir:
        return _fresh_temp_dirs()
    default_profile, default_market = default_profile_dirs()
    profile = _resolve_explicit(profile_dir, default_profile, "profile")
    market = _resolve_explicit(market_dir, default_market, "行情")
    _require_empty_target(profile, "profile")
    _require_empty_target(market, "行情")
    _require_separate_roots(profile, market)
    return profile, market, None


def _resolve_explicit(value: str | None, default: Path, label: str) -> Path:
    """Resolve one explicit target, converting checkout refusal to our error."""
    if not value:
        return default
    from quantide.config.output_paths import external_runtime_path

    try:
        return external_runtime_path(value)
    except ValueError as exc:
        raise DevStubDestinationError(f"{label}目录不能位于源码 checkout 内：{value}") from exc


def _fresh_temp_dirs() -> tuple[Path, Path, Any]:
    """Return a fresh temporary profile/market pair plus its cleanup handle."""
    import tempfile

    holder = tempfile.TemporaryDirectory(prefix="millionaire-dev-stub-")
    root = Path(holder.name)
    return root / "profile", root / "market", holder


def _literal_symlink_ancestors(path: Path) -> set[Path]:
    """Return symlinked components of ``path`` as literally spelled (no resolve)."""
    found: set[Path] = set()
    current = Path(path.anchor or "/")
    for part in path.parts[1:]:
        current = current / part
        if current.is_symlink():
            found.add(current)
    return found


def _trusted_symlink_ancestors() -> set[Path]:
    """Symlinked ancestors introduced by the OS temp dir or artifact root.

    On macOS ``/var`` is a symlink to ``/private/var`` and ``tempfile.gettempdir``
    returns the ``/var`` spelling, so those alias components must be tolerated.
    Any other symlink in the path is a user redirection and is rejected.
    """
    import tempfile

    trusted = _literal_symlink_ancestors(Path(tempfile.gettempdir()))
    trusted |= _literal_symlink_ancestors(_artifact_root())
    return trusted


def _require_no_foreign_symlink(directory: Path, label: str) -> None:
    """Reject a target reached through a user-controlled symlinked ancestor."""
    foreign = _literal_symlink_ancestors(directory) - _trusted_symlink_ancestors()
    if foreign:
        rendered = ", ".join(str(item) for item in sorted(foreign))
        raise DevStubDestinationError(f"{label}目录经过符号链接祖先，拒绝写入：{rendered}")


def _require_outside_checkout(directory: Path, label: str) -> None:
    """Reject any target inside the source checkout, including via symlinks."""
    from quantide.config.output_paths import external_runtime_path

    try:
        external_runtime_path(directory)
    except ValueError as exc:
        raise DevStubDestinationError(f"{label}目录不能位于源码 checkout 内：{directory}") from exc


def _require_empty_target(directory: Path, label: str) -> None:
    """Reject a target that is not a fresh, empty directory.

    Only brand-new or empty directories are written.  Reusing a populated
    directory is intentionally unsupported: there is no general credential or
    ownership system here, so the safe rule is "empty only".
    """
    _require_outside_checkout(directory, label)
    _require_no_foreign_symlink(directory, label)
    if not directory.exists():
        return
    if not directory.is_dir():
        raise DevStubDestinationError(f"{label}目标不是目录：{directory}")
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        raise DevStubDestinationError(f"{label}目录无法读取：{directory}（{exc}）") from exc
    if entries:
        raise DevStubDestinationError(
            f"{label}目录已存在且非空，拒绝写入：{directory}。"
            "请改用全新空目录，或省略该参数使用临时开发目录。"
        )


def _require_separate_roots(profile: Path, market: Path) -> None:
    """Reject identical or nested profile/market roots, including via symlinks."""
    profile_resolved = profile.resolve()
    market_resolved = market.resolve()
    if (
        profile_resolved == market_resolved
        or profile_resolved.is_relative_to(market_resolved)
        or market_resolved.is_relative_to(profile_resolved)
    ):
        raise DevStubDestinationError(f"profile 与行情目录不能相同或互相嵌套：{profile} / {market}")


def _validate_targets(app_config_dir: Path, data_home: Path) -> None:
    """Reject unsafe targets without writing anything.

    The single gate both the CLI and the programmatic entry point share.  It
    checks the checkout boundary, user symlink ancestors, emptiness and
    root separation for *both* targets, and runs before ``db.init``, fixture
    seeding or the gateway stub starts, so a rejected target leaves every file
    byte-for-byte untouched.
    """
    _require_empty_target(Path(app_config_dir), "profile")
    _require_empty_target(Path(data_home), "行情")
    _require_separate_roots(Path(app_config_dir), Path(data_home))


def _parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Run the real Millionaire app against a local gateway stub and "
            "fixture-backed Tushare data, without the production dev-stub switch."
        ),
        epilog=(
            "With no directory arguments the launcher uses a fresh temporary profile and "
            "market directory and deletes them on exit. An explicit --profile-dir / "
            "--market-dir must be a brand-new or empty directory outside the checkout; "
            "populated directories, symlinked targets and in-checkout paths are refused."
        ),
    )
    parser.add_argument("--port", type=int, default=None, help="loopback port (default 8130)")
    parser.add_argument("--host", default=None, help="loopback host (default 127.0.0.1)")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="open a browser")
    parser.add_argument(
        "--no-browser", dest="open_browser", action="store_false", help="never open a browser"
    )
    parser.add_argument(
        "--profile-dir", default=None, help="brand-new or empty app profile directory"
    )
    parser.add_argument(
        "--market-dir", default=None, help="brand-new or empty market data directory"
    )
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="force a fresh temporary profile and delete it on exit (the default)",
    )
    parser.set_defaults(open_browser=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the development server until interrupted."""
    args = _parser().parse_args(argv)
    host = _resolve_host(args.host)
    port = _resolve_port(args.port)
    try:
        profile_dir, market_dir, cleanup = _resolve_dirs(
            args.profile_dir, args.market_dir, ephemeral=args.ephemeral
        )
    except DevStubDestinationError as exc:
        print(f"拒绝启动：{exc}", file=sys.stderr)
        return 2
    try:
        with running_dev_stub(profile_dir, market_dir) as profile:
            app = build_app(profile)
            if args.open_browser:
                threading.Thread(
                    target=_open_browser, args=(f"http://127.0.0.1:{port}",), daemon=True
                ).start()
            import uvicorn

            uvicorn.run(app, host=host, port=port)
    finally:
        if cleanup is not None:
            cleanup.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
