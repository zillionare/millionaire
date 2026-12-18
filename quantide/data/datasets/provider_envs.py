"""Per-provider private dependency directories, mounted only in isolated children.

User or AI authored providers may declare third-party dependencies that are
installed into ``<app_config_dir>/provider-envs/<provider_id>/site-packages``.
The Web process must never add that directory to ``sys.path`` or import user
provider code directly, so every mount helper here is called from a controlled
child process only.  Multi-provider discovery mounts one provider's private
directory for the import of that single module and removes it again, together
with any module cached from that directory, before the next provider loads.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from quantide.config.paths import get_app_config_dir
from quantide.data.datasets.registry import PROVIDER_ID_PATTERN

#: Built-in data sources that may never own a private provider directory.
RESERVED_PROVIDER_IDS = frozenset({"tushare", "baostock"})


def _safe_site_path(provider_id: str) -> Path | None:
    """Return the resolved private site directory, refusing escapes and builtins."""
    text = str(provider_id or "")
    if not PROVIDER_ID_PATTERN.fullmatch(text) or text in RESERVED_PROVIDER_IDS:
        return None
    root = get_app_config_dir() / "provider-envs"
    try:
        if root.is_symlink():
            return None
        root_resolved = root.resolve(strict=False)
        provider_root = root / text
        candidate = provider_root / "site-packages"
        if provider_root.is_symlink() or candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    expected = root_resolved / text / "site-packages"
    if resolved != expected:
        return None
    return resolved


def private_site_packages(provider_id: str) -> Path | None:
    """Return an existing private ``site-packages`` directory, or ``None``."""
    site = _safe_site_path(provider_id)
    if site is None or not site.is_dir():
        return None
    return site


def private_site_target(provider_id: str) -> Path | None:
    """Return the installation target path even before its directory exists."""
    return _safe_site_path(provider_id)


def _resolved_entry(entry: str) -> Path | None:
    try:
        return Path(entry).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _is_foreign_provider_site(entry: str, keep: Path | None) -> bool:
    """Whether an existing ``sys.path`` entry is some other provider's site."""
    resolved = _resolved_entry(entry)
    if resolved is None or (keep is not None and resolved == keep):
        return False
    try:
        root = (get_app_config_dir() / "provider-envs").resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    return (
        resolved.is_relative_to(root)
        and resolved.name == "site-packages"
        and resolved.parent.parent == root
    )


def activate_provider_site(provider_id: str) -> Path | None:
    """Add one provider's private site directory in a single-provider child."""
    site = private_site_packages(provider_id)
    if site is None:
        return None
    text = str(site)
    if text not in sys.path:
        sys.path.insert(0, text)
    return site


def mount_child_provider_site(provider: str) -> Path | None:
    """Mount the private site for a provider id or ``<provider_id>.py`` path."""
    candidate = Path(str(provider)).expanduser()
    provider_id = candidate.stem if candidate.suffix == ".py" else str(provider)
    return activate_provider_site(provider_id)


def _purge_site_modules(sites: tuple[Path, ...], before: set[str]) -> None:
    """Drop modules imported from provider sites during one local plugin import."""
    for name in list(sys.modules):
        if name in before:
            continue
        module = sys.modules.get(name)
        location = getattr(module, "__file__", None)
        if not location:
            continue
        try:
            path = Path(location).resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if any(path.is_relative_to(site) for site in sites):
            sys.modules.pop(name, None)


def _mounted_sites(site: Path | None) -> list[Path]:
    """List existing provider-envs sites on sys.path, keeping the chosen one."""
    try:
        root = (get_app_config_dir() / "provider-envs").resolve(strict=False)
    except (OSError, RuntimeError):
        return []
    found: list[Path] = []
    for entry in sys.path:
        resolved = _resolved_entry(entry)
        if resolved is None or not resolved.is_relative_to(root):
            continue
        if resolved == site:
            continue
        if resolved.name == "site-packages" and resolved.parent.parent == root:
            found.append(resolved)
    return found


@contextmanager
def provider_private_site(provider_id: str) -> Iterator[Path | None]:
    """Temporarily mount one provider's private site for a single module import.

    While another provider imports, any already-mounted provider-envs site is
    hidden from ``sys.path`` and modules loaded from it are purged, so one
    provider's private package can never satisfy another provider's import.
    """
    site = private_site_packages(provider_id)
    original = list(sys.path)
    before = set(sys.modules)
    hidden = _mounted_sites(site)
    sys.path[:] = [entry for entry in sys.path if not _is_foreign_provider_site(entry, site)]
    temporary = site is not None and str(site) not in sys.path
    if temporary:
        sys.path.insert(0, str(site))
    try:
        yield site
    finally:
        purge_sites = list(hidden)
        if temporary and site is not None:
            purge_sites.append(site)
        _purge_site_modules(tuple(purge_sites), before)
        sys.path[:] = original


__all__ = [
    "RESERVED_PROVIDER_IDS",
    "activate_provider_site",
    "mount_child_provider_site",
    "private_site_packages",
    "private_site_target",
    "provider_private_site",
]
