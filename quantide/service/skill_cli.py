"""Export the official Agent skill and diagnose stale external copies.

``millionaire skill install`` copies only the tool-owned
``millionaire-factor-mining/`` directory into a caller-selected Agent skill
root. It never enumerates, reads, overwrites or deletes sibling skills.

``doctor`` and ``migrate check`` call :func:`skill_diagnostics`, which reads the
frontmatter of previously exported copies recorded in
``skill-targets.json`` under the initialized config home. An outdated copy
produces a ``SKILL_OUTDATED`` warning; the warning never changes ``ok`` or the
exit code.

Every read of an external skill is bounded and refuses links, FIFOs and other
non-regular files, so a user-controlled directory can never redirect this
module at a third-party file or block it on a special file.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir
from quantide.migrations.manifests import CONFIG_MANIFEST_NAME
from quantide.service.cli_envelope import envelope
from quantide.storage_versions import (
    SKILL_ID,
    get_version_info,
    parse_skill_frontmatter,
)

SKILL_FILE_NAME = "SKILL.md"
REGISTRY_FILE_NAME = "skill-targets.json"
PROJECT_SKILL_DIR = (".github", "skills")
MAX_SKILL_BYTES = 256 * 1024
# Platform root aliases are resolved by the OS itself (for example /tmp ->
# /private/tmp and /etc -> /private/etc on macOS). Only these direct children
# of the filesystem root are exempt from the "no symlink" rule; every deeper
# component is user-controlled and is refused.
ROOT_ALIASES = frozenset({"tmp", "var", "etc"})

STATUS_INSTALLED = "INSTALLED"
STATUS_UPDATED = "UPDATED"
STATUS_UNCHANGED = "UNCHANGED"
STATUS_TARGET_UNAVAILABLE = "TARGET_UNAVAILABLE"

EXIT_OK = 0
EXIT_TARGET_UNAVAILABLE = 5

DIAGNOSTIC_OUTDATED = "SKILL_OUTDATED"
DIAGNOSTIC_NOT_OWNED = "SKILL_TARGET_NOT_OWNED"

_REJECT_LINK = "目标路径包含符号链接，拒绝读写"
_REJECT_NOT_REGULAR = "目标技能文件不是普通文件，拒绝读写"


@dataclass(frozen=True)
class SkillFacts:
    """Frontmatter facts of one real ``SKILL.md`` file."""

    skill_id: str | None
    skill_version: str | None
    plugin_api_version: int | None


def _read_regular_bytes(path: Path, *, limit: int = MAX_SKILL_BYTES) -> bytes | None:
    """Read one regular file without following links or blocking on specials.

    ``lstat`` rejects links and non-regular files before any open, and the open
    itself requests ``O_NOFOLLOW``/``O_NONBLOCK`` where the platform offers
    them, so a symlink, FIFO or device can neither be followed nor block the
    caller. The read stops at ``limit`` bytes and refuses larger files.
    """
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
            return None
        return _read_bounded(descriptor, limit)
    finally:
        os.close(descriptor)


def _read_bounded(descriptor: int, limit: int) -> bytes | None:
    """Read at most ``limit`` bytes from an open regular-file descriptor."""
    chunks: list[bytes] = []
    remaining = limit + 1
    try:
        while remaining > 0:
            chunk = os.read(descriptor, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return None
    data = b"".join(chunks)
    return data if len(data) <= limit else None


def read_skill_facts(skill_file: Path) -> SkillFacts:
    """Read frontmatter facts of one regular skill file, or empty facts."""
    data = _read_regular_bytes(skill_file)
    if data is None:
        return SkillFacts(None, None, None)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return SkillFacts(None, None, None)
    values = parse_skill_frontmatter(text)
    try:
        plugin_api = int(values.get("plugin_api_version", ""))
    except ValueError:
        plugin_api = None
    return SkillFacts(
        skill_id=values.get("name") or None,
        skill_version=values.get("skill_version") or None,
        plugin_api_version=plugin_api,
    )


def packaged_skill_file() -> Path:
    """Return the read-only embedded skill file shipped with this program."""
    return Path(__file__).resolve().parents[1] / "skills" / SKILL_ID / SKILL_FILE_NAME


def source_checkout_root() -> Path | None:
    """Return the source checkout root when running from a repository tree."""
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").is_file() and (candidate / "quantide").is_dir():
        return candidate
    return None


def _inside_source_checkout(path: Path) -> bool:
    root = source_checkout_root()
    if root is None:
        return False
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def default_target_root() -> Path:
    """Return the project-level Agent skill root used without ``--target``."""
    return Path.cwd().joinpath(*PROJECT_SKILL_DIR)


def _registry_path(config_home: str | Path | None) -> Path:
    home = Path(config_home) if config_home is not None else get_app_config_dir()
    return home / REGISTRY_FILE_NAME


def registered_skill_roots(config_home: str | Path | None = None) -> tuple[Path, ...]:
    """Return the Agent skill roots recorded by earlier ``skill install`` runs."""
    data = _read_regular_bytes(_registry_path(config_home))
    if data is None:
        return ()
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ()
    entries = payload.get("targets") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return ()
    return tuple(Path(entry) for entry in entries if isinstance(entry, str) and entry.strip())


def _profile_initialized(config_home: str | Path | None) -> bool:
    """Never add registry files to a config home that has not been initialized."""
    home = Path(config_home) if config_home is not None else get_app_config_dir()
    try:
        info = os.lstat(home / CONFIG_MANIFEST_NAME)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode)


def _record_skill_root(root: Path, config_home: str | Path | None) -> None:
    """Record one exported root for later ``SKILL_OUTDATED`` scans.

    Recording is best effort: a read-only or not-yet-initialized profile must
    not turn a successful export into a failure, and must never gain a registry
    file that would make first-run initialization refuse an unknown entry. An
    already-registered root is left byte- and mtime-stable instead of being
    rewritten, so repeated exports do not churn the registry. The temporary
    file is created exclusively, so a failure only ever removes the file this
    call created.
    """
    if not _profile_initialized(config_home):
        return
    existing = registered_skill_roots(config_home)
    if root in existing:
        return
    path = _registry_path(config_home)
    roots = [str(item) for item in (*existing, root)]
    document = json.dumps(
        {"schema_version": "1.0", "targets": sorted(dict.fromkeys(roots))},
        indent=2,
    )
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=f".{REGISTRY_FILE_NAME}.", suffix=".tmp", dir=path.parent
        )
    except OSError:
        return
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)


def _version_tuple(value: str | None) -> tuple[int, ...] | None:
    if not value:
        return None
    parts: list[int] = []
    for part in value.split("."):
        digits = "".join(character for character in part if character.isdigit())
        if not digits:
            return None
        parts.append(int(digits))
    return tuple(parts)


def _is_outdated(facts: SkillFacts, *, app_version: str, plugin_api_version: int) -> bool:
    """Return whether an owned copy lags the current skill or plugin contract.

    A missing ``skill_version`` or ``plugin_api_version`` is treated as
    outdated too: the contract requires both fields, so a copy without them
    cannot be current. That keeps the verdict consistent with ``skill
    install``, which rewrites such a copy as ``UPDATED``.
    """
    found = _version_tuple(facts.skill_version)
    expected = _version_tuple(app_version)
    if found is None or expected is None or found < expected:
        return True
    return facts.plugin_api_version is None or facts.plugin_api_version < plugin_api_version


def _quote_shell_path(value: str, *, windows: bool | None = None) -> str:
    """Quote one path so the suggested command keeps it a single argument.

    POSIX uses :func:`shlex.quote`, which ``sh``, ``bash`` and ``zsh`` all
    parse back to the original path even when it contains spaces, quotes or
    shell metacharacters. Windows suggests a PowerShell command, so the path is
    wrapped in single quotes with embedded single quotes doubled; PowerShell
    (the default shell on supported Windows versions) passes it as one
    argument. ``cmd.exe`` is not covered by the suggestion.
    """
    if (os.name == "nt") if windows is None else windows:
        return "'" + value.replace("'", "''") + "'"
    return shlex.quote(value)


def _outdated_diagnostic(
    root: Path, facts: SkillFacts, *, app_version: str, plugin_api_version: int
) -> dict[str, Any]:
    skill_dir = root / SKILL_ID
    next_step = f"millionaire skill install --target {_quote_shell_path(str(root))}"
    return {
        "code": DIAGNOSTIC_OUTDATED,
        "skill_id": SKILL_ID,
        "found": facts.skill_version,
        "found_plugin_api": facts.plugin_api_version,
        "expected": app_version,
        "expected_plugin_api": plugin_api_version,
        "path": str(skill_dir),
        "next": next_step,
        "message": (
            "外部 Agent 目录中的官方技能低于当前程序要求的版本。"
            "该警告不影响服务启动和退出码；"
            f"请重新执行: {next_step}"
        ),
    }


def _owned_skill_dir(root: Path) -> Path | None:
    """Return ``<root>/millionaire-factor-mining`` only for a real directory chain.

    A symlinked ancestor, root or skill directory belongs to whoever created
    the link, so it yields no path and therefore no verdict and no read. Only
    the platform's own root aliases (``/tmp`` -> ``/private/tmp`` on macOS) are
    accepted, so a recorded root cannot redirect the diagnostic at a
    third-party file.
    """
    if _link_refusal(root) is not None:
        return None
    skill_dir = root / SKILL_ID
    for candidate in (root, skill_dir):
        try:
            info = os.lstat(candidate)
        except (OSError, ValueError):
            return None
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            return None
    return skill_dir


def skill_diagnostics(
    config_home: str | Path | None = None,
    roots: tuple[Path, ...] | None = None,
) -> list[dict[str, Any]]:
    """Report ``SKILL_OUTDATED`` for stale copies in external Agent roots.

    The scanned roots are the ones recorded by earlier :func:`install_skill`
    runs plus the embedded packaged root. Only
    ``<root>/millionaire-factor-mining/SKILL.md`` is read, and only when the
    root and skill directory are real directories and the file is a regular
    file. A directory whose frontmatter ``name`` is not :data:`SKILL_ID`
    belongs to another tool and produces no verdict; unrelated skills are never
    opened.
    """
    facts = get_version_info()
    candidates = (
        *registered_skill_roots(config_home),
        packaged_skill_file().parent.parent,
        *(roots or ()),
    )
    diagnostics: list[dict[str, Any]] = []
    for root in dict.fromkeys(candidates):
        skill_dir = _owned_skill_dir(root)
        if skill_dir is None:
            continue
        found = read_skill_facts(skill_dir / SKILL_FILE_NAME)
        if found.skill_id != SKILL_ID:
            continue
        if not _is_outdated(
            found,
            app_version=facts.app_version,
            plugin_api_version=facts.plugin_api_version,
        ):
            continue
        diagnostics.append(
            _outdated_diagnostic(
                root,
                found,
                app_version=facts.app_version,
                plugin_api_version=facts.plugin_api_version,
            )
        )
    return diagnostics


@dataclass(frozen=True)
class _Destination:
    """State of an existing destination directory for one skill id."""

    owned: bool
    previous_version: str | None
    previous_plugin_api: int | None
    reason: str


def _inspect_destination(skill_dir: Path) -> _Destination:
    """Describe an existing destination without reading unrelated skills."""
    try:
        info = os.lstat(skill_dir)
    except OSError:
        return _Destination(True, None, None, "")
    if stat.S_ISLNK(info.st_mode):
        return _Destination(False, None, None, _REJECT_LINK)
    if not stat.S_ISDIR(info.st_mode):
        return _Destination(False, None, None, "目标技能路径已存在但不是目录，拒绝写入")
    skill_file = skill_dir / SKILL_FILE_NAME
    try:
        file_info = os.lstat(skill_file)
    except OSError:
        return _Destination(False, None, None, "目标技能目录不属于 Millionaire，拒绝覆盖")
    if not stat.S_ISREG(file_info.st_mode) or stat.S_ISLNK(file_info.st_mode):
        return _Destination(False, None, None, _REJECT_NOT_REGULAR)
    facts = read_skill_facts(skill_file)
    if facts.skill_id != SKILL_ID:
        return _Destination(False, None, None, "目标技能目录不属于 Millionaire，拒绝覆盖")
    return _Destination(True, facts.skill_version, facts.plugin_api_version, "")


def _write_skill(skill_dir: Path, content: bytes) -> None:
    """Atomically replace only ``<skill_dir>/SKILL.md``; never other entries.

    The directory is re-checked with ``lstat`` after ``mkdir`` so a directory
    swapped for a symlink between inspection and write is refused instead of
    redirecting the write.
    """
    skill_dir.mkdir(parents=False, exist_ok=True)
    info = os.lstat(skill_dir)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise NotADirectoryError(str(skill_dir))
    handle, name = tempfile.mkstemp(prefix=f".{SKILL_FILE_NAME}.", dir=skill_dir)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, skill_dir / SKILL_FILE_NAME)
    finally:
        temporary.unlink(missing_ok=True)


def _reject(reason: str, code: str) -> tuple[dict[str, Any], int]:
    payload = envelope(
        "skill.install",
        ok=False,
        status=STATUS_TARGET_UNAVAILABLE,
        exit_code=EXIT_TARGET_UNAVAILABLE,
        diagnostics=[{"code": code, "message": reason}],
    )
    return payload, EXIT_TARGET_UNAVAILABLE


def _install_status(destination: _Destination, facts: SkillFacts) -> str:
    """Return the export status for one inspected destination.

    ``UNCHANGED`` means the installed copy already satisfies the current
    contract: it is not :func:`_is_outdated` against the embedded skill, so the
    suggested command is idempotent and never rewrites an up-to-date or newer
    copy. A copy that declares the current version but an older (or missing)
    plugin contract is ``UPDATED`` and is rewritten, which is exactly what
    clears its ``SKILL_OUTDATED`` diagnostic.
    """
    if destination.previous_version is None:
        return STATUS_INSTALLED
    previous = SkillFacts(SKILL_ID, destination.previous_version, destination.previous_plugin_api)
    outdated = _is_outdated(
        previous,
        app_version=facts.skill_version or "",
        plugin_api_version=facts.plugin_api_version or 0,
    )
    return STATUS_UPDATED if outdated else STATUS_UNCHANGED


def _write_export(root: Path, skill_dir: Path, content: bytes) -> tuple[dict[str, Any], int] | None:
    """Write the skill directory, returning a refusal envelope on failure."""
    try:
        root.mkdir(parents=True, exist_ok=True)
        _write_skill(skill_dir, content)
    except OSError as error:
        return _reject(
            f"无法写入目标技能目录：{type(error).__name__}",
            DIAGNOSTIC_NOT_OWNED,
        )
    return None


def _is_root_alias(path: Path) -> bool:
    """Return whether ``path`` is a direct child of the filesystem root alias.

    ``/tmp`` and ``/etc`` are symlinks into ``/private`` on macOS; those are
    resolved by the OS, not by a user, so they are the only links accepted.
    """
    return len(path.parts) == 2 and path.name in ROOT_ALIASES


def _link_refusal(path: Path) -> str | None:
    """Refuse a path whose existing components include a user-controlled link.

    Every prefix is checked with ``lstat`` from the filesystem root downwards,
    so a symlink in any ancestor cannot silently redirect a read or a write
    into a different directory. Missing trailing components are fine: they do
    not exist yet and are created later. Only the platform's own root aliases
    (``/tmp`` and ``/var`` on macOS) are accepted.
    """
    absolute = Path(os.path.abspath(path))
    for prefix in (*reversed(absolute.parents), absolute):
        try:
            info = os.lstat(prefix)
        except FileNotFoundError:
            return None
        except OSError:
            return "目标路径无法检查，拒绝写入"
        if stat.S_ISLNK(info.st_mode):
            if _is_root_alias(prefix):
                continue
            return _REJECT_LINK
        if prefix != absolute and not stat.S_ISDIR(info.st_mode):
            return "目标路径的上级不是目录，拒绝写入"
    return None


def _resolve_target(
    target: str | Path | None,
) -> tuple[Path | None, tuple[dict[str, Any], int] | None]:
    """Resolve ``--target`` without following links and reject unsafe roots."""
    raw = str(target) if target is not None else str(default_target_root())
    if not raw.strip():
        return None, _reject("--target 不能为空", DIAGNOSTIC_NOT_OWNED)
    if "\x00" in raw:
        return None, _reject("--target 含非法字符", DIAGNOSTIC_NOT_OWNED)
    expanded = Path(raw).expanduser()
    if ".." in expanded.parts:
        return None, _reject("--target 不能包含 '..' 路径段", DIAGNOSTIC_NOT_OWNED)
    root = Path(os.path.abspath(expanded))
    refusal = _link_refusal(root)
    if refusal is not None:
        return None, _reject(refusal, DIAGNOSTIC_NOT_OWNED)
    if _inside_source_checkout(root):
        return None, _reject(
            "不能把技能导出到 Millionaire 源码目录；请使用仓外的 Agent 技能目录",
            DIAGNOSTIC_NOT_OWNED,
        )
    return root, None


def _previous_destination(
    skill_dir: Path,
) -> tuple[_Destination, tuple[dict[str, Any], int] | None]:
    """Return the owned destination state, or a refusal for a foreign target."""
    if not (skill_dir.exists() or skill_dir.is_symlink()):
        return _Destination(True, None, None, ""), None
    destination = _inspect_destination(skill_dir)
    if not destination.owned:
        return destination, _reject(destination.reason, DIAGNOSTIC_NOT_OWNED)
    return destination, None


def install_skill(target: str | Path | None = None) -> tuple[dict[str, Any], int]:
    """Export the embedded official skill into one Agent skill root."""
    source = packaged_skill_file()
    try:
        content = source.read_bytes()
        facts = read_skill_facts(source)
    except OSError as error:
        return _reject(
            f"无法读取随包分发的官方技能：{type(error).__name__}",
            "SKILL_SOURCE_UNAVAILABLE",
        )
    if facts.skill_id != SKILL_ID or not facts.skill_version:
        return _reject("随包分发的官方技能 frontmatter 无效", "SKILL_SOURCE_INVALID")

    root, refusal = _resolve_target(target)
    if refusal is not None:
        return refusal
    assert root is not None
    skill_dir = root / SKILL_ID
    destination, refusal = _previous_destination(skill_dir)
    if refusal is not None:
        return refusal
    status = _install_status(destination, facts)
    if status != STATUS_UNCHANGED:
        failure = _write_export(root, skill_dir, content)
        if failure is not None:
            return failure
    # A successful explicit export always (re)registers the destination in the
    # current profile, including UNCHANGED: after a restore into a fresh profile
    # the copy is already current but the new profile has no registry yet.
    # Recording never rewrites an up-to-date registration or the skill bytes.
    _record_skill_root(root, None)

    payload = envelope(
        "skill.install",
        ok=True,
        status=status,
        exit_code=EXIT_OK,
        data={
            "skill_id": SKILL_ID,
            "skill_version": facts.skill_version,
            "plugin_api_version": facts.plugin_api_version,
            "previous_skill_version": (
                destination.previous_version if status == STATUS_UPDATED else None
            ),
            "target": str(skill_dir),
        },
    )
    return payload, EXIT_OK


def render_install_text(payload: dict[str, Any]) -> str:
    """Render a short, actionable report for non-JSON ``skill install``."""
    data = payload.get("data") or {}
    lines = [
        f"Millionaire skill install: {payload.get('status')}",
        f"技能: {data.get('skill_id') or SKILL_ID} {data.get('skill_version') or '未知'}",
        f"目标: {data.get('target') or '未写入'}",
    ]
    previous = data.get("previous_skill_version")
    if previous:
        lines.append(f"覆盖旧版本: {previous}")
    for item in payload.get("diagnostics") or []:
        lines.append(f"- {item.get('code')}: {item.get('message')}")
    return "\n".join(lines)


__all__ = [
    "DIAGNOSTIC_OUTDATED",
    "PROJECT_SKILL_DIR",
    "SKILL_FILE_NAME",
    "SkillFacts",
    "default_target_root",
    "install_skill",
    "packaged_skill_file",
    "read_skill_facts",
    "registered_skill_roots",
    "render_install_text",
    "skill_diagnostics",
]
