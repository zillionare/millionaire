"""AC-5120 real CLI export/repeat/update and sibling-file protection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from quantide.migrations import initialize_v1_profile

ROOT = Path(__file__).resolve().parents[2]
SKILL_ID = "millionaire-factor-mining"
SKILL_FILE = "SKILL.md"
PACKAGED_SKILL = ROOT / "quantide" / "skills" / SKILL_ID / SKILL_FILE


def _audit_hook(directory: Path, watched: list[Path]) -> tuple[Path, Path]:
    directory.mkdir()
    hook = directory / "sitecustomize.py"
    log = directory / "sibling-access.jsonl"
    hook.write_text(
        "import json, os, sys\n"
        "watch = json.loads(os.environ['AC5120_WATCH_PATHS'])\n"
        "log = os.environ['AC5120_AUDIT_LOG']\n"
        "busy = False\n"
        "events = {'open','os.scandir','os.listdir','os.remove','os.rename',"
        "'os.replace','os.unlink','os.mkdir','os.rmdir','os.chmod'}\n"
        "def path_text(value):\n"
        "    try: return os.path.abspath(os.fsdecode(os.fspath(value)))\n"
        "    except (TypeError, ValueError): return ''\n"
        "def hook(event, args):\n"
        "    global busy\n"
        "    if event in {'subprocess.Popen','os.system','os.posix_spawn','socket.bind','socket.connect'}:\n"
        "        raise RuntimeError('unexpected external action in skill export')\n"
        "    if busy or event not in events: return\n"
        "    paths = [path_text(x) for x in args "
        "if isinstance(x,(str,bytes,os.PathLike))]\n"
        "    matches = [w for w in watch if any(p == w or "
        "p.startswith(w.rstrip(os.sep)+os.sep) for p in paths)]\n"
        "    if not matches: return\n"
        "    busy = True\n"
        "    try:\n"
        "        fd=os.open(log,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)\n"
        "        try: os.write(fd,(json.dumps({'event':event,'paths':paths,'matches':matches})+'\\n').encode())\n"
        "        finally: os.close(fd)\n"
        "    finally: busy = False\n"
        "sys.addaudithook(hook)\n"
        "with open(log, 'a', encoding='utf-8') as stream: stream.write('ready\\n')\n",
        encoding="utf-8",
    )
    return directory, log


def _cli(
    cwd: Path,
    hook: Path,
    audit_log: Path,
    watched: list[Path],
    *,
    home: Path,
    config: Path,
    data: Path,
    target: Path,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("QUANTIDE_") and key not in {"PYTHONPATH", "XDG_CONFIG_HOME"}
    }
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "QUANTIDE_CONFIG_HOME": str(config),
            "QUANTIDE_DATA_HOME": str(data),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join((str(hook), str(ROOT))),
            "AC5120_WATCH_PATHS": json.dumps([str(path) for path in watched]),
            "AC5120_AUDIT_LOG": str(audit_log),
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.cli",
            "skill",
            "install",
            "--target",
            str(target),
            "--json",
        ],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    payload = json.loads(completed.stdout)
    return completed, payload


def _sibling_snapshot(root: Path, owned_skill: Path) -> dict[str, tuple[bytes, int, int, int, int]]:
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or owned_skill in path.parents:
            continue
        info = path.stat()
        result[str(path.relative_to(root))] = (
            path.read_bytes(),
            info.st_ino,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_mode,
        )
    return result


def _old_skill() -> bytes:
    return (
        f"---\nname: {SKILL_ID}\nskill_version: 0.1.0\nplugin_api_version: 1\n---\n"
        "\nSynthetic old official skill.\n"
    ).encode()


def test_cli_install_repeat_update_only_writes_owned_skill(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    config = tmp_path / "config"
    data = tmp_path / "data"
    target = home / ".claude" / "skills"
    work.mkdir()
    home.mkdir()
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data)

    sibling = target / "team-conventions"
    sibling.mkdir(parents=True)
    (sibling / SKILL_FILE).write_text(
        "---\nname: team-conventions\n---\n\nSynthetic third-party guidance.\n",
        encoding="utf-8",
    )
    (sibling / "notes.md").write_bytes(b"synthetic sibling notes\x00\n")
    (target / "README.md").write_bytes(b"synthetic shared skills root\n")
    owned = target / SKILL_ID / SKILL_FILE
    before_siblings = _sibling_snapshot(target, owned.parent)
    watched = [sibling, sibling / SKILL_FILE, sibling / "notes.md", target / "README.md"]

    audit_first = tmp_path / "audit-first"
    hook_first, log_first = _audit_hook(audit_first, watched)
    first, first_payload = _cli(
        work, hook_first, log_first, watched, home=home, config=config, data=data, target=target
    )
    assert first.returncode == 0, first.stderr
    assert first_payload["status"] == "INSTALLED"
    assert first_payload["data"]["previous_skill_version"] is None
    embedded = PACKAGED_SKILL.read_bytes()
    assert owned.read_bytes() == embedded

    installed_bytes = owned.read_bytes()
    installed_mtime = owned.stat().st_mtime_ns
    registry = config / "skill-targets.json"
    registry_bytes = registry.read_bytes()
    registry_mtime = registry.stat().st_mtime_ns
    audit_repeat = tmp_path / "audit-repeat"
    hook_repeat, log_repeat = _audit_hook(audit_repeat, watched)
    repeated, repeated_payload = _cli(
        work, hook_repeat, log_repeat, watched, home=home, config=config, data=data, target=target
    )
    assert repeated.returncode == 0, repeated.stderr
    assert repeated_payload["status"] == "UNCHANGED"
    assert owned.read_bytes() == installed_bytes
    assert owned.stat().st_mtime_ns == installed_mtime
    assert registry.read_bytes() == registry_bytes
    assert registry.stat().st_mtime_ns == registry_mtime

    owned.write_bytes(_old_skill())
    audit_update = tmp_path / "audit-update"
    hook_update, log_update = _audit_hook(audit_update, watched)
    updated, updated_payload = _cli(
        work, hook_update, log_update, watched, home=home, config=config, data=data, target=target
    )
    assert updated.returncode == 0, updated.stderr
    assert updated_payload["status"] == "UPDATED"
    assert updated_payload["data"]["previous_skill_version"] == "0.1.0"
    assert owned.read_bytes() == embedded
    assert _sibling_snapshot(target, owned.parent) == before_siblings

    for log in (log_first, log_repeat, log_update):
        assert log.read_text(encoding="utf-8").splitlines() == ["ready"]
