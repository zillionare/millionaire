"""Persist the user's realtime-data choice separately from historical credentials."""

import json
from pathlib import Path

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import read_json_dict, write_json

SOURCES = {"tushare", "tencent", "extension", "workshop", "none"}

#: Shown by the wizard when the stored choice exists but cannot be used.
DAMAGED_CHOICE_MESSAGE = "保存的实时行情配置无法读取，请在下方重新选择实时行情方案。"


def _realtime_source_path() -> Path:
    return ensure_app_config_dir() / "realtime-source.json"


def _is_readable_choice(path: Path) -> bool:
    """Whether the file parses as a JSON object at all."""
    try:
        return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except (OSError, ValueError):
        return False


def realtime_source() -> str:
    """Preserve existing extension/trial configurations when no selection exists.

    A truncated or foreign file carries no choice, so it reads the same as a
    missing one.  A readable file holding an unsupported value is still a
    configuration error and is rejected rather than guessed.
    """
    payload = read_json_dict(_realtime_source_path())
    if not payload:
        return ""
    source = payload.get("source")
    if not isinstance(source, str) or source not in SOURCES:
        raise ValueError("未知实时行情配置，请重新配置数据源")
    return source


def configure_realtime_source(source: str) -> None:
    """Save a deliberate selection; switching sources cannot renew the Tencent trial."""
    if source == "workshop" and workshop_choice():
        return
    if source not in SOURCES or source == "workshop":
        raise ValueError("请选择有效的实时行情数据源")
    path = _realtime_source_path()
    if path.is_file() and not _is_readable_choice(path):
        # A damaged file has no choice worth preserving, and the durable writer
        # refuses to replace files it cannot parse.  Drop it so the user's
        # explicit selection can repair the configuration instead of being
        # rejected forever.
        path.unlink()
    write_json(path, {"source": source})


def workshop_choice() -> dict[str, object]:
    payload = read_json_dict(_realtime_source_path())
    return payload if payload.get("source") == "workshop" else {}


def select_workshop(source: str, endpoint: str, identity: str) -> None:
    """Snapshot the verified mapping. Editing the draft cannot change the selected feed."""
    write_json(
        _realtime_source_path(),
        {
            "source": "workshop",
            "plan": source,
            "endpoint": endpoint,
            "identity": identity,
        },
    )


__all__ = [
    "DAMAGED_CHOICE_MESSAGE",
    "SOURCES",
    "configure_realtime_source",
    "realtime_source",
]
