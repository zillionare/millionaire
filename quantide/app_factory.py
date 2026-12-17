"""Application factory for Quantide."""

# Import order is intentional: local asset headers are configured before page
# modules load.
# ruff: noqa: E402

from __future__ import annotations

import atexit
import contextlib
import os
import sqlite3
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fasthtml.common import Mount, Route
from fasthtml.core import FastHTML
from loguru import logger
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from quantide.config.branding import get_branding, get_runtime_edition
from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import (
    get_app_config_dir,
    get_pid_file_path,
    normalize_data_home,
    set_app_config_dir_override,
)
from quantide.config.settings import get_data_home
from quantide.core.errors import BaseTradeError
from quantide.core.runtime import RuntimeBootstrap, RuntimeContext
from quantide.data import init_data
from quantide.data.schema_guard import StorageInspection, StorageState
from quantide.data.sqlite import db
from quantide.migrations.startup import (
    DATABASE_FILE_NAME,
    StartupProfile,
    StartupStorageError,
    inspect_open_startup_profile,
    inspect_startup_profile,
)
from quantide.service.health import HealthSnapshot, build_health_snapshot
from quantide.service.lifecycle import application_lifespan, recover_interrupted_tasks
from quantide.service.registry import BrokerRegistry
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.application import RouteRegistrar, fast_app
from quantide.web.auth.guard import AuthGuard
from quantide.web.auth.manager import AuthManager
from quantide.web.middleware import BrokerRegistryMiddleware, exception_handler
from quantide.web.middleware_feature import FeatureCheckMiddleware
from quantide.web.middleware_init import InitCheckMiddleware
from quantide.web.session_data import SessionData
from quantide.web.static_assets import CachedStaticFiles
from quantide.web.theme import AppTheme


def _check_single_instance(pid_path: Path | None = None, *, publish_pid: bool = True) -> Any:
    """Use an OS lock so stale/reused PIDs cannot block recovery after shutdown."""
    from quantide.core.instance_guard import acquire_instance_guard

    return acquire_instance_guard(
        pid_path or get_pid_file_path(),
        get_branding().product_name,
        publish_pid=publish_pid,
    )


def _initialization_profile() -> StartupProfile:
    """Read the startup storage decision without creating the config home."""
    config_home = get_app_config_dir()
    db_path = config_home / DATABASE_FILE_NAME
    # An embedded/test caller may create another app in the same process while
    # the singleton still holds this exact database. Reuse is only allowed after
    # the live connection itself proves CURRENT: its real database path, applied
    # history, checksums, frozen schema and both paired manifests. Merely having
    # called ``db.init`` or matching a path is not evidence and must not bypass
    # the guard.
    try:
        live = db.db.conn if db.is_initialized_for(db_path) and db_path.is_file() else None
    except (RuntimeError, ValueError, sqlite3.Error):
        live = None
    if live is not None:
        return inspect_open_startup_profile(live, config_home, db_path=db_path)
    return inspect_startup_profile(config_home, db_path=db_path)


def _normalized_data_home(value: str | Path | None) -> Path:
    """Normalize a configured data home for an identity comparison."""
    try:
        return Path(normalize_data_home(value)).resolve()
    except (OSError, ValueError) as error:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "无法规范化已配置的数据目录，拒绝启动",
            stage="data_home",
        ) from error


def _verified_business_data_home(profile: StartupProfile) -> Path | None:
    """Return the data home business code will use, or ``None`` for the wizard.

    The startup guard's decision is authoritative. An initialized business
    instance may only continue when the effective settings data home resolves
    to the same directory that the guard validated. A mismatch is refused here,
    before ``init_data`` and before the runtime/bootstrap/background work, and
    the persisted AppState is never rewritten.
    """
    if not profile.initialized:
        return None
    if profile.data_home is None:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "启动校验未确定数据目录，拒绝启动业务运行时",
            stage="data_home",
        )
    verified = _normalized_data_home(profile.data_home)
    try:
        effective_value = get_data_home()
    except (OSError, ValueError) as error:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "无法读取已配置的数据目录，拒绝启动业务运行时",
            stage="data_home",
        ) from error
    effective = _normalized_data_home(effective_value)
    if effective != verified:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "业务数据目录与启动校验的数据目录不一致，拒绝启动",
            stage="data_home",
        )
    return verified


def _initialize_app_database(profile: StartupProfile | None = None) -> Path:
    """Open the app database only after the startup storage guard accepts it.

    An existing profile must be a complete, strictly ``CURRENT`` v1 profile and
    is opened through the no-DDL path. A provably empty config home keeps the
    existing fresh entry, which now creates a same-directory v1 profile before
    opening the database. No write connection is made for a refused profile.
    """
    db_path, _inspection = _startup_storage(profile)
    return db_path


def _startup_storage(
    profile: StartupProfile | None = None,
) -> tuple[Path, StorageInspection]:
    """Open the accepted profile and return its post-verification inspection.

    The returned inspection is always the strict, checksum-verified ``CURRENT``
    result: either the existing profile decision or the explicit post-creation
    re-check for a fresh profile. A fresh decision's pre-creation ``MISSING``
    inspection is never used as evidence.
    """
    from quantide.migrations.initialize import ProfileInitError, initialize_v1_profile

    decision = profile if profile is not None else _initialization_profile()
    inspection = decision.inspection
    try:
        if decision.fresh:
            # A fresh decision means no database or manifest residue. The
            # config home itself may be absent; creating it here matches the
            # old bootstrap, and the initializer still refuses any unexpected
            # content it finds.
            config_home = external_runtime_path(decision.config_home)
            config_home.mkdir(mode=0o700, parents=True, exist_ok=True)
            initialized = initialize_v1_profile(config_home)
            inspection = initialized.inspection
        if not isinstance(inspection, StorageInspection):
            raise StartupStorageError(
                StorageState.UNKNOWN,
                "启动校验未返回完整存储结论，拒绝继续启动",
                stage="verify",
            )
        if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
            raise StartupStorageError(
                inspection.state,
                inspection.detail or "启动校验结论不是严格 CURRENT",
                stage="verify",
                inspection=inspection,
            )
        db.open_existing(decision.db_path)
    except ValueError as error:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "配置目录必须位于源码树之外，拒绝启动",
            stage="path",
        ) from error
    except FileNotFoundError as error:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "数据库在只读检查后消失，拒绝隐式创建",
            stage="database",
        ) from error
    except sqlite3.DatabaseError as error:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "无法以读写方式打开已校验的数据库，拒绝继续启动",
            stage="database",
        ) from error
    except ProfileInitError as error:
        raise StartupStorageError(
            StorageState(str(error.state)),
            error.detail,
            stage=error.stage,
            inspection=error.inspection,
        ) from error
    return decision.db_path, inspection


def _health_response(request: Request) -> JSONResponse:
    snapshot = getattr(request.app.state, "health", None)
    if not isinstance(snapshot, HealthSnapshot):
        # No verified startup snapshot exists: fail closed without inventing
        # CURRENT versions or probing storage from a request.
        snapshot = build_health_snapshot(None, startup_failed=True, business_ready=False)
    payload = snapshot.payload(pid=os.getpid(), edition=get_runtime_edition())
    return JSONResponse(payload, status_code=snapshot.http_status)


def _bind_session_key(app: FastHTML, secret: str, visited: set[int] | None = None) -> None:
    """Use the root profile's session key across its mounted page applications."""
    visited = set() if visited is None else visited
    if id(app) in visited:
        return
    visited.add(id(app))
    for middleware in getattr(app, "user_middleware", []):
        if middleware.cls is SessionMiddleware:
            middleware.kwargs["secret_key"] = secret
    if hasattr(app, "middleware_stack"):
        app.middleware_stack = None
    for route in getattr(app, "routes", []):
        if isinstance(route, Mount):
            _bind_session_key(route.app, secret, visited)


def _rebind_runtime_stores(db_path: Path) -> None:
    """Rebind process singletons to this factory's app database."""
    from quantide.service.model_store import model_store
    from quantide.service.strategy_signals import rebind_default
    from quantide.service.strategy_tracking import tracking_store

    tracking_store.rebind(db_path)
    rebind_default(db_path)
    model_store.rebind(db_path.parent / "models")


#: Surface name -> (module path, attribute). Imported lazily so importing this
#: module never constructs a FastHTML sub-app or writes the session key.
_WEB_SURFACES: tuple[tuple[str, str, str], ...] = (
    ("kline_router", "quantide.web.apis.analysis.kline", "app"),
    ("search_router", "quantide.web.apis.analysis.search", "app"),
    ("broker_api_app", "quantide.web.apis.broker", "app"),
    ("accounts_app", "quantide.web.pages.accounts", "accounts_app"),
    ("analysis_handler", "quantide.web.pages.analysis", "analysis_handler"),
    ("attribution_app", "quantide.web.pages.attribution", "attribution_app"),
    ("data_calendar_app", "quantide.web.pages.data_calendar", "data_calendar_app"),
    ("data_db_app", "quantide.web.pages.data_db", "data_db_app"),
    ("data_market_app", "quantide.web.pages.data_market", "data_market_app"),
    ("data_stocks_app", "quantide.web.pages.data_stocks", "data_stocks_app"),
    ("factor_app", "quantide.web.pages.factors", "factor_app"),
    ("factors_studio_app", "quantide.web.pages.factors_studio", "factors_studio_app"),
    ("history_orders_list", "quantide.web.pages.history_orders", "history_orders_list"),
    ("history_positions_list", "quantide.web.pages.history_positions", "history_positions_list"),
    ("history_trades_list", "quantide.web.pages.history_trades", "history_trades_list"),
    ("home_app", "quantide.web.pages.home", "home_app"),
    ("init_wizard", "quantide.web.pages.init_wizard", "init_wizard"),
    ("init_wizard_app", "quantide.web.pages.init_wizard", "init_wizard_app"),
    ("live_app", "quantide.web.pages.live", "live_app"),
    ("optimize_page", "quantide.web.pages.optimize", "optimize_page"),
    ("paper_app", "quantide.web.pages.paper", "paper_app"),
    ("strategy_app", "quantide.web.pages.strategy", "strategy_app"),
    ("system_ai_app", "quantide.web.pages.system.ai", "system_ai_app"),
    ("system_calendar_app", "quantide.web.pages.system.calendar", "system_calendar_app"),
    ("system_datasource_app", "quantide.web.pages.system.datasource", "system_datasource_app"),
    ("system_directories_app", "quantide.web.pages.system.directories", "system_directories_app"),
    (
        "system_factor_budget_app",
        "quantide.web.pages.system.factor_budget",
        "system_factor_budget_app",
    ),
    ("system_gateway_app", "quantide.web.pages.system.gateway", "system_gateway_app"),
    ("system_jobs_app", "quantide.web.pages.system.jobs", "system_jobs_app"),
    ("system_market_app", "quantide.web.pages.system.market", "system_market_app"),
    ("system_network_app", "quantide.web.pages.system.network", "system_network_app"),
    ("system_realtime_app", "quantide.web.pages.system.realtime", "system_realtime_app"),
    ("system_risk_events_app", "quantide.web.pages.system.risk_events", "system_risk_events_app"),
    (
        "system_risk_extensions_app",
        "quantide.web.pages.system.risk_extensions",
        "system_risk_extensions_app",
    ),
    (
        "system_runtime_monitor_app",
        "quantide.web.pages.system.runtime_monitor",
        "system_runtime_monitor_app",
    ),
    ("system_stocks_app", "quantide.web.pages.system.stocks", "system_stocks_app"),
    ("toggle_tracking", "quantide.web.pages.tracking", "toggle_tracking"),
    ("tracking_page", "quantide.web.pages.tracking", "tracking_page"),
    ("trade_lightning_clear", "quantide.web.pages.trade_lightning", "trade_lightning_clear"),
    (
        "trade_lightning_clear_modal",
        "quantide.web.pages.trade_lightning",
        "trade_lightning_clear_modal",
    ),
    ("trade_lightning_create", "quantide.web.pages.trade_lightning", "trade_lightning_create"),
    (
        "trade_lightning_create_modal",
        "quantide.web.pages.trade_lightning",
        "trade_lightning_create_modal",
    ),
    ("trade_lightning_delete", "quantide.web.pages.trade_lightning", "trade_lightning_delete"),
    (
        "trade_lightning_delete_modal",
        "quantide.web.pages.trade_lightning",
        "trade_lightning_delete_modal",
    ),
    (
        "trade_lightning_edit_modal",
        "quantide.web.pages.trade_lightning",
        "trade_lightning_edit_modal",
    ),
    ("trade_lightning_execute", "quantide.web.pages.trade_lightning", "trade_lightning_execute"),
    ("trade_lightning_search", "quantide.web.pages.trade_lightning", "trade_lightning_search"),
    ("trade_lightning_update", "quantide.web.pages.trade_lightning", "trade_lightning_update"),
    ("trade_main_page", "quantide.web.pages.trade_main", "trade_main_page"),
    ("cancel_order_trade", "quantide.web.pages.trade_main", "cancel_order_trade"),
    ("place_order_trade", "quantide.web.pages.trade_main", "place_order_trade"),
    ("search_trade_assets", "quantide.web.pages.trade_main", "search_trade_assets"),
    ("restart_paused_runtime", "quantide.web.pages.trade_main", "restart_paused_runtime"),
    ("set_active_account", "quantide.web.pages.trade_main", "set_active_account"),
    ("trade_asset_stats", "quantide.web.pages.trade_main", "trade_asset_stats"),
    ("trade_live_quote", "quantide.web.pages.trade_main", "trade_live_quote"),
    ("trade_orders_refresh", "quantide.web.pages.trade_main", "trade_orders_refresh"),
    ("trade_positions_refresh", "quantide.web.pages.trade_main", "trade_positions_refresh"),
)


_SURFACES = SimpleNamespace()


@lru_cache(maxsize=1)
def _load_web_surfaces() -> SimpleNamespace:
    """Import page applications only after the startup lock is held.

    Page modules construct their FastHTML sub-apps (and therefore the durable
    session key) at import time. Importing this module must not write to the
    profile, so these imports are deferred until ``_create_app_impl`` runs
    under the instance lock, or explicitly without it in the no-lock test path.
    """
    import importlib

    values: dict[str, Any] = {}
    for name, module_path, attribute in _WEB_SURFACES:
        values[name] = getattr(importlib.import_module(module_path), attribute)
    global _SURFACES
    _SURFACES = SimpleNamespace(**values)
    return _SURFACES


def _mounted_page_apps() -> tuple[FastHTML, ...]:
    """Return the page apps that receive runtime/root references."""
    surfaces = _load_web_surfaces()
    return (
        surfaces.broker_api_app,
        surfaces.home_app,
        surfaces.live_app,
        surfaces.strategy_app,
        surfaces.accounts_app,
        surfaces.data_calendar_app,
        surfaces.data_db_app,
        surfaces.data_market_app,
        surfaces.data_stocks_app,
        surfaces.factor_app,
        surfaces.factors_studio_app,
        surfaces.init_wizard_app,
        surfaces.system_ai_app,
        surfaces.system_calendar_app,
        surfaces.system_datasource_app,
        surfaces.system_directories_app,
        surfaces.system_factor_budget_app,
        surfaces.system_gateway_app,
        surfaces.system_jobs_app,
        surfaces.system_market_app,
        surfaces.system_realtime_app,
        surfaces.system_risk_events_app,
        surfaces.system_risk_extensions_app,
        surfaces.system_runtime_monitor_app,
        surfaces.system_stocks_app,
    )


def _attach_runtime_to_app_states(runtime: RuntimeContext) -> None:
    """Attach the effective runtime to all mounted app states."""
    for mounted_app in _mounted_page_apps():
        mounted_app.state.runtime = runtime


def _attach_root_app_to_app_states(root_app: FastHTML) -> None:
    """Expose the root app to mounted sub-apps for post-init runtime refresh."""
    for mounted_app in _mounted_page_apps():
        mounted_app.state.root_app = root_app


def _redirect_preserving_query(req: Request, target: str) -> RedirectResponse:
    """重定向并保留 query string（避免丢失 account_id）。"""
    query = getattr(getattr(req, "url", None), "query", "") or ""
    destination = f"{target}?{query}" if query else target
    return RedirectResponse(destination, status_code=303)


def _bootstrap_application_runtime(
    enforce_single_instance: bool,
    data_home: Path | None,
) -> tuple[Any, BrokerRegistry, str]:
    """Initialize the optional runtime without blocking wizard startup on errors.

    ``data_home`` is the already verified startup decision. Business startup
    never re-reads the settings to choose a different directory; a ``None``
    value means initialization is not complete and the wizard owns the app.
    """
    runtime: Any = None
    reg = BrokerRegistry()
    try:
        if data_home is None:
            return runtime, reg, ""
        init_data(data_home, init_db=False)
        runtime = RuntimeBootstrap().bootstrap()
        reg = runtime.registry
        strategy_runtime_manager.bootstrap_from_runtime(runtime)
    except Exception as exc:
        logger.warning(f"应用运行时初始化失败，将进入初始化向导模式: {exc}")
        return runtime, reg, str(exc)
    return runtime, reg, ""


_DATABASE_ATEXIT_REGISTERED = False


def _shutdown_process_databases() -> None:
    """Close auth and app SQLite handles in order so WAL sidecars merge on exit."""
    auth = AuthManager.get_instance()
    if auth is not None:
        with contextlib.suppress(Exception):
            auth.close()
    with contextlib.suppress(Exception):
        db.close()


def _register_database_atexit() -> None:
    global _DATABASE_ATEXIT_REGISTERED
    if not _DATABASE_ATEXIT_REGISTERED:
        atexit.register(_shutdown_process_databases)
        _DATABASE_ATEXIT_REGISTERED = True


def _bind_auth_database(auth: AuthManager, db_path: Path) -> None:
    """Bind the auth process singleton to this factory's config database."""
    _register_database_atexit()
    auth_db_path = Path(auth.auth_db.db_path).expanduser()
    if auth_db_path != db_path.expanduser():
        auth.rebind_database(str(db_path))


def create_app(
    app_config_dir: str | Path | None = None,
    enforce_single_instance: bool = True,
    warm_cache: bool = False,
) -> FastHTML:
    """Create a Quantide web application.

    The read-only storage decision is made before the instance lock creates any
    app-owned scaffolding. When single-instance enforcement is enabled, the
    same kernel lock the running service holds is then acquired before the first
    writable SQLite open, session-key/directory creation, task recovery or
    extension initialization, and the storage decision is repeated under it.
    A refused startup releases only the lock and files this call created.

    Args:
        app_config_dir: 应用运行时配置目录，用于 sqlite、pid 等持久化文件。
        enforce_single_instance: 是否执行单实例检查。
        warm_cache: 启动后是否在后台预热首个登录页的缓存；测试与嵌入式实例默认关闭。
    """
    set_app_config_dir_override(app_config_dir)
    if not enforce_single_instance:
        return _create_app_impl(
            app_config_dir=app_config_dir,
            enforce_single_instance=False,
            warm_cache=warm_cache,
        )
    # Read-only precheck: an incompatible or unknown profile is refused before
    # the lock creates even an empty app-owned lock file.
    _initialization_profile()
    from quantide.core.instance_guard import live_guard, release_instance_guard

    pid_path = get_app_config_dir() / ".quantide.pid"
    already_held = live_guard(pid_path) is not None
    guard = _check_single_instance(pid_path, publish_pid=False)
    try:
        app = _create_app_impl(
            app_config_dir=app_config_dir,
            enforce_single_instance=True,
            warm_cache=warm_cache,
        )
        # The diagnostic PID is published only after the post-lock checks pass.
        guard.publish_pid()
        return app
    except BaseException:
        if not already_held:
            release_instance_guard(pid_path)
        raise


def _create_app_impl(
    app_config_dir: str | Path | None = None,
    enforce_single_instance: bool = True,
    warm_cache: bool = False,
) -> FastHTML:
    set_app_config_dir_override(app_config_dir)
    # Decide whether the present storage may be opened before any write
    # connection, WAL switch, auth table, task recovery or extension load.
    # A refused profile raises here and leaves every file untouched. The same
    # decision is carried to the runtime boundary instead of being recomputed.
    profile = _initialization_profile()
    db_path, storage_inspection = _startup_storage(profile)
    # Page modules build their FastHTML sub-apps (and the durable session key)
    # at import time. They are imported only now: after the startup storage
    # decision passed, and, when enforced, after the instance lock was acquired
    # by ``create_app``. A refused startup therefore writes no session key.
    _load_web_surfaces()
    # InitWizardService is also a singleton and caches AppState.  A new app
    # config directory must read its own state before the first worker-thread
    # request, rather than inheriting the previous app's cached object.
    _SURFACES.init_wizard.reset_state_cache()
    # Refuse an initialized business instance whose effective data home is not
    # the one the startup guard just verified. This happens before task
    # recovery, market-data initialization or any runtime/background work, and
    # it never migrates data or rewrites the persisted AppState.
    business_data_home = _verified_business_data_home(profile)
    # These singletons are imported before create_app() is called. Rebind them
    # after the per-test/per-instance config directory is selected so durable
    # next-open intents and model artifacts use this app's database. The signal
    # store only records a destination here; its table is created on the first
    # signal read/write, outside matching and replay paths.
    _rebind_runtime_stores(db_path)
    recover_interrupted_tasks()
    from quantide.providers.risk_extensions import load_risk_extensions

    load_risk_extensions()

    runtime, reg, startup_error = _bootstrap_application_runtime(
        enforce_single_instance, business_data_home
    )

    auth = AuthManager(
        db_path=str(db_path),
        config={
            "login_path": "/auth/login",
            "public_paths": ["/init-wizard", r"/init-wizard/.*", "/api/health"],
        },
    )
    # AuthManager is a process singleton, while the factory supports isolated
    # app config directories (notably for tests and embedded app instances).
    # Rebind before registering middleware/routes so a request handled by an
    # ASGI worker cannot use the connection from an earlier app.
    _bind_auth_database(auth, db_path)

    app, rt = fast_app(
        lifespan=application_lifespan,
        hdrs=AppTheme.headers(),
        before=auth.create_beforeware(),
        middleware=[
            # Vendor bundles are ~4 MB uncompressed; HTML and JSON shrink too.
            Middleware(GZipMiddleware, minimum_size=1024),
            Middleware(InitCheckMiddleware),
            Middleware(FeatureCheckMiddleware),
            Middleware(BrokerRegistryMiddleware, registry=reg),
        ],
        exception_handlers={
            Exception: exception_handler,
            BaseTradeError: exception_handler,
        },
        routes=[
            Route("/api/health", _health_response, methods=["GET"]),
            Mount(
                "/static",
                CachedStaticFiles(
                    directory=str(Path(__file__).resolve().parent / "web" / "static")
                ),
                name="static",
            ),
            Route(
                "/init-wizard",
                lambda req: RedirectResponse(
                    f"/init-wizard/?{req.url.query}" if req.url.query else "/init-wizard/"
                ),
            ),
            Mount("/init-wizard", _SURFACES.init_wizard_app),
            Route(
                "/login",
                lambda req: RedirectResponse("/auth/login", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/login/",
                lambda req: RedirectResponse("/auth/login", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/system",
                lambda req: RedirectResponse("/system/calendar", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/system/",
                lambda req: RedirectResponse("/system/calendar", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/live",
                lambda req: _redirect_preserving_query(req, "/trade/live/"),
                methods=["GET"],
            ),
            Route(
                "/live/",
                lambda req: _redirect_preserving_query(req, "/trade/live/"),
                methods=["GET"],
            ),
            Route(
                "/papertrade",
                lambda req: _redirect_preserving_query(req, "/trade/paper/"),
                methods=["GET"],
            ),
            Route(
                "/papertrade/",
                lambda req: _redirect_preserving_query(req, "/trade/paper/"),
                methods=["GET"],
            ),
            Route(
                "/trade/simulation",
                lambda req: _redirect_preserving_query(req, "/trade/paper/"),
                methods=["GET"],
            ),
            Route(
                "/trade/live",
                lambda req: _redirect_preserving_query(req, "/trade/live/"),
                methods=["GET"],
            ),
            Route(
                "/trade/paper",
                lambda req: _redirect_preserving_query(req, "/trade/paper/"),
                methods=["GET"],
            ),
            Mount("/home", _SURFACES.home_app),
            Mount("/trade/live", _SURFACES.live_app),
            Mount("/trade/paper", _SURFACES.paper_app),
            Route("/trade/positions/history", _SURFACES.history_positions_list, methods=["GET"]),
            Route("/trade/orders/history", _SURFACES.history_orders_list, methods=["GET"]),
            Route("/trade/records/history", _SURFACES.history_trades_list, methods=["GET"]),
            Route("/trade", _SURFACES.trade_main_page),
            Route("/trade/", _SURFACES.trade_main_page),
            Route("/trade/positions", _SURFACES.trade_positions_refresh, methods=["GET"]),
            Route("/trade/orders", _SURFACES.trade_orders_refresh, methods=["GET"]),
            Route("/trade/search", _SURFACES.search_trade_assets, methods=["GET"]),
            Route("/trade/lightning/search", _SURFACES.trade_lightning_search, methods=["GET"]),
            Route("/trade/asset-stats", _SURFACES.trade_asset_stats, methods=["GET"]),
            Route("/trade/live-quote", _SURFACES.trade_live_quote, methods=["GET"]),
            Route("/trade/order", _SURFACES.place_order_trade, methods=["POST"]),
            Route("/tracking/{portfolio_id}", _SURFACES.tracking_page, methods=["GET"]),
            Route("/tracking/{portfolio_id}/toggle", _SURFACES.toggle_tracking, methods=["POST"]),
            Route("/trade/cancel/{qtoid}", _SURFACES.cancel_order_trade, methods=["POST"]),
            Route(
                "/trade/lightning/{portfolio_id:str}/create-modal",
                _SURFACES.trade_lightning_create_modal,
                methods=["GET"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/create",
                _SURFACES.trade_lightning_create,
                methods=["POST"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/clear-modal",
                _SURFACES.trade_lightning_clear_modal,
                methods=["GET"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/clear",
                _SURFACES.trade_lightning_clear,
                methods=["POST"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/{asset:str}/edit-modal",
                _SURFACES.trade_lightning_edit_modal,
                methods=["GET"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/{asset:str}/update",
                _SURFACES.trade_lightning_update,
                methods=["POST"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/{asset:str}/delete-modal",
                _SURFACES.trade_lightning_delete_modal,
                methods=["GET"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/{asset:str}/delete",
                _SURFACES.trade_lightning_delete,
                methods=["POST"],
            ),
            Route(
                "/trade/lightning/{portfolio_id:str}/{asset:str}/execute",
                _SURFACES.trade_lightning_execute,
                methods=["POST"],
            ),
            Route("/system/accounts", lambda req: RedirectResponse("/system/accounts/")),
            Mount("/system/accounts", _SURFACES.accounts_app),
            Route("/strategy", lambda req: RedirectResponse("/strategy/")),
            Route(
                "/strategy/live",
                lambda req: RedirectResponse("/trade/live/", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/strategy/live/",
                lambda req: RedirectResponse("/trade/live/", status_code=303),
                methods=["GET"],
            ),
            Mount("/strategy", _SURFACES.strategy_app),
            Route(
                "/factors",
                lambda req: RedirectResponse("/factors/", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/factors/studio",
                lambda req: RedirectResponse("/factors/studio/", status_code=303),
                methods=["GET"],
            ),
            Mount("/factors/studio", _SURFACES.factors_studio_app),
            Mount("/factors", _SURFACES.factor_app),
            Mount("/attribution", _SURFACES.attribution_app),
            Route("/analysis", _SURFACES.analysis_handler, methods=["GET"]),
            Mount("/broker", _SURFACES.broker_api_app),
            Mount("/api/v1/kline", _SURFACES.kline_router),
            Mount("/api/v1/search", _SURFACES.search_router),
            Route(
                "/data/calendar",
                lambda req: _redirect_preserving_query(req, "/data/calendar/"),
                methods=["GET"],
            ),
            Route(
                "/data/market",
                lambda req: _redirect_preserving_query(req, "/data/market/"),
                methods=["GET"],
            ),
            Route(
                "/data/stocks",
                lambda req: _redirect_preserving_query(req, "/data/stocks/"),
                methods=["GET"],
            ),
            Route(
                "/data/db",
                lambda req: _redirect_preserving_query(req, "/data/db/"),
                methods=["GET"],
            ),
            Mount("/data/calendar", _SURFACES.data_calendar_app),
            Mount("/data/market", _SURFACES.data_market_app),
            Mount("/data/stocks", _SURFACES.data_stocks_app),
            Mount("/data/db", _SURFACES.data_db_app),
            Route(
                "/system/calendar",
                lambda req: RedirectResponse("/system/calendar/", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/system/stocks",
                lambda req: RedirectResponse("/system/stocks/", status_code=303),
                methods=["GET"],
            ),
            Route(
                "/system/market",
                lambda req: _redirect_preserving_query(req, "/system/market/"),
                methods=["GET"],
            ),
            Mount("/system/calendar", _SURFACES.system_calendar_app),
            Mount("/system/stocks", _SURFACES.system_stocks_app),
            Mount("/system/market", _SURFACES.system_market_app),
            Route(
                "/system/realtime",
                lambda req: RedirectResponse("/system/realtime/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/realtime", _SURFACES.system_realtime_app),
            Route(
                "/system/jobs",
                lambda req: RedirectResponse("/system/jobs/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/jobs", _SURFACES.system_jobs_app),
            Route(
                "/system/gateway",
                lambda req: RedirectResponse("/system/gateway/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/gateway", _SURFACES.system_gateway_app),
            Route(
                "/system/datasource",
                lambda req: RedirectResponse("/system/datasource/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/datasource", _SURFACES.system_datasource_app),
            Route(
                "/system/network",
                lambda req: RedirectResponse("/system/network/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/network", _SURFACES.system_network_app),
            Route(
                "/system/directories",
                lambda req: RedirectResponse("/system/directories/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/directories", _SURFACES.system_directories_app),
            Route(
                "/system/factor-budget",
                lambda req: RedirectResponse("/system/factor-budget/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/factor-budget", _SURFACES.system_factor_budget_app),
            Route(
                "/system/ai",
                lambda req: RedirectResponse("/system/ai/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/ai", _SURFACES.system_ai_app),
            Route(
                "/system/risk-events",
                lambda req: RedirectResponse("/system/risk-events/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/risk-events", _SURFACES.system_risk_events_app),
            Route(
                "/system/risk-extensions",
                lambda req: RedirectResponse("/system/risk-extensions/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/risk-extensions", _SURFACES.system_risk_extensions_app),
            Route(
                "/system/runtime-monitor",
                lambda req: RedirectResponse("/system/runtime-monitor/", status_code=303),
                methods=["GET"],
            ),
            Mount("/system/runtime-monitor", _SURFACES.system_runtime_monitor_app),
            Mount("/", _SURFACES.home_app),
        ],
    )

    app.user_middleware.append(Middleware(AuthGuard, auth=auth))
    auth.initialize(app, prefix="/auth")
    _bind_session_key(app, app.secret_key)
    app.state.runtime = runtime
    app.state.startup_error = startup_error
    app.state.health = build_health_snapshot(
        storage_inspection,
        startup_failed=bool(startup_error),
        business_ready=profile.initialized,
    )
    app.state.warm_cache = warm_cache
    app.state.enforce_single_instance = enforce_single_instance
    app.state.strategy_runtime_manager = strategy_runtime_manager
    app.state.app_config_dir = get_app_config_dir()
    app.state.auth_manager = auth
    _attach_root_app_to_app_states(app)
    _attach_runtime_to_app_states(runtime)

    _register_trade_routes(rt)
    return app


def _register_trade_routes(rt: RouteRegistrar) -> None:
    @rt("/trade/set-active", methods=["POST"])
    async def trade_set_active(req: Request, session: SessionData) -> Any:
        return _SURFACES.set_active_account(req)

    @rt("/trade/restart-runtime", methods=["POST"])
    async def trade_restart_runtime(req: Request) -> Any:
        return await _SURFACES.restart_paused_runtime(req)


__all__ = ["create_app"]
