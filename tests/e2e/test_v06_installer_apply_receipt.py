"""Service activation requires a confirmed storage outcome from staged apply."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.e2e.test_v06_installer_failure_stages import _install, _run


@pytest.mark.skipif(os.name == "nt", reason="POSIX archive installer")
@pytest.mark.parametrize("case", ["compact_partial", "truncated_after_commit", "empty_success"])
def test_uncertain_or_partial_apply_keeps_both_services_stopped(tmp_path: Path, case: str) -> None:
    committed = case != "empty_success"
    receipt = json.dumps(
        {
            "command": "migrate.apply",
            "ok": False,
            "status": "FAILED",
            "exit_code": 5,
            "data": {
                "source_modified": True,
                "from_version": 1,
                "to_version": 2,
                "applied": ["v2_normalize_review_ledger"],
                "failed_stage": "verify",
            },
        },
        separators=(",", ":"),
    )
    out = receipt if case == "compact_partial" else ('{"data":' if committed else "")
    archive, root, old, db, log, env = _install(
        tmp_path, CHECK_EXIT="3", APPLY_EXIT="5" if committed else "0", APPLY_OUT=out
    )
    if committed:
        # The staged test runtime really commits the first migration to this
        # disposable database before emitting its partial or damaged result.
        app = archive / "millionaire"
        hook = """"$TEST_PYTHON" -c 'from pathlib import Path; import sys; from tests.unit.quantide.data.test_v06_baseline_upgrade import _upgrade; _upgrade(Path(sys.argv[1]))' "$QUANTIDE_CONFIG_HOME" || exit 40"""
        marker = '[ -n "${APPLY_OUT:-}" ]'
        script = app.read_text()
        assert marker in script
        app.write_text(script.replace(marker, hook + "\n    " + marker))
        env.update(PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONDONTWRITEBYTECODE="1")
    result = _run(archive, env, tmp_path)
    calls = log.read_text()
    assert " migrate apply " in calls
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as connection:
        assert connection.execute("pragma user_version").fetchone() == (2 if committed else 1,)
    assert result.returncode != 0
    assert (root / "current").resolve() == old
    assert " service start" not in calls, calls
