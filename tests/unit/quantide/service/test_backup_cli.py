"""The first real ``millionaire backup`` command, against isolated real profiles.

Every test uses its own explicit config/data environment and an external target
under ``tmp_path``. No test touches the suite profile or the default market-data
home, and every refusal asserts that the source profile was not modified.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest
from filelock import FileLock

from quantide.config import paths
from quantide.migrations import initialize_v1_profile
from quantide.migrations.backup_bundle import verify_profile_bundle
from quantide.service import backup_cli


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    previous = paths.set_app_config_dir_override(None)
    config = tmp_path / "profile"
    config.mkdir()
    initialize_v1_profile(config)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(tmp_path / "must-not-be-created"))
    try:
        yield config
    finally:
        paths.set_app_config_dir_override(previous)


def _tree(root: Path) -> dict[str, tuple[str, str]]:
    snapshot: dict[str, tuple[str, str]] = {}
    for item in sorted(root.rglob("*")):
        key = str(item.relative_to(root))
        if item.is_symlink():
            snapshot[key] = ("link", str(item.readlink()))
        elif item.is_file():
            try:
                digest = hashlib.sha256(item.read_bytes()).hexdigest()
            except PermissionError:
                if os.name != "nt":
                    raise
                info = item.stat()
                snapshot[key] = ("locked", f"{info.st_size}:{info.st_mtime_ns}")
            else:
                snapshot[key] = ("file", digest)
        else:
            snapshot[key] = ("dir", "")
    return snapshot


def _args(
    output: Path | None, *, include_data: bool = False, output_parent: bool = False
) -> Namespace:
    if output is not None and output_parent:
        output.parent.mkdir(exist_ok=True)
    return Namespace(
        output=str(output) if output is not None else None,
        include_data=include_data,
    )


def _create(profile: Path, target: Path):
    payload, exit_code = backup_cli.backup_create(_args(target))
    assert exit_code == 0, payload
    return payload


def test_backup_creates_a_verified_candidate_and_keeps_the_source(
    profile: Path, tmp_path: Path
) -> None:
    (profile / ".session-key").write_text("TOP-SECRET-VALUE", encoding="utf-8")
    (profile / "factors" / "demo.py").parent.mkdir()
    (profile / "factors" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    market = tmp_path / "must-not-be-created"
    before = _tree(profile)
    (tmp_path / "out").mkdir()
    target = tmp_path / "out" / "backup"

    payload = _create(profile, target)

    assert payload["ok"] is True
    assert payload["status"] == "VERIFIED"
    data = payload["data"]
    assert data["scope"] == "profile_bundle_candidate"
    assert data["bundle_version"] == 3
    assert data["profile_layout"] == "same_directory"
    assert data["complete_backup"] is False
    assert data["restore_ready"] is False
    assert data["verified"] is True
    assert data["output"] == str(target)
    assert "TOP-SECRET-VALUE" not in json.dumps(payload)
    assert _tree(profile) == before
    assert not market.exists()
    assert verify_profile_bundle(target).profile_layout == "same_directory"


def test_missing_output_is_refused_before_any_source_read(
    profile: Path,
) -> None:
    before = _tree(profile)

    payload, exit_code = backup_cli.backup_create(_args(None))

    assert exit_code == 2
    assert payload["status"] == "ERROR"
    assert payload["diagnostics"][0]["code"] == "MISSING_OUTPUT"
    assert _tree(profile) == before


def test_missing_output_wins_over_a_missing_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = paths.set_app_config_dir_override(None)
    config = tmp_path / "absent-profile"
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(tmp_path / "absent-data"))
    try:
        payload, exit_code = backup_cli.backup_create(_args(None))
    finally:
        paths.set_app_config_dir_override(previous)

    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "MISSING_OUTPUT"
    assert not config.exists()
    assert not (tmp_path / "absent-data").exists()


def _isolated_cli_env(tmp_path: Path, profile: Path) -> tuple[dict[str, str], Path]:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(profile),
        "QUANTIDE_DATA_HOME": str(tmp_path / "must-not-be-created"),
        "TMPDIR": str(scratch),
        "PYTHONUTF8": "1",
    }
    return env, scratch


def _run_cli(
    arguments: list[str], *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "quantide.cli", *arguments],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )


def test_real_cli_missing_output_writes_nothing_to_cwd_or_tmp(
    profile: Path, tmp_path: Path
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env, scratch = _isolated_cli_env(tmp_path, profile)
    before = _tree(profile)

    completed = _run_cli(["backup", "--json"], cwd=cwd, env=env)

    assert completed.returncode == 2, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["diagnostics"][0]["code"] == "MISSING_OUTPUT"
    message = payload["diagnostics"][0]["message"]
    assert "--output" in message
    assert "当前工作目录" in message
    assert "临时目录" in message
    assert list(cwd.iterdir()) == []
    assert list(scratch.iterdir()) == []
    assert _tree(profile) == before


def test_real_cli_missing_output_text_explains_explicit_target(
    profile: Path, tmp_path: Path
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env, scratch = _isolated_cli_env(tmp_path, profile)

    completed = _run_cli(["backup"], cwd=cwd, env=env)

    assert completed.returncode == 2
    assert "ERROR" in completed.stdout
    assert "millionaire backup --output" in completed.stdout
    assert list(cwd.iterdir()) == []
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("case", ["nested", "existing", "symlink_parent", "parent_traversal"])
def test_real_cli_unsafe_explicit_output_is_refused_with_zero_writes(
    case: str, profile: Path, tmp_path: Path
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env, scratch = _isolated_cli_env(tmp_path, profile)
    before = _tree(profile)
    if case == "nested":
        target = profile / "candidate"
        absent = target
    elif case == "existing":
        target = tmp_path / "out"
        target.mkdir()
        (target / "keep.txt").write_text("owner-content", encoding="utf-8")
        absent = None
    elif case == "parent_traversal":
        target = tmp_path / "holder" / ".." / "out"
        absent = tmp_path / "out"
    else:
        real = tmp_path / "real"
        real.mkdir()
        target = tmp_path / "link" / "out"
        (tmp_path / "link").symlink_to(real, target_is_directory=True)
        absent = real / "out"

    completed = _run_cli(["backup", "--output", str(target), "--json"], cwd=cwd, env=env)

    assert completed.returncode == 2, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["diagnostics"][0]["code"] == "DESTINATION_REFUSED"
    assert _tree(profile) == before
    assert list(cwd.iterdir()) == []
    assert list(scratch.iterdir()) == []
    if case == "existing":
        assert (target / "keep.txt").read_text(encoding="utf-8") == "owner-content"
        assert sorted(item.name for item in target.iterdir()) == ["keep.txt"]
    else:
        assert absent is not None
        assert not absent.exists()


def test_include_data_is_refused_with_zero_writes(profile: Path, tmp_path: Path) -> None:
    target = tmp_path / "out"
    before = _tree(profile)

    payload, exit_code = backup_cli.backup_create(_args(target, include_data=True))

    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "UNSUPPORTED_OPTION"
    assert _tree(profile) == before
    assert not target.exists()


def test_existing_target_is_refused_and_left_untouched(profile: Path, tmp_path: Path) -> None:
    target = tmp_path / "out"
    target.mkdir()
    (target / "keep.txt").write_text("owner-content", encoding="utf-8")
    before = _tree(profile)

    payload, exit_code = backup_cli.backup_create(_args(target))

    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "DESTINATION_REFUSED"
    assert _tree(profile) == before
    assert (target / "keep.txt").read_text(encoding="utf-8") == "owner-content"
    assert sorted(item.name for item in target.iterdir()) == ["keep.txt"]


def test_target_inside_the_profile_is_refused(profile: Path) -> None:
    target = profile / "candidate"
    before = _tree(profile)

    payload, exit_code = backup_cli.backup_create(_args(target))

    assert exit_code == 2
    assert _tree(profile) == before


def test_missing_profile_is_a_request_error_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = paths.set_app_config_dir_override(None)
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(tmp_path / "market"))
    try:
        payload, exit_code = backup_cli.backup_create(_args(tmp_path / "out"))
    finally:
        paths.set_app_config_dir_override(previous)

    assert exit_code == 2
    assert payload["status"] == "MISSING"
    assert list(config.iterdir()) == []
    assert not (tmp_path / "out").exists()


def test_active_service_lock_is_refused_without_writing(profile: Path, tmp_path: Path) -> None:
    lock = FileLock(str(profile / ".quantide.pid.lock"), timeout=0)
    lock.acquire()
    before = _tree(profile)
    try:
        payload, exit_code = backup_cli.backup_create(_args(tmp_path / "out"))
        assert _tree(profile) == before
    finally:
        lock.release()

    assert exit_code == 5
    assert payload["status"] == "LOCKED"
    assert not (tmp_path / "out").exists()


def test_active_initialization_lock_is_refused_without_writing(
    profile: Path, tmp_path: Path
) -> None:
    lock = FileLock(str(profile / "quantide.initialize.lock"), timeout=0)
    lock.acquire()
    before = _tree(profile)
    try:
        payload, exit_code = backup_cli.backup_create(_args(tmp_path / "out"))
        assert _tree(profile) == before
    finally:
        lock.release()

    assert exit_code == 5
    assert payload["status"] == "LOCKED"
    assert not (tmp_path / "out").exists()


def test_corrupt_source_manifest_is_incompatible(profile: Path, tmp_path: Path) -> None:
    (profile / "config_manifest.json").write_text("{not-json", encoding="utf-8")
    before = _tree(profile)

    payload, exit_code = backup_cli.backup_create(_args(tmp_path / "out"))

    assert exit_code == 4
    assert payload["ok"] is False
    assert _tree(profile) == before
    assert not (tmp_path / "out").exists()


def test_verify_reports_a_missing_bundle_as_a_request_error(profile: Path, tmp_path: Path) -> None:
    payload, exit_code = backup_cli.backup_verify(Namespace(bundle=str(tmp_path / "missing")))

    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "BUNDLE_NOT_FOUND"


def test_verify_works_after_the_source_is_removed_and_detects_tampering(
    profile: Path, tmp_path: Path
) -> None:
    target = tmp_path / "out"
    _create(profile, target)
    shutil.rmtree(profile)

    payload, exit_code = backup_cli.backup_verify(Namespace(bundle=str(target)))
    assert exit_code == 0
    assert payload["data"]["verified"] is True
    assert payload["data"]["verify_only"] is True

    nested = target / "profile_core" / "data_manifest.json"
    nested.write_bytes(nested.read_bytes() + b" ")
    payload, exit_code = backup_cli.backup_verify(Namespace(bundle=str(target)))
    assert exit_code == 4
    assert payload["ok"] is False


def test_text_render_is_readable_and_hides_source_paths(profile: Path, tmp_path: Path) -> None:
    payload = _create(profile, tmp_path / "out")

    text = backup_cli.render_text(payload)

    assert "已验证的候选包" in text
    assert "complete_backup: False" in text
    assert "restore_ready: False" in text
    assert "默认排除行情数据" in text
    assert "不能用于 migrate apply" in text
    assert str(profile) not in text
    assert str(profile) not in json.dumps(payload)


def test_cli_main_dispatches_backup_json(
    profile: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from quantide import cli

    assert cli.main(["backup", "--output", str(tmp_path / "out"), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "backup"
    assert output["status"] == "VERIFIED"
    assert output["data"]["complete_backup"] is False


def test_cli_main_renders_backup_text(
    profile: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from quantide import cli

    assert cli.main(["backup", "--output", str(tmp_path / "out")]) == 0
    output = capsys.readouterr().out
    assert "已验证的候选包" in output
    assert "Millionaire backup" in output


def test_verify_rejects_creation_only_options(profile: Path, tmp_path: Path) -> None:
    payload, exit_code = backup_cli.backup_verify(
        Namespace(bundle=None, output=str(tmp_path / "out"), include_data=False)
    )
    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "UNSUPPORTED_OPTION"

    payload, exit_code = backup_cli.backup_verify(
        Namespace(bundle=str(tmp_path / "bundle"), output=None, include_data=True)
    )
    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "UNSUPPORTED_OPTION"


def test_separate_profile_root_layout_is_reported_and_backed_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = paths.set_app_config_dir_override(None)
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))
    try:
        payload, exit_code = backup_cli.backup_create(_args(tmp_path / "out", output_parent=True))
    finally:
        paths.set_app_config_dir_override(previous)

    assert exit_code == 0, payload
    assert payload["data"]["profile_layout"] == "separate"
    verified = verify_profile_bundle(tmp_path / "out")
    assert verified.profile_layout == "separate"
    assert not (tmp_path / "must-not-be-created").exists()


def test_activity_reports_stopped_and_running(profile: Path) -> None:
    payload, exit_code = backup_cli.activity_payload(Namespace())
    assert exit_code == 0
    assert payload["status"] == "STOPPED"
    assert backup_cli.render_text(payload).startswith("Millionaire backup activity")

    lock = FileLock(str(profile / ".quantide.pid.lock"), timeout=0)
    lock.acquire()
    try:
        payload, exit_code = backup_cli.activity_payload(Namespace())
    finally:
        lock.release()

    assert exit_code == 5
    assert payload["status"] == "RUNNING"
    text = backup_cli.render_text(payload)
    assert "RUNNING" in text
    assert "拒绝冷备份" in text
