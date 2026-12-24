"""Release qualification of shipped factor implementations, not local market audits."""

from __future__ import annotations

import hashlib
from functools import cache
from pathlib import Path

from quantide.factors.alpha import FACTOR_VERSION, FEATURE_COLS
from quantide.factors.minute_factors import MINUTE_FACTOR_PLUGINS

# Pin the implementation and the rules that produced the release evidence.
# Update only after the complete daily and intraday certification tests pass.
_RELEASE_DIGEST = "a49b1cefa2a4b205e63577cf88561bdb13db5e76078392a5593197531cedf95b"
_SOURCES = (
    "factors/alpha.py",
    "factors/metadata.py",
    "factors/minute_factors.py",
    "factors/plugin_worker.py",
    "factors/plugins.py",
    "audit/factor.py",
    "audit/plugin_factor.py",
    "audit/checks.py",
    "audit/cutoffs.py",
    "audit/future.py",
    "audit/runner.py",
    "audit/models.py",
)


@cache
def factor_release_digest() -> str:
    """Fingerprint the installed code once per service process."""
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for relative in _SOURCES:
        digest.update(relative.encode())
        digest.update(hashlib.sha256((root / relative).read_bytes()).digest())
    return digest.hexdigest()


def release_qualified(factor_id: str, source_hash: str) -> bool:
    """Only attest known implementations with matching audit code and source."""
    expected = next(
        (p.source_hash for p in MINUTE_FACTOR_PLUGINS if p.factor_id == factor_id), None
    )
    if factor_id in FEATURE_COLS:
        expected = FACTOR_VERSION
    if not expected or source_hash != expected:
        return False
    try:
        return factor_release_digest() == _RELEASE_DIGEST
    except OSError:
        return False
