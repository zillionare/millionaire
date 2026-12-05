r"""Same-round handoff record between the upgrade preflight and re-registration.

The Windows ``PrepareToInstall`` preflight runs the staged candidate runtime as a
separate process and verifies one profile pair (config, data). Postinstall
``_install_windows`` runs later, in the *new* runtime, and must not re-derive the
pair from the current XML or from ambient environment variables: either can be
swapped after the preflight (a replaced XML, or an unrelated ``QUANTIDE_*`` pair)
and would silently register a different profile than the one that was checked.

This record is the explicit handoff. ``prepare`` writes it after a successful
check; ``_install_windows`` reads it and, before writing the WinSW XML or calling
the manager, requires the current XML to still be the exact bytes that were
prepared and to still resolve to the recorded pair. A normal upgrade therefore
keeps the verified pair; a replaced XML is refused with the original preserved;
unrelated environment variables cannot redirect it. Recovery uses a distinct
``recovery`` authorization written by the recovery flow, not the ambient env.

The record is plain, non-sensitive metadata: absolute roots, the paired
``profile_id``, the candidate version and the prepared XML identity. It never
holds credentials or profile contents.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

HANDOFF_FILE_NAME = "millionaire-upgrade-handoff.json"
MODE_UPGRADE = "upgrade"
MODE_RECOVERY = "recovery"
_MODES = frozenset({MODE_UPGRADE, MODE_RECOVERY})


class HandoffError(ValueError):
    """The handoff record is missing where required, or malformed."""


@dataclass(frozen=True)
class UpgradeHandoff:
    """One preflight's verified facts, carried into re-registration."""

    config_home: str
    data_home: str
    profile_id: str | None
    candidate_version: str | None
    xml_path: str
    xml_sha256: str
    mode: str = MODE_UPGRADE

    def as_dict(self) -> dict[str, object]:
        return {
            "config_home": self.config_home,
            "data_home": self.data_home,
            "profile_id": self.profile_id,
            "candidate_version": self.candidate_version,
            "xml_path": self.xml_path,
            "xml_sha256": self.xml_sha256,
            "mode": self.mode,
        }


def file_sha256(path: str | Path) -> str:
    """Return the SHA-256 hex digest of ``path``; raises ``OSError`` if unreadable."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_handoff(path: str | Path, handoff: UpgradeHandoff) -> None:
    """Atomically publish the handoff record for the postinstall step."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(handoff.as_dict(), ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def read_handoff(path: str | Path) -> UpgradeHandoff | None:
    """Read the handoff record, or ``None`` when the file does not exist.

    A present but malformed or self-inconsistent record raises
    :class:`HandoffError`: the caller must refuse rather than guess.
    """
    source = Path(path)
    if not source.exists():
        return None
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HandoffError("升级交接记录不可读") from None
    if not isinstance(payload, dict):
        raise HandoffError("升级交接记录格式非法")
    mode = payload.get("mode")
    if mode not in _MODES:
        raise HandoffError("升级交接记录的模式非法")
    config = payload.get("config_home")
    data = payload.get("data_home")
    xml_path = payload.get("xml_path")
    xml_sha = payload.get("xml_sha256")
    if not (
        isinstance(config, str)
        and config
        and isinstance(data, str)
        and data
        and isinstance(xml_path, str)
        and xml_path
        and isinstance(xml_sha, str)
        and xml_sha
    ):
        raise HandoffError("升级交接记录缺少受控路径或 XML 摘要")
    profile_id = payload.get("profile_id")
    candidate = payload.get("candidate_version")
    return UpgradeHandoff(
        config_home=config,
        data_home=data,
        profile_id=profile_id if isinstance(profile_id, str) else None,
        candidate_version=candidate if isinstance(candidate, str) else None,
        xml_path=xml_path,
        xml_sha256=xml_sha,
        mode=mode,
    )


__all__ = [
    "HANDOFF_FILE_NAME",
    "MODE_RECOVERY",
    "MODE_UPGRADE",
    "HandoffError",
    "UpgradeHandoff",
    "file_sha256",
    "read_handoff",
    "write_handoff",
]
