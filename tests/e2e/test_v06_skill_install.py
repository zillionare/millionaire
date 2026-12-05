"""Real-directory acceptance for ``millionaire skill install`` and ``SKILL_OUTDATED``.

Every case writes into ``tmp_path`` Agent skill roots, with ``HOME`` and the
working directory pointed at that temporary tree so the documented roots are
real but isolated. The third-party protection case creates real sibling skill
files and proves they are neither read for a verdict nor rewritten. Outdated
detection downgrades a real exported copy and asserts ``ok`` and the exit code
do not change.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.service.skill_cli import (
    SKILL_FILE_NAME,
    install_skill,
    registered_skill_roots,
)
from quantide.service.upgrade_cli import doctor_payload, migrate_check_payload
from quantide.storage_versions import get_version_info

ROOT = Path(__file__).resolve().parents[2]
SKILL_ID = "millionaire-factor-mining"
SOURCE_SKILL = ROOT / "skills" / SKILL_ID / SKILL_FILE_NAME
RELEASE_VERSION = get_version_info().app_version


@pytest.fixture()
def agent_home(tmp_path, monkeypatch):
    """Isolate HOME, cwd and the profile so documented skill roots are temporary."""
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.chdir(workdir)
    config_home = tmp_path / "config-home"
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config_home))
    return home


def _profile(config_home: Path, data_home: Path, monkeypatch) -> None:
    config_home.mkdir(parents=True, exist_ok=True)
    data_home.mkdir(exist_ok=True)
    initialize_v1_profile(config_home, data_home=data_home)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))


def _old_skill(version: str) -> bytes:
    return (
        "---\n"
        f"name: {SKILL_ID}\n"
        f"description: Stale copy written by an older Millionaire {version}.\n"
        f"skill_version: {version}\n"
        "plugin_api_version: 1\n"
        "---\n\n# Old copy\n"
    ).encode()


def _cli_runner(tmp_path: Path, config_home: Path, data_home: Path):
    environment = _cli_environment(tmp_path, config_home=config_home, data_home=data_home)

    def cli(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "quantide.cli", *arguments],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    return cli


def _assert_checks_report_outdated(cli, root: Path, expected: str) -> None:
    for arguments in (("doctor", "--json"), ("migrate", "check", "--json")):
        completed = cli(*arguments)
        assert completed.returncode == 0, completed.stderr
        _assert_outdated(json.loads(completed.stdout), expected, root)


def _signature(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_mtime_ns, info.st_size


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_install_writes_the_official_skill_to_an_explicit_target(tmp_path, agent_home):
    target = agent_home / ".claude" / "skills"

    payload, exit_code = install_skill(target)

    assert exit_code == 0
    assert payload["status"] == "INSTALLED"
    assert payload["data"]["skill_id"] == SKILL_ID
    assert payload["data"]["skill_version"] == RELEASE_VERSION
    assert payload["data"]["plugin_api_version"] == 1
    assert payload["data"]["previous_skill_version"] is None
    written = target / SKILL_ID / SKILL_FILE_NAME
    assert payload["data"]["target"] == str(written.parent)
    assert written.read_bytes() == SOURCE_SKILL.read_bytes()


def test_default_target_is_the_project_level_skill_root(agent_home):
    payload, exit_code = install_skill()

    assert exit_code == 0
    expected = Path.cwd() / ".github" / "skills" / SKILL_ID / SKILL_FILE_NAME
    assert payload["data"]["target"] == str(expected.parent)
    assert expected.read_bytes() == SOURCE_SKILL.read_bytes()


def test_second_install_is_unchanged_and_preserves_third_party_skills(agent_home):
    target = agent_home / ".claude" / "skills"
    third_party = target / "team-conventions"
    third_party.mkdir(parents=True)
    (third_party / "SKILL.md").write_text(
        "---\nname: team-conventions\n---\n\n# Team rules\n", encoding="utf-8"
    )
    (third_party / "notes.md").write_text("local notes\n", encoding="utf-8")
    (target / "README.md").write_text("shared root\n", encoding="utf-8")
    before = _snapshot(target)

    first, first_code = install_skill(target)
    second, second_code = install_skill(target)

    assert (first_code, first["status"]) == (0, "INSTALLED")
    assert (second_code, second["status"]) == (0, "UNCHANGED")
    assert second["data"]["previous_skill_version"] is None
    after = _snapshot(target)
    assert {key: value for key, value in after.items() if key in before} == before
    assert sorted(after) == sorted([*before, f"{SKILL_ID}/{SKILL_FILE_NAME}"])


def test_older_copy_is_updated_and_reports_the_previous_version(agent_home):
    target = agent_home / ".claude" / "skills"
    stale = target / SKILL_ID / SKILL_FILE_NAME
    stale.parent.mkdir(parents=True)
    stale.write_bytes(_old_skill("0.4.0"))

    payload, exit_code = install_skill(target)

    assert exit_code == 0
    assert payload["status"] == "UPDATED"
    assert payload["data"]["previous_skill_version"] == "0.4.0"
    assert payload["data"]["skill_version"] == RELEASE_VERSION
    assert stale.read_bytes() == SOURCE_SKILL.read_bytes()


def test_foreign_directory_with_the_same_name_is_refused(agent_home):
    target = agent_home / ".claude" / "skills"
    foreign = target / SKILL_ID / SKILL_FILE_NAME
    foreign.parent.mkdir(parents=True)
    foreign.write_text("---\nname: someone-else\n---\n# Not ours\n", encoding="utf-8")
    before = _snapshot(target)

    payload, exit_code = install_skill(target)

    assert exit_code == 5
    assert payload["ok"] is False
    assert payload["status"] == "TARGET_UNAVAILABLE"
    assert payload["diagnostics"][0]["code"] == "SKILL_TARGET_NOT_OWNED"
    assert _snapshot(target) == before


def test_install_refuses_to_write_inside_the_source_checkout():
    payload, exit_code = install_skill(ROOT / "skills")

    assert exit_code == 5
    assert payload["ok"] is False
    assert (ROOT / "skills" / SKILL_ID / SKILL_FILE_NAME).read_bytes() == (
        SOURCE_SKILL.read_bytes()
    )


def test_outdated_external_copy_is_a_warning_that_keeps_exit_code(
    tmp_path, agent_home, monkeypatch
):
    target = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    _payload, exit_code = install_skill(target)
    assert exit_code == 0
    assert registered_skill_roots() == (target,)
    (target / SKILL_ID / SKILL_FILE_NAME).write_bytes(_old_skill("0.5.0"))

    doctor, doctor_code = doctor_payload(config_home=config_home)
    migrate, migrate_code = migrate_check_payload(config_home=config_home)

    assert (doctor_code, doctor["ok"], doctor["status"]) == (0, True, "CURRENT")
    assert (migrate_code, migrate["ok"], migrate["status"]) == (0, True, "CURRENT")
    for payload in (doctor, migrate):
        outdated = [item for item in payload["diagnostics"] if item["code"] == "SKILL_OUTDATED"]
        assert len(outdated) == 1
        item = outdated[0]
        assert item["skill_id"] == SKILL_ID
        assert item["found"] == "0.5.0"
        assert item["expected"] == RELEASE_VERSION
        assert item["path"] == str(target / SKILL_ID)
        assert shlex.split(item["next"]) == [
            "millionaire",
            "skill",
            "install",
            "--target",
            str(target),
        ]
        assert "millionaire skill install" in item["message"]


def _millionaire_shim(directory: Path) -> Path:
    """Create a ``millionaire`` executable that runs this checkout's CLI."""
    bin_dir = directory / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "millionaire"
    shim.write_text(
        "#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' -m quantide.cli "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return bin_dir


def _run_next_command(next_step: str, tmp_path: Path, config_home: Path):
    """Execute the suggested command through a real POSIX shell."""
    bin_dir = _millionaire_shim(tmp_path)
    environment = _cli_environment(
        tmp_path, config_home=config_home, data_home=tmp_path / "data-home"
    )
    environment["PATH"] = f"{bin_dir}{os.pathsep}{environment.get('PATH', os.defpath)}"
    return subprocess.run(
        ["/bin/sh", "-c", next_step],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell quoting regression")
def test_next_command_quotes_a_root_with_spaces_and_quotes(tmp_path, agent_home, monkeypatch):
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    root = agent_home / "Agent Skills" / "it's shared"
    assert install_skill(root)[1] == 0
    (root / SKILL_ID / SKILL_FILE_NAME).write_bytes(_old_skill("0.5.0"))

    doctor, _code = doctor_payload(config_home=config_home)
    next_step = doctor["diagnostics"][0]["next"]

    assert shlex.split(next_step) == ["millionaire", "skill", "install", "--target", str(root)]

    completed = _run_next_command(next_step, tmp_path, config_home)

    assert completed.returncode == 0, completed.stderr
    assert "UPDATED" in completed.stdout
    assert (root / SKILL_ID / SKILL_FILE_NAME).read_bytes() == SOURCE_SKILL.read_bytes()
    after, after_code = doctor_payload(config_home=config_home)
    migrated, migrated_code = migrate_check_payload(config_home=config_home)
    assert (after_code, after["diagnostics"]) == (0, [])
    assert (migrated_code, migrated["diagnostics"]) == (0, [])


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell quoting regression")
def test_next_command_clears_a_stale_plugin_contract(tmp_path, agent_home, monkeypatch):
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    root = agent_home / "Agent Skills" / "opencode root"
    install_skill(root)
    (root / SKILL_ID / SKILL_FILE_NAME).write_text(
        f"---\nname: {SKILL_ID}\nskill_version: {RELEASE_VERSION}\nplugin_api_version: 0\n---\n",
        encoding="utf-8",
    )
    doctor, _code = doctor_payload(config_home=config_home)

    completed = _run_next_command(doctor["diagnostics"][0]["next"], tmp_path, config_home)
    repeat, _code = doctor_payload(config_home=config_home)
    idempotent, idempotent_code = install_skill(root)

    assert completed.returncode == 0, completed.stderr
    assert "UPDATED" in completed.stdout
    assert repeat["diagnostics"] == []
    assert (idempotent_code, idempotent["status"]) == (0, "UNCHANGED")


def test_quote_shell_path_windows_uses_powershell_single_quotes():
    from quantide.service.skill_cli import _quote_shell_path

    quoted = _quote_shell_path(r"C:\Agent Skills\it's shared", windows=True)

    assert quoted == r"'C:\Agent Skills\it''s shared'"


def test_stale_plugin_contract_alone_is_reported_as_outdated(tmp_path, agent_home, monkeypatch):
    target = agent_home / ".config" / "opencode" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(target)
    stale = target / SKILL_ID / SKILL_FILE_NAME
    stale.write_text(
        f"---\nname: {SKILL_ID}\nskill_version: {RELEASE_VERSION}\nplugin_api_version: 0\n---\n",
        encoding="utf-8",
    )

    payload, exit_code = doctor_payload(config_home=config_home)

    assert (exit_code, payload["ok"]) == (0, True)
    codes = [item["code"] for item in payload["diagnostics"]]
    assert codes == ["SKILL_OUTDATED"]


def test_reexport_repairs_a_stale_plugin_contract_once(tmp_path, agent_home, monkeypatch):
    target = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(target)
    stale = target / SKILL_ID / SKILL_FILE_NAME
    stale.write_text(
        f"---\nname: {SKILL_ID}\nskill_version: {RELEASE_VERSION}\nplugin_api_version: 0\n---\n",
        encoding="utf-8",
    )
    before, _code = doctor_payload(config_home=config_home)
    assert [item["code"] for item in before["diagnostics"]] == ["SKILL_OUTDATED"]

    repaired, repaired_code = install_skill(target)

    assert (repaired_code, repaired["status"]) == (0, "UPDATED")
    assert repaired["data"]["previous_skill_version"] == RELEASE_VERSION
    assert install_skill(target)[0]["status"] == "UNCHANGED"
    assert stale.read_bytes() == SOURCE_SKILL.read_bytes()
    for check in (doctor_payload, migrate_check_payload):
        payload, exit_code = check(config_home=config_home)
        assert (exit_code, payload["diagnostics"]) == (0, [])


def test_symlinked_leaf_skill_file_is_never_read(tmp_path, agent_home, monkeypatch):
    root = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(root)
    sentinel = tmp_path / "sentinel.md"
    sentinel.write_bytes(_old_skill("0.1.0"))
    leaf = root / SKILL_ID / SKILL_FILE_NAME
    leaf.unlink()
    leaf.symlink_to(sentinel)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert (exit_code, payload["ok"]) == (0, True)
    assert payload["diagnostics"] == []
    assert sentinel.read_bytes() == _old_skill("0.1.0")


def test_symlinked_leaf_skill_file_is_refused_on_install(tmp_path, agent_home, monkeypatch):
    root = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(root)
    sentinel = tmp_path / "sentinel.md"
    sentinel.write_bytes(_old_skill("0.1.0"))
    leaf = root / SKILL_ID / SKILL_FILE_NAME
    leaf.unlink()
    leaf.symlink_to(sentinel)

    payload, exit_code = install_skill(root)

    assert exit_code == 5
    assert payload["diagnostics"][0]["code"] == "SKILL_TARGET_NOT_OWNED"
    assert leaf.is_symlink()
    assert sentinel.read_bytes() == _old_skill("0.1.0")


@pytest.mark.skipif(os.name == "nt", reason="FIFO is a POSIX-only special file")
def test_non_regular_leaf_skill_file_is_never_opened(tmp_path, agent_home, monkeypatch):
    root = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(root)
    leaf = root / SKILL_ID / SKILL_FILE_NAME
    leaf.unlink()
    os.mkfifo(leaf)

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.cli",
            "doctor",
            "--json",
        ],
        cwd=tmp_path,
        env=_cli_environment(tmp_path, config_home=config_home, data_home=tmp_path / "data-home"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["diagnostics"] == []


def test_ancestor_symlink_is_not_followed_for_diagnostics(tmp_path, agent_home, monkeypatch):
    root = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(root)
    moved = root.with_name("skills-real")
    root.rename(moved)
    root.symlink_to(moved, target_is_directory=True)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert (exit_code, payload["ok"]) == (0, True)
    assert payload["diagnostics"] == []


def test_ancestor_symlink_is_refused_on_install(tmp_path, agent_home, monkeypatch):
    root = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(root)
    moved = root.with_name("skills-real")
    root.rename(moved)
    root.symlink_to(moved, target_is_directory=True)
    before = _snapshot(moved)
    stale_copy = moved / SKILL_ID / SKILL_FILE_NAME
    stale_copy.write_bytes(_old_skill("0.4.0"))
    before = _snapshot(moved)

    payload, exit_code = install_skill(root)

    assert exit_code == 5
    assert payload["diagnostics"][0]["code"] == "SKILL_TARGET_NOT_OWNED"
    assert _snapshot(moved) == before
    assert root.is_symlink()


def test_registry_recording_keeps_an_unrelated_temp_file(tmp_path, agent_home, monkeypatch):
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    unrelated = config_home / ".skill-targets.json.previous.tmp"
    unrelated.write_text("not ours\n", encoding="utf-8")

    payload, exit_code = install_skill(agent_home / ".claude" / "skills")

    assert (exit_code, payload["status"]) == (0, "INSTALLED")
    assert unrelated.read_text(encoding="utf-8") == "not ours\n"
    assert (config_home / "skill-targets.json").is_file()


def test_current_external_copy_produces_no_diagnostic(tmp_path, agent_home, monkeypatch):
    target = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(target)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert (exit_code, payload["ok"]) == (0, True)
    assert payload["diagnostics"] == []


def test_unknown_skill_directories_get_no_verdict(tmp_path, agent_home, monkeypatch):
    target = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    install_skill(target)
    other = target / "third-party-skill"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("---\nname: third-party\n---\n", encoding="utf-8")

    payload, exit_code = doctor_payload(config_home=config_home)

    assert (exit_code, payload["ok"]) == (0, True)
    assert payload["diagnostics"] == []


def test_install_never_adds_registry_entries_to_an_uninitialized_profile(
    tmp_path, agent_home, monkeypatch
):
    config_home = tmp_path / "fresh-config"
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config_home))
    target = agent_home / ".claude" / "skills"

    payload, exit_code = install_skill(target)

    assert (exit_code, payload["status"]) == (0, "INSTALLED")
    assert not config_home.exists()
    assert registered_skill_roots() == ()


def _assert_outdated(payload, expected: str, root: Path) -> None:
    """Assert one non-blocking ``SKILL_OUTDATED`` warning points at ``root``."""
    assert payload["ok"] is True
    outdated = [item for item in payload["diagnostics"] if item["code"] == "SKILL_OUTDATED"]
    assert len(outdated) == 1
    assert outdated[0]["found"] == expected
    assert shlex.split(outdated[0]["next"])[-1] == str(root)


def test_unchanged_export_registers_a_restored_profile_and_tracks_later_drift(
    tmp_path, agent_home, monkeypatch
):
    """A restore into a fresh profile must re-register an already-current root."""
    root = agent_home / ".claude" / "skills"
    first_config, second_config = tmp_path / "config-one", tmp_path / "config-two"
    _profile(first_config, tmp_path / "data-one", monkeypatch)
    assert install_skill(root)[0]["status"] == "INSTALLED"
    assert registered_skill_roots() == (root,)
    skill_file = root / SKILL_ID / SKILL_FILE_NAME
    before = (skill_file.read_bytes(), skill_file.stat().st_mtime_ns)

    _profile(second_config, tmp_path / "data-two", monkeypatch)
    assert registered_skill_roots() == ()
    payload, exit_code = install_skill(root)

    assert (exit_code, payload["status"]) == (0, "UNCHANGED")
    assert registered_skill_roots() == (root,)
    assert (skill_file.read_bytes(), skill_file.stat().st_mtime_ns) == before
    registry = second_config / "skill-targets.json"
    assert json.loads(registry.read_text(encoding="utf-8"))["targets"] == [str(root)]

    skill_file.write_bytes(_old_skill("0.5.0"))
    for check in (doctor_payload, migrate_check_payload):
        _assert_outdated(check(config_home=second_config)[0], "0.5.0", root)


def test_repeated_export_does_not_rewrite_an_existing_registration(
    tmp_path, agent_home, monkeypatch
):
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    root = agent_home / ".claude" / "skills"
    install_skill(root)
    registry = config_home / "skill-targets.json"
    before = (registry.stat().st_mtime_ns, registry.stat().st_size)

    payload, exit_code = install_skill(root)

    assert (exit_code, payload["status"]) == (0, "UNCHANGED")
    assert (registry.stat().st_mtime_ns, registry.stat().st_size) == before
    assert registered_skill_roots() == (root,)


def test_install_does_not_read_or_touch_sibling_agent_roots(tmp_path, agent_home, monkeypatch):
    config_home = tmp_path / "config-home"
    _profile(config_home, tmp_path / "data-home", monkeypatch)
    project_root = Path.cwd() / ".github" / "skills"
    project_skill = project_root / "millionaire-strategy-authoring" / "SKILL.md"
    project_skill.parent.mkdir(parents=True)
    project_skill.write_text("---\nname: millionaire-strategy-authoring\n---\n", encoding="utf-8")
    before = _snapshot(project_root)

    payload, exit_code = install_skill(agent_home / ".claude" / "skills")

    assert (exit_code, payload["status"]) == (0, "INSTALLED")
    assert _snapshot(project_root) == before


def _cli_environment(
    tmp_path: Path, config_home: Path | None = None, data_home: Path | None = None
) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("QUANTIDE_") and key != "XDG_CONFIG_HOME"
    }
    environment.update(
        {
            "HOME": str(tmp_path / "home"),
            "USERPROFILE": str(tmp_path / "home"),
            "QUANTIDE_CONFIG_HOME": str(config_home or (tmp_path / "cli-config")),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if data_home is not None:
        environment["QUANTIDE_DATA_HOME"] = str(data_home)
    return environment


def _cli_runner(tmp_path: Path, config_home: Path, data_home: Path):
    """Return a callable running the real CLI against one isolated profile."""
    environment = _cli_environment(tmp_path, config_home=config_home, data_home=data_home)

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "quantide.cli", *arguments],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    return run


def test_real_cli_json_envelope_for_skill_install(tmp_path):
    target = tmp_path / "cli-skills"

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
        cwd=tmp_path,
        env=_cli_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["command"] == "skill.install"
    assert payload["schema_version"] == "1.0"
    assert payload["status"] == "INSTALLED"
    assert (target / SKILL_ID / SKILL_FILE_NAME).read_bytes() == (SOURCE_SKILL.read_bytes())


def test_real_cli_reports_updated_with_the_previous_version(tmp_path):
    target = tmp_path / "cli-skills"
    stale = target / SKILL_ID / SKILL_FILE_NAME
    stale.parent.mkdir(parents=True)
    stale.write_bytes(_old_skill("0.4.0"))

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
        cwd=tmp_path,
        env=_cli_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["status"] == "UPDATED"
    assert payload["data"]["previous_skill_version"] == "0.4.0"
    assert stale.read_bytes() == SOURCE_SKILL.read_bytes()


def test_text_output_names_the_target_and_version(tmp_path):
    target = tmp_path / "skills"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.cli",
            "skill",
            "install",
            "--target",
            str(target),
        ],
        cwd=tmp_path,
        env=_cli_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "INSTALLED" in completed.stdout
    assert str(target / SKILL_ID) in completed.stdout
    assert RELEASE_VERSION in completed.stdout


def test_real_cli_reregisters_a_restored_profile_without_touching_the_copy(
    tmp_path, agent_home, monkeypatch
):
    root = agent_home / "Agent Skills" / "opencode's root"
    first_config, second_config = tmp_path / "config-one", tmp_path / "config-two"
    _profile(first_config, tmp_path / "data-one", monkeypatch)
    assert install_skill(root)[1] == 0
    copy = root / SKILL_ID / SKILL_FILE_NAME
    before = (copy.read_bytes(), _signature(copy))

    _profile(second_config, tmp_path / "data-two", monkeypatch)
    cli = _cli_runner(tmp_path, second_config, tmp_path / "data-two")
    restored = cli("skill", "install", "--target", str(root), "--json")
    registry = second_config / "skill-targets.json"

    assert restored.returncode == 0, restored.stderr
    assert json.loads(restored.stdout)["status"] == "UNCHANGED"
    assert (copy.read_bytes(), _signature(copy)) == before
    assert json.loads(registry.read_text(encoding="utf-8"))["targets"] == [str(root)]
    recorded = _signature(registry)

    repeat = cli("skill", "install", "--target", str(root), "--json")
    assert json.loads(repeat.stdout)["status"] == "UNCHANGED"
    assert _signature(registry) == recorded

    copy.write_bytes(_old_skill("0.5.0"))
    for command in (("doctor", "--json"), ("migrate", "check", "--json")):
        _assert_outdated(json.loads(cli(*command).stdout), "0.5.0", root)


@pytest.mark.skipif(os.name == "nt", reason="macOS/Linux use the POSIX shell installer")
def test_upgrade_installer_keeps_external_copies_untouched(tmp_path):
    archive = tmp_path / "archive"
    (archive / "runtime" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, archive / "runtime" / "bin" / "python3.13")
    (archive / "millionaire").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (archive / "millionaire").chmod(0o755)
    (archive / "VERSION").write_text("0.6.0\n", encoding="utf-8")
    (archive / "wait-for-service.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    shutil.copytree(ROOT / "skills", archive / "skills")
    shutil.copy2(ROOT / "scripts/packaging/install.sh", archive / "install.sh")
    shutil.copy2(ROOT / "scripts/packaging/uninstall.sh", archive / "uninstall.sh")

    home = tmp_path / "home"
    home.mkdir()
    external = home / ".claude" / "skills"
    external_copy = external / SKILL_ID / SKILL_FILE_NAME
    external_copy.parent.mkdir(parents=True)
    external_copy.write_bytes(_old_skill("0.4.0"))
    before = _snapshot(external)
    install_root = tmp_path / "installed"
    environment = {
        "HOME": str(home),
        "PATH": os.defpath,
        "MILLIONAIRE_INSTALL_ROOT": str(install_root),
        "MILLIONAIRE_BIN_DIR": str(home / ".local" / "bin"),
    }

    completed = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    embedded = install_root / "current" / "skills" / SKILL_ID / SKILL_FILE_NAME
    assert embedded.read_bytes() == SOURCE_SKILL.read_bytes()
    assert _snapshot(external) == before
    assert not (install_root / "current" / "skills").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod 000 unreadability check")
def test_skill_install_never_reads_unreadable_sibling_third_party_skills(
    tmp_path, agent_home, monkeypatch
):
    """AC-5120: sibling third-party skills in --target are never read or modified."""
    root = agent_home / ".claude" / "skills"
    root.mkdir(parents=True)
    sibling_file = root / "third-party-notes.md"
    sibling_dir = root / "other-agent-skill"
    sibling_nested = sibling_dir / SKILL_FILE_NAME
    sibling_dir.mkdir(parents=True)
    sibling_file_bytes = b"private third-party skill notes\n"
    sibling_nested_bytes = b"---\nname: other-agent-skill\n---\nbody\n"
    sibling_file.write_bytes(sibling_file_bytes)
    sibling_nested.write_bytes(sibling_nested_bytes)
    file_mtime_before = sibling_file.stat().st_mtime_ns
    nested_mtime_before = sibling_nested.stat().st_mtime_ns

    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    _profile(config_home, data_home, monkeypatch)

    sibling_file.chmod(0o000)
    sibling_nested.chmod(0o000)
    try:
        cli = _cli_runner(tmp_path, config_home, data_home)
        completed = cli("skill", "install", "--target", str(root), "--json")
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout)
        assert payload["status"] == "INSTALLED"
        assert (root / SKILL_ID / SKILL_FILE_NAME).read_bytes() == SOURCE_SKILL.read_bytes()
    finally:
        sibling_file.chmod(0o600)
        sibling_nested.chmod(0o600)

    assert sibling_file.read_bytes() == sibling_file_bytes
    assert sibling_nested.read_bytes() == sibling_nested_bytes
    assert sibling_file.stat().st_mtime_ns == file_mtime_before
    assert sibling_nested.stat().st_mtime_ns == nested_mtime_before


def test_outdated_exported_skill_warns_without_blocking_cold_start(
    tmp_path, agent_home, monkeypatch
):
    """AC-5121(a): SKILL_OUTDATED warns in doctor (rc=0, ok=true) and allows cold start."""
    root = agent_home / ".claude" / "skills"
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    _profile(config_home, data_home, monkeypatch)

    cli = _cli_runner(tmp_path, config_home, data_home)
    installed = cli("skill", "install", "--target", str(root), "--json")
    assert installed.returncode == 0, installed.stderr

    copy = root / SKILL_ID / SKILL_FILE_NAME
    copy.write_bytes(_old_skill("0.5.0"))

    doc = cli("doctor", "--json")
    assert doc.returncode == 0, doc.stderr
    doc_payload = json.loads(doc.stdout)
    assert doc_payload["ok"] is True
    _assert_outdated(doc_payload, "0.5.0", root)

    result_path = tmp_path / "cold-start.json"
    worker = Path(__file__).resolve().parent / "support" / "cold_start_worker.py"
    cold_env = _cli_environment(tmp_path, config_home=config_home, data_home=data_home)
    cold = subprocess.run(
        [sys.executable, str(worker), str(config_home), str(result_path)],
        cwd=tmp_path,
        env=cold_env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert cold.returncode == 0, cold.stdout + cold.stderr
    assert result_path.is_file()
    report = json.loads(result_path.read_text(encoding="utf-8"))
    assert report["startup_error"] == "", report
    assert report["health_status"] == 200, report


@pytest.mark.skipif(os.name == "nt", reason="macOS/Linux use the POSIX shell installer")
def test_upgrade_current_switch_updates_embedded_skill_without_touching_external_copy(
    tmp_path, monkeypatch
):
    """AC-5121(b): upgrading old->new current switches embedded skill, keeps external untouched."""
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    _profile(config_home, data_home, monkeypatch)

    install_root = tmp_path / "installed"
    old_version = install_root / "versions" / "0.5.0"
    (old_version / "skills" / SKILL_ID).mkdir(parents=True)
    (old_version / "skills" / SKILL_ID / SKILL_FILE_NAME).write_bytes(_old_skill("0.5.0"))
    fake_runner = (
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" -m quantide.service.installer_apply_receipt "*) exec "$TEST_PYTHON" "$@";;\n'
        '  *" -c "*) exec "$TEST_PYTHON" "$@";;\n'
        '  *" migrate check --json "*) exec "$TEST_PYTHON" -m quantide.cli migrate check --json;;\n'
        '  *" doctor --json "*) exec "$TEST_PYTHON" -m quantide.cli doctor --json;;\n'
        "esac\n"
        "exit 0\n"
    )
    (old_version / "millionaire").write_text(fake_runner, encoding="utf-8")
    (old_version / "millionaire").chmod(0o755)
    (install_root / "current").symlink_to(old_version)
    (install_root / ".millionaire-install").write_text("fixture\n", encoding="utf-8")

    archive = tmp_path / "archive"
    (archive / "runtime" / "bin").mkdir(parents=True)
    (archive / "runtime" / "bin" / "python3.13").write_text(fake_runner, encoding="utf-8")
    (archive / "runtime" / "bin" / "python3.13").chmod(0o755)
    (archive / "millionaire").write_text(fake_runner, encoding="utf-8")
    (archive / "millionaire").chmod(0o755)
    (archive / "VERSION").write_text("0.6.0\n", encoding="utf-8")
    (archive / "wait-for-service.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    shutil.copytree(ROOT / "skills", archive / "skills")
    shutil.copy2(ROOT / "scripts/packaging/install.sh", archive / "install.sh")
    shutil.copy2(ROOT / "scripts/packaging/uninstall.sh", archive / "uninstall.sh")

    home = tmp_path / "home"
    home.mkdir()
    external = home / ".claude" / "skills"
    external_copy = external / SKILL_ID / SKILL_FILE_NAME
    external_copy.parent.mkdir(parents=True)
    external_bytes = _old_skill("0.4.0")
    external_copy.write_bytes(external_bytes)
    mtime_before = external_copy.stat().st_mtime_ns
    before = _snapshot(external)

    environment = {
        "HOME": str(home),
        "PATH": os.defpath,
        "TEST_PYTHON": sys.executable,
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "QUANTIDE_CONFIG_HOME": str(config_home),
        "QUANTIDE_DATA_HOME": str(data_home),
        "MILLIONAIRE_INSTALL_ROOT": str(install_root),
        "MILLIONAIRE_BIN_DIR": str(home / ".local" / "bin"),
    }
    completed = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    switched = (install_root / "current").resolve()
    assert switched != old_version.resolve()
    assert switched.parent == (install_root / "versions").resolve()
    assert switched.name.startswith("0.6.0")
    embedded = install_root / "current" / "skills" / SKILL_ID / SKILL_FILE_NAME
    assert embedded.read_bytes() == SOURCE_SKILL.read_bytes()
    assert external_copy.read_bytes() == external_bytes
    assert external_copy.stat().st_mtime_ns == mtime_before
    assert _snapshot(external) == before
