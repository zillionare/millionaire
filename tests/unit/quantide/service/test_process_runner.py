"""Worker crash diagnostics: exit code, signal name and a bounded stderr tail."""

from __future__ import annotations

import os
import signal
import sys

import pytest

from quantide.service.process_runner import FAILED, SUCCEEDED, run_isolated


def _ok_value() -> int:
    return 42


def _exit_with_code() -> None:
    print("diagnostic line before exit", file=sys.stderr, flush=True)
    os._exit(7)


def _exit_without_stderr() -> None:
    os._exit(3)


def _crash_with_signal() -> None:
    os.write(2, b"native abort evidence\n")
    os.kill(os.getpid(), signal.SIGABRT)


def _noisy_stderr_then_exit() -> None:
    for index in range(200):
        print(f"noisy stderr line {index:04d} " + "x" * 60, file=sys.stderr)
    print("final meaningful line", file=sys.stderr, flush=True)
    os._exit(5)


def test_successful_worker_is_unaffected_by_stderr_redirection() -> None:
    outcome = run_isolated(_ok_value, timeout=30)
    assert outcome.status == SUCCEEDED
    assert outcome.value == 42


def test_exit_code_is_reported_with_stderr_tail() -> None:
    outcome = run_isolated(_exit_with_code, timeout=30)
    assert outcome.status == FAILED
    assert outcome.error.startswith("worker exited without a result")
    assert "exit code 7" in outcome.error
    assert "diagnostic line before exit" in outcome.error


def test_exit_without_stderr_keeps_clear_status() -> None:
    outcome = run_isolated(_exit_without_stderr, timeout=30)
    assert outcome.error == "worker exited without a result (exit code 3)"


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal exit codes differ on Windows")
def test_native_signal_crash_names_the_signal() -> None:
    outcome = run_isolated(_crash_with_signal, timeout=30)
    assert outcome.status == FAILED
    assert "signal SIGABRT (-6)" in outcome.error
    assert "native abort evidence" in outcome.error


def test_stderr_summary_is_bounded_and_keeps_the_last_lines() -> None:
    outcome = run_isolated(_noisy_stderr_then_exit, timeout=30)
    assert outcome.status == FAILED
    assert "exit code 5" in outcome.error
    _, _, summary = outcome.error.partition("; stderr: ")
    assert summary
    assert len(summary) <= 400
    assert "final meaningful line" in summary
    assert "noisy stderr line 0000" not in summary
    assert "\n" not in summary
