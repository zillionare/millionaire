"""Provider sync response exit-code matrix."""

from __future__ import annotations

from types import SimpleNamespace

from quantide.data.datasets.store import SyncResult
from quantide.service.cli_exit import EXIT_CONTRACT, EXIT_INSUFFICIENT
from quantide.service.provider_cli import _sync_success_response


def _plan(*, refused=(), failed_slices=(), skipped=()):
    return SimpleNamespace(
        refused=tuple(refused),
        failed_slices=tuple(failed_slices),
        results=(
            SyncResult(
                dataset="st_status",
                rows_written=1,
                rows_merged_into_daily=0,
                rows_written_to_aux=1,
                skipped=tuple(skipped),
            ),
        ),
        as_dict=lambda: {
            "refused": list(refused),
            "failed_slices": list(failed_slices),
        },
    )


def test_provider_sync_exit_code_matrix() -> None:
    payload, code = _sync_success_response(_plan())
    assert code == 0 and payload["ok"] and payload["status"] == "OK"

    payload, code = _sync_success_response(
        _plan(failed_slices=({"dataset": "st_status", "market": "SZ"},))
    )
    assert code == EXIT_INSUFFICIENT
    assert not payload["ok"] and payload["status"] == "PARTIAL"

    payload, code = _sync_success_response(
        _plan(
            refused=(
                {
                    "code": "not_enabled",
                    "key": "st_status|SZ|-",
                    "message": "not enabled",
                },
            )
        )
    )
    assert code == EXIT_CONTRACT
    assert not payload["ok"] and payload["status"] == "PARTIAL"

    payload, code = _sync_success_response(_plan(skipped=("not_writable",)))
    assert code == EXIT_CONTRACT
    assert not payload["ok"] and payload["status"] == "PARTIAL"
