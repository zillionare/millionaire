#!/usr/bin/env python3

"""Main application entry point for the Quantide system."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fasthtml.common import serve

APP_IMPORT_PATH = f"{Path(__file__).resolve().parent.name}.app"


def _guard_storage(
    app_config_dir: str | Path | None,
    *,
    enforce_single_instance: bool,
) -> tuple[Any, bool]:
    """Run the read-only gate, then take the lifetime instance lock.

    Page modules create their FastHTML sub-apps at import time, which writes the
    session key into the config directory. The read-only storage decision runs
    first, so an incompatible or unknown profile is refused without creating
    anything. When single-instance enforcement is enabled, the same kernel lock
    the running service holds is acquired before those page imports and before
    the factory's first writable SQLite open, task recovery or extension load.
    The storage decision is repeated after the lock, so a profile that changed
    between the precheck and the lock acquisition is refused before page imports.
    """
    from quantide.config.paths import get_app_config_dir, set_app_config_dir_override
    from quantide.migrations.startup import DATABASE_FILE_NAME, inspect_startup_profile

    set_app_config_dir_override(app_config_dir)
    config_home = get_app_config_dir()
    inspect_startup_profile(config_home, db_path=config_home / DATABASE_FILE_NAME)
    if not enforce_single_instance:
        return None, False
    from quantide.config.branding import get_branding
    from quantide.core.instance_guard import (
        acquire_instance_guard,
        live_guard,
        release_instance_guard,
    )

    pid_path = config_home / ".quantide.pid"
    already_held = live_guard(pid_path) is not None
    guard = acquire_instance_guard(
        pid_path,
        get_branding().product_name,
        publish_pid=False,
    )
    try:
        # Repeat the read-only decision after the lock: another initializer or
        # migrator may have changed the profile between the precheck and here.
        inspect_startup_profile(config_home, db_path=config_home / DATABASE_FILE_NAME)
    except BaseException:
        if not already_held:
            release_instance_guard(pid_path)
        raise
    return guard, not already_held


def init(
    app_config_dir: str | Path | None = None,
    enforce_single_instance: bool = True,
) -> Any:
    """Create the Quantide ASGI application.

    Args:
        app_config_dir: Optional runtime config directory override.
        enforce_single_instance: Whether to enforce the single-instance guard.

    Returns:
        The initialized ASGI application.
    """
    guard, guard_created = _guard_storage(
        app_config_dir, enforce_single_instance=enforce_single_instance
    )
    try:
        from quantide.app_factory import create_app

        return create_app(
            app_config_dir=app_config_dir,
            enforce_single_instance=enforce_single_instance,
            warm_cache=True,
        )
    except BaseException:
        if guard is not None and guard_created:
            from quantide.core.instance_guard import release_instance_guard

            release_instance_guard(guard.pid_path)
        raise


def main() -> None:
    """Run the development server using the importable app module path.

    The `python -m quantide.app` entry point executes this file as `__main__`.
    FastHTML's default app-name inference would reduce that to plain `app`, which is
    not importable from the repository root. More importantly, constructing the ASGI
    app in the `__main__` process would trigger the single-instance check before the
    Uvicorn reloader imports the real `quantide.app` module, causing a false
    self-collision. Delegating app construction to the importable module path keeps
    the singleton check in the actual server process only.
    """
    from quantide.config.server_address import effective_address

    host, port = effective_address()
    serve(appname=APP_IMPORT_PATH, host=host, port=port)


if __name__ == "__main__":
    main()
else:
    app = init()
