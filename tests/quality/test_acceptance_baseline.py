"""The v0.5 acceptance baseline must match the machine-readable matrix.

Removing an acceptance criterion without updating the specification silently
loosens the release gate, so the spec's AC table and ``ACCEPTANCE_ENTRIES`` must
describe exactly the same set.  Withdrawn criteria stay visible in both places
with an explicit withdrawal marker.
"""

from __future__ import annotations

import re
from pathlib import Path

from quantide.audit.acceptance import (
    ENTRIES,
    WITHDRAWN_ACCEPTANCE,
    acceptance_keys,
    collect_manifest,
)

#: ``acceptance.md`` in the v0.5-001 spec only lists v0.5 criteria; the v0.4
#: entries live in their own spec.
_V05_PREFIX = "AC-50"

ROOT = Path(__file__).resolve().parents[2]
_SPEC = ROOT / ".louke/project/specs/v0.5-001-ai-factor-release/acceptance.md"
_ROW = re.compile(r"^\|\s*(AC-\d{4})\s*\|(.*)\|\s*$", re.MULTILINE)
_WITHDRAWN_MARKERS = ("已撤销", "withdrawn")


def _spec_rows() -> dict[str, str]:
    text = _SPEC.read_text(encoding="utf-8")
    return {match.group(1): match.group(2) for match in _ROW.finditer(text)}


def test_spec_lists_every_acceptance_criterion() -> None:
    rows = _spec_rows()
    expected = {key for key in acceptance_keys() if key.startswith(_V05_PREFIX)}
    assert set(rows) == expected


def test_active_entries_and_withdrawn_set_do_not_overlap() -> None:
    active = {entry.ac for entry in ENTRIES if entry.ac.startswith(_V05_PREFIX)}
    withdrawn = {entry.ac for entry in WITHDRAWN_ACCEPTANCE}
    assert not active & withdrawn


def test_withdrawn_entries_are_marked_in_the_spec() -> None:
    rows = _spec_rows()
    for item in WITHDRAWN_ACCEPTANCE:
        body = rows.get(item.ac)
        assert body is not None, f"{item.ac} missing from acceptance.md"
        assert any(marker in body for marker in _WITHDRAWN_MARKERS), (
            f"{item.ac} must be marked as withdrawn in acceptance.md"
        )
        assert item.withdrawn_on in body, f"{item.ac} must record the withdrawal date"
        record = ROOT / item.decision_record
        assert record.is_file(), f"{item.ac} decision record missing: {item.decision_record}"


def test_active_entries_are_not_marked_withdrawn() -> None:
    rows = _spec_rows()
    for entry in ENTRIES:
        if not entry.ac.startswith(_V05_PREFIX):
            continue
        body = rows[entry.ac]
        assert not any(marker in body for marker in _WITHDRAWN_MARKERS), (
            f"{entry.ac} is active in ACCEPTANCE_ENTRIES but marked withdrawn in acceptance.md"
        )


def test_v05_active_evidence_requires_exact_node_selectors_and_matches_collection() -> None:
    """Every active AC-50*/52*/53* entry must bind exact file::test selectors."""
    active = [
        entry
        for entry in ENTRIES
        if entry.ac.startswith(("AC-50", "AC-52", "AC-53"))
        and entry.status not in {"deferred", "withdrawn"}
    ]
    for entry in active:
        assert entry.evidence, f"{entry.ac} missing evidence"
        for selector in entry.evidence:
            assert "::" in selector, f"{entry.ac} binds whole file instead of node: {selector}"
            source = selector.split("::", 1)[0]
            assert (ROOT / source).is_file(), f"{entry.ac} missing test file: {source}"

    manifest = collect_manifest()
    for entry in active:
        assert manifest.get(entry.ac), f"{entry.ac} matched zero collected test nodes"
