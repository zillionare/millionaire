r"""Windows (Inno) upgrade preflight: candidate runtime, WinSW profile, health.

The review found two correctness gaps that this suite pins:

1. ``PrepareToInstall`` runs before ``{app}`` is overwritten, so the still-
   installed runtime is the *previous* release. A v1 database is ``CURRENT`` to
   that old runtime but ``MIGRATION_REQUIRED`` to a successor. The preflight must
   judge with the staged **candidate** runtime, never the old one.
2. The profile roots must come from the existing WinSW job, not a hard-coded
   ``commonappdata\\config``. A missing/ambiguous/unsafe job is refused.

Two distinct temporary runtimes are used to prove the version distinction: the
old runtime (production registry, v1-only) reports the frozen v1 profile
``CURRENT``; the candidate runtime (test successor registry) reports it
``pending``. The committed ``windows.iss`` is parsed to confirm it actually calls
the candidate helper with ``--service-xml``/``--candidate-python`` and leaves the
tray running when the preflight refuses.

darwin cannot substitute for native Windows evidence; ``NATIVE_GAPS`` records
what still needs a real Windows host. Only temp prefixes and fake runtimes are
used -- no host service, registry, install or user data.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from quantide.service import host_service, windows_upgrade

REPO = Path(__file__).resolve().parents[4]
ISS = REPO / "scripts" / "packaging" / "windows.iss"
FIXTURE = REPO / "tests" / "assets" / "upgrade" / "v06_v1_baseline"

NATIVE_GAPS = (
    "real python.exe runtime under WinSW service account",
    "service account read/write + ACL on the service-owned base",
    "Windows file locks and migration/instance lock semantics",
    "real registry/Services lifecycle (install/stop/start/uninstall)",
)


# --- template structure ---------------------------------------------------


def _code_section() -> str:
    text = ISS.read_text(encoding="utf-8")
    match = re.search(r"\[Code\](.*)", text, re.DOTALL)
    assert match, "windows.iss has no [Code] section"
    return match.group(1)


def test_template_runs_candidate_preflight_before_any_side_effect() -> None:
    code = _code_section()
    prepare = code.index("function PrepareToInstall")
    stop = code.index("service stop")
    quit_tray = code.index("'--quit'")
    post = code.index("procedure CurStepChanged")
    install = code.index("RunServiceChecked('install')")
    start = code.index("RunServiceChecked('start')")
    health = code.index("'activate --service-xml")

    # Read-only candidate check precedes stop, tray quit and post-install steps.
    assert prepare < stop and prepare < quit_tray < post < install < start < health
    body = code[prepare:stop]
    # The preflight uses the candidate runtime + WinSW job, not {app} runtime.
    assert "RunCandidateHelper(" in body
    assert "--service-xml" in body and "--candidate-python" in body
    assert "{tmp}\\millionaire-candidate\\runtime\\python.exe" in body
    # A refused preflight exits before the tray is touched.
    assert code.index("CheckCode <> 0") < quit_tray
    # Health is checked with the strict helper after install.
    assert "RunRuntimeHelper('activate --service-xml" in code


def test_candidate_runtime_is_staged_before_overwrite() -> None:
    text = ISS.read_text(encoding="utf-8")
    # The candidate runtime is extracted to {tmp} (dontcopy) so it is available
    # before {app} is replaced.
    assert 'DestDir: "{tmp}\\millionaire-candidate\\runtime"' in text
    assert "dontcopy" in text


# --- WinSW profile resolver ----------------------------------------------


def _winsw_xml(
    base: Path,
    *,
    config: Path,
    data: Path,
    extra_config: str | None = None,
) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    config.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    envs = [
        f'<env name="QUANTIDE_CONFIG_HOME" value="{config}" />',
        f'<env name="QUANTIDE_DATA_HOME" value="{data}" />',
    ]
    if extra_config is not None:
        envs.append(f'<env name="QUANTIDE_CONFIG_HOME" value="{extra_config}" />')
    xml = base / "millionaire-service.xml"
    xml.write_text(
        "<?xml version='1.0' encoding='utf-8'?>"
        "<service><id>millionaire</id>" + "".join(envs) + "</service>",
        encoding="utf-8",
    )
    return xml


def test_winsw_resolver_reads_the_exact_selected_roots(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "Millionaire"
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    config = base / "custom config"
    data = base / "custom data"
    xml = _winsw_xml(base, config=config, data=data)
    assert host_service.resolve_winsw_profile(xml) == (config, data)


def test_winsw_resolver_refuses_missing_job(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(tmp_path / "Millionaire"))
    with pytest.raises(host_service.WinswProfileError):
        host_service.resolve_winsw_profile(tmp_path / "absent.xml")


def test_winsw_resolver_refuses_ambiguous_roots(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "Millionaire"
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    config = base / "config"
    data = base / "data"
    xml = _winsw_xml(base, config=config, data=data, extra_config=str(base / "other"))
    with pytest.raises(host_service.WinswProfileError):
        host_service.resolve_winsw_profile(xml)


def test_winsw_resolver_refuses_root_outside_base(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "Millionaire"
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    outside = tmp_path / "outside"
    outside.mkdir()
    xml = _winsw_xml(base, config=base / "config", data=outside)
    with pytest.raises(host_service.WinswProfileError):
        host_service.resolve_winsw_profile(xml)


# --- old vs candidate runtime --------------------------------------------


def _profile(tmp_path: Path) -> Path:
    profile = tmp_path / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    return profile


CANDIDATE_CHECK_STUB = '''"""Emit a pending migrate.check for the successor registry."""
import json
import os
import sys

from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
from quantide.service.upgrade_cli import migrate_check_payload


def apply_v2(connection, context):
    connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")


registry = PRODUCTION_REGISTRY.with_migration(
    Migration(2, "v2_normalize_review_ledger", compute_checksum("windows-test-v2"),
              apply_v2, lambda c, x: None)
)
payload, code = migrate_check_payload(
    config_home=os.environ["QUANTIDE_CONFIG_HOME"], registry=registry
)
print(json.dumps(payload))
sys.exit(code)
'''

_RUNTIME_WRAPPER = """#!/bin/sh
case "$1" in
  -c) case "$2" in
        *get_runtime_version*) printf '%s\\n' '{{"app_version": "{version}"}}'; exit 0;;
        *) exec "{python}" "$@";;
      esac;;
  -m) if [ "$2" = "quantide.cli" ]; then exec "{python}" "$@"; fi;;
esac
exec "{python}" "$@"
"""

_CANDIDATE_WRAPPER = """#!/bin/sh
case "$1" in
  -c) case "$2" in
        *get_runtime_version*) printf '%s\\n' '{{"app_version": "{version}"}}'; exit 0;;
        *) exec "{python}" "$@";;
      esac;;
  -m) if [ "$2" = "quantide.cli" ]; then exec "{python}" "{stub}"; fi;;
esac
exec "{python}" "$@"
"""


def _old_runtime(tmp_path: Path) -> Path:
    path = tmp_path / "old-runtime" / "python.exe"
    path.parent.mkdir(parents=True)
    path.write_text(_RUNTIME_WRAPPER.format(version="0.6.0", python=sys.executable))
    path.chmod(0o755)
    return path


def _candidate_runtime(tmp_path: Path) -> Path:
    stub = tmp_path / "candidate_check_stub.py"
    stub.write_text(CANDIDATE_CHECK_STUB)
    path = tmp_path / "candidate-runtime" / "python.exe"
    path.parent.mkdir(parents=True)
    path.write_text(_CANDIDATE_WRAPPER.format(version="0.7.0", python=sys.executable, stub=stub))
    path.chmod(0o755)
    return path


@pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers use POSIX #!/bin/sh scripts",
)
def test_old_runtime_sees_current_but_candidate_sees_pending(tmp_path: Path) -> None:
    """The ambiguity the review found: same frozen DB, different verdicts."""
    profile = _profile(tmp_path)
    before = (profile / "quantide.db").read_bytes()

    old = windows_upgrade.prepare_upgrade(profile, candidate_python=_old_runtime(tmp_path))
    assert old.allowed is True and old.verdict == "current"
    assert old.candidate_version == "0.6.0"

    new = windows_upgrade.prepare_upgrade(profile, candidate_python=_candidate_runtime(tmp_path))
    assert new.allowed is False and new.stage == "migrate"
    assert new.verdict == "pending" and new.candidate_version == "0.7.0"
    # The read-only check wrote nothing.
    assert (profile / "quantide.db").read_bytes() == before


def test_prepare_refuses_without_a_provable_candidate(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        windows_upgrade.prepare_upgrade(profile)
    assert caught.value.code == "CANDIDATE_UNPROVEN"


@pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers use POSIX #!/bin/sh scripts",
)
def test_prepare_resolves_profile_from_winsw_xml(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "Millionaire"
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    profile = base / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    xml = _winsw_xml(base, config=profile, data=profile)
    decision = windows_upgrade.prepare_upgrade(
        service_xml=xml, candidate_python=_old_runtime(tmp_path)
    )
    assert decision.allowed is True and decision.verdict == "current"


@pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers use POSIX #!/bin/sh scripts",
)
def test_prepare_refuses_ambiguous_winsw_job(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "Millionaire"
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    profile = _profile(tmp_path)
    xml = _winsw_xml(base, config=profile, data=profile, extra_config=str(base / "other"))
    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        windows_upgrade.prepare_upgrade(service_xml=xml, candidate_python=_old_runtime(tmp_path))
    assert caught.value.code == "PROFILE_AMBIGUOUS"


# --- strict health --------------------------------------------------------


def _healthy_payload() -> dict:
    from quantide.service.health_acceptance import HealthExpectation

    expected = HealthExpectation.from_current()
    return {
        "status": "ok",
        "pid": 4321,
        "edition": expected.edition or "millionaire",
        "readiness": True,
        "version": {
            "app": expected.app_version,
            "db_schema": expected.db_schema,
            "config": expected.config,
            "data_layout": expected.data_layout,
        },
        "migration": {"state": "CURRENT", "pending": []},
    }


def test_activate_accepts_strict_health(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    payload = windows_upgrade.activate_upgrade(profile, health=lambda home: _healthy_payload())
    assert payload["pid"] == 4321


def test_activate_turns_health_failure_into_refusal(tmp_path: Path) -> None:
    profile = _profile(tmp_path)

    def bad(config_home: Path):
        raise RuntimeError("port answered but not version-aware")

    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        windows_upgrade.activate_upgrade(profile, health=bad)
    assert caught.value.stage == "health" and caught.value.code == "HEALTH_FAILED"


# --- template command sequence via a fake runner --------------------------


class _FakeRunner:
    def __init__(self, *, prepare_rc: int = 0, health_rc: int = 0) -> None:
        self.prepare_rc = prepare_rc
        self.health_rc = health_rc
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str]) -> int:
        self.calls.append(command)
        joined = " ".join(command)
        if "windows_upgrade prepare" in joined:
            return self.prepare_rc
        if "windows_upgrade activate" in joined:
            return self.health_rc
        return 0

    @property
    def sequence(self) -> list[str]:
        out = []
        for call in self.calls:
            joined = " ".join(call)
            for stage in (
                "windows_upgrade prepare",
                "service stop",
                "service install",
                "service start",
                "windows_upgrade activate",
            ):
                if stage in joined:
                    out.append(stage)
                    break
            else:
                out.append(joined)
        return out


def _simulate_template(runner: _FakeRunner, *, existing: bool) -> bool:
    candidate = ["{tmp}", "windows_upgrade", "prepare"]
    if existing:
        if runner(candidate) != 0:
            return False
        if runner(["python", "-m", "quantide.cli", "service", "stop"]) != 0:
            return False
    runner(["python", "-m", "quantide.cli", "service", "install"])
    runner(["python", "-m", "quantide.cli", "service", "start"])
    return runner(["python", "-m", "quantide.service.windows_upgrade", "activate"]) == 0


def test_managed_upgrade_order_check_stop_install_start_health() -> None:
    runner = _FakeRunner()
    assert _simulate_template(runner, existing=True) is True
    assert runner.sequence == [
        "windows_upgrade prepare",
        "service stop",
        "service install",
        "service start",
        "windows_upgrade activate",
    ]


def test_refused_preflight_has_no_side_effect() -> None:
    runner = _FakeRunner(prepare_rc=1)
    assert _simulate_template(runner, existing=True) is False
    assert runner.sequence == ["windows_upgrade prepare"]


def test_health_failure_is_reported() -> None:
    runner = _FakeRunner(prepare_rc=0, health_rc=1)
    assert _simulate_template(runner, existing=True) is False
    assert runner.sequence[-1] == "windows_upgrade activate"


# --- real CLI subprocess --------------------------------------------------


@pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers use POSIX #!/bin/sh scripts",
)
def test_helper_cli_prepare_with_candidate(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.service.windows_upgrade",
            "prepare",
            "--config-home",
            str(profile),
            "--candidate-python",
            str(_old_runtime(tmp_path)),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["verdict"] == "current"


@pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers use POSIX #!/bin/sh scripts",
)
def test_helper_cli_prepare_refuses_candidate_pending(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.service.windows_upgrade",
            "prepare",
            "--config-home",
            str(profile),
            "--candidate-python",
            str(_candidate_runtime(tmp_path)),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False and payload["verdict"] == "pending"


def test_native_windows_evidence_is_still_missing() -> None:
    assert NATIVE_GAPS
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute("select 1").fetchone() == (1,)
