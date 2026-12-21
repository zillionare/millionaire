"""Durable storage for generic custom data-source credentials (env vars).

Secrets are keyed by the environment variable name a provider declares in
``ProviderPlugin.env_requirements``.  Values live in one JSON object under the
application configuration directory with ``0600`` permissions, written
atomically so a crash never leaves a half-written file.  Plaintext values are
never logged, echoed to HTML/JSON or returned to callers outside the provider
child-process plumbing; the UI only ever sees masked summaries.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import atomic_path, read_json_dict

SECRETS_FILENAME = "provider_secrets.json"
SECRET_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,63}\Z")
_MASK_CHAR = "•"


def secrets_path() -> Path:
    """Return the durable path of the provider secrets file."""
    return ensure_app_config_dir() / SECRETS_FILENAME


def validate_secret_name(name: str) -> str:
    """Return the validated variable name or raise ``ValueError``."""
    text = str(name or "").strip()
    if not SECRET_NAME_PATTERN.fullmatch(text):
        raise ValueError("凭证变量名只能由大写字母、数字和下划线组成，且以字母开头（2~64 位）")
    return text


def mask_secret(value: str) -> str:
    """Return a masked summary that never reveals the plaintext value."""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return _MASK_CHAR * len(text)
    return text[:2] + _MASK_CHAR * (len(text) - 4) + text[-2:]


def _load_raw() -> dict[str, str]:
    raw = read_json_dict(secrets_path())
    secrets: dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not SECRET_NAME_PATTERN.fullmatch(name):
            continue
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if cleaned:
            secrets[name] = cleaned
    return secrets


def _write_raw(secrets: Mapping[str, str]) -> None:
    path = secrets_path()
    encoded = json.dumps(dict(sorted(secrets.items())), ensure_ascii=False, indent=2)
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_path(path) as temporary:
        temporary.write_text(encoded, encoding="utf-8")
        if os.name != "nt":
            os.chmod(temporary, 0o600)
    if os.name != "nt":
        os.chmod(path, 0o600)


def load_secrets() -> dict[str, str]:
    """Return every valid saved ``name -> value`` pair (missing file is empty)."""
    return _load_raw()


def list_secret_summaries() -> list[dict[str, str]]:
    """Return masked summaries ordered by variable name (never plaintext)."""
    secrets = _load_raw()
    return [{"name": name, "masked": mask_secret(secrets[name])} for name in sorted(secrets)]


def save_secret(name: str, value: str) -> None:
    """Save one credential atomically after validating the name and trimming value."""
    key = validate_secret_name(name)
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(f"凭证值不能为空：{key}")
    secrets = _load_raw()
    secrets[key] = cleaned
    _write_raw(secrets)


def save_secrets_batch(items: Mapping[str, str]) -> list[str]:
    """Atomically save every non-empty item, returning the saved variable names."""
    cleaned_items: dict[str, str] = {}
    for name, value in items.items():
        key = validate_secret_name(name)
        cleaned = str(value or "").strip()
        if not cleaned:
            continue
        cleaned_items[key] = cleaned
    if not cleaned_items:
        return []
    secrets = _load_raw()
    secrets.update(cleaned_items)
    _write_raw(secrets)
    return sorted(cleaned_items)


def delete_secret(name: str) -> bool:
    """Delete one saved credential; return whether it existed."""
    key = validate_secret_name(name)
    secrets = _load_raw()
    if key not in secrets:
        return False
    del secrets[key]
    _write_raw(secrets)
    return True


def filter_secret_names(raw: Iterable[str]) -> list[str]:
    """Keep valid variable names from a comma-separated query parameter."""
    result: list[str] = []
    for item in raw:
        for part in str(item or "").split(","):
            candidate = part.strip()
            if not candidate or not SECRET_NAME_PATTERN.fullmatch(candidate):
                continue
            if candidate not in result:
                result.append(candidate)
    return result


__all__ = [
    "SECRETS_FILENAME",
    "SECRET_NAME_PATTERN",
    "delete_secret",
    "filter_secret_names",
    "list_secret_summaries",
    "load_secrets",
    "mask_secret",
    "save_secret",
    "save_secrets_batch",
    "secrets_path",
    "validate_secret_name",
]
