"""Independent reference generator for the three rule strategies.

Usage:
    python -I -B reference_rules.py <scenario> <fixture_root> <new_out>

Scenarios: ``monthly_ma``, ``rule_rotation``, ``rule_30m``.

``fixture_root`` is the directory that contains the unpacked ``controlled``
profile (``<fixture_root>/controlled/data``).  ``new_out`` must not exist yet.

Only the independently generated ``decisions.csv``, ``orders_fills.csv`` and
``daily_ledger.csv`` are written directly in ``new_out``. The script
never imports ``quantide`` and never reads a frozen expected answer.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd  # noqa: E402
from rules_common import write_csv  # noqa: E402
from rules_daily import monthly_ma, rule_rotation  # noqa: E402
from rules_rule30m import rule_30m  # noqa: E402

SCENARIOS = {
    "monthly_ma": (monthly_ma, "MonthlyMAStrategy"),
    "rule_rotation": (rule_rotation, "RuleRotationStrategy"),
    "rule_30m": (rule_30m, "Rule30mStrategy"),
}

OUTPUTS = ("decisions.csv", "orders_fills.csv", "daily_ledger.csv")


def _check_locations(fixture_root: Path, out_dir: Path) -> None:
    if not (fixture_root / "controlled" / "data").is_dir():
        raise SystemExit(f"fixture root has no controlled/data: {fixture_root}")
    if out_dir.exists():
        raise SystemExit(f"output directory already exists: {out_dir}")
    if out_dir == fixture_root or fixture_root in out_dir.parents:
        raise SystemExit("output directory must live outside the fixture root")
    repo_root = Path(__file__).resolve().parents[2]
    if out_dir == repo_root or repo_root in out_dir.parents:
        raise SystemExit("output directory must live outside the source checkout")


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        raise SystemExit(f"usage: {Path(argv[0]).name} <scenario> <fixture_root> <new_out>")
    scenario = argv[1]
    if scenario not in SCENARIOS:
        raise SystemExit(f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIOS)}")
    fixture_root = Path(argv[2]).resolve()
    out_dir = Path(argv[3]).resolve()
    _check_locations(fixture_root, out_dir)

    run, name = SCENARIOS[scenario]
    decisions, orders, ledger, _metrics = run(str(fixture_root))
    target = out_dir
    hashes = {}
    for filename, rows in zip(OUTPUTS, (decisions, orders, ledger), strict=True):
        hashes[f"{name}/{filename}"] = write_csv(pd.DataFrame(rows), target / filename)
    print(json.dumps(hashes, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
