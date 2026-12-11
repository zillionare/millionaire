"""On-demand independent numerical regression. No mode updates the golden files."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SCENARIOS = (
    "dual_ma",
    "monthly_ma",
    "rule_rotation",
    "rule_30m",
    "lightgbm_1m",
    "lightgbm_30m",
    "lightgbm_1d",
)


def certify(scenario, mode, parent, *, explicit_dual=False):
    if scenario == "dual_ma":
        # This is the pre-existing observed-data golden test, not a controlled oracle.
        if mode == "oracle":
            if explicit_dual:
                raise ValueError("dual_ma uses the existing golden fixture; use --mode replay")
            print(
                "dual_ma: existing public golden; no oracle rebuild for this scenario.", flush=True
            )
            return
        junit = parent / "dual_ma.xml"
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-q",
                "tests/e2e/backtest/test_dual_ma_accuracy.py",
                "--strict-markers",
                "--runxfail",
                "--disable-socket",
                "--allow-unix-socket",
                f"--junitxml={junit}",
            ],
            cwd=REPO,
            check=True,
        )
        subprocess.run(
            [sys.executable, "-B", "-m", "scripts.check_test_results", str(junit)],
            cwd=REPO,
            check=True,
        )
        print("PASS dual_ma: production replay matches the historical public golden.", flush=True)
        return
    from cert_inputs import ASSETS, extract_controlled, verify

    gold = ASSETS / scenario
    manifest = json.loads((gold / "manifest.json").read_text())
    outputs = {
        "decisions.csv",
        "orders_fills.csv",
        "daily_ledger.csv",
        "framework_liquidation.csv",
        "summary.json",
    }
    if scenario.startswith("lightgbm_"):
        outputs.add("training.csv")
    verify(gold, manifest, outputs)
    run = parent / scenario
    run.mkdir()
    home = extract_controlled(run / "input", manifest)
    env = {
        **os.environ,
        "TZ": "Asia/Shanghai",
        "QUANTIDE_CONFIG_HOME": str(run / "config"),
        "QUANTIDE_DATA_HOME": str(home),
        "QUANTIDE_LOG_HOME": str(run / "logs"),
        **dict.fromkeys(
            (
                "OMP_NUM_THREADS",
                "OPENBLAS_NUM_THREADS",
                "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS",
                "POLARS_MAX_THREADS",
            ),
            "1",
        ),
    }

    def child(*args):
        subprocess.run([sys.executable, "-I", "-B", *map(str, args)], cwd=REPO, env=env, check=True)

    if mode in ("all", "oracle"):
        rebuilt = run / "rebuilt"
        refs = {
            "lightgbm_1d": "daily_oracle.py",
            "lightgbm_1m": "reference_1m.py",
            "lightgbm_30m": "reference_30m.py",
        }
        if scenario in refs:
            child(HERE / refs[scenario], home.parent, rebuilt)
        else:
            child(HERE / "reference_rules.py", scenario, home.parent, rebuilt)
        if scenario != "lightgbm_1d":
            from reference_close import finish_reference

            finish_reference(scenario, rebuilt)
        verify(rebuilt, manifest, outputs)
        print(
            f"PASS {scenario}: independent reference reproduced {len(outputs)} frozen hashes.",
            flush=True,
        )
    if mode in ("all", "replay"):
        child(HERE / "run_production.py", scenario, home, run)
        actual = json.loads((run / "actual.json").read_text())
        if scenario == "lightgbm_1d":
            from daily_compare import compare

            compare(gold, actual)
        else:
            from scenario_compare import compare_scenario

            compare_scenario(scenario, gold, actual)
        print(f"PASS {scenario}: production replay matches frozen results.", flush=True)


def main():
    sys.path[:0] = [str(HERE), str(REPO)]
    from scripts.artifact_paths import artifact_root

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--scenario",
        choices=SCENARIOS,
        action="append",
        help="repeat to select multiple; default: all seven strategies",
    )
    p.add_argument("--mode", choices=("all", "oracle", "replay"), default="all")
    args = p.parse_args()
    root = artifact_root()
    root.mkdir(parents=True, exist_ok=True)
    parent = Path(tempfile.mkdtemp(prefix="strategy-cert-", dir=root))
    print(f"Run evidence: {parent}", flush=True)
    for scenario in dict.fromkeys(args.scenario or SCENARIOS):
        certify(scenario, args.mode, parent, explicit_dual=bool(args.scenario))


if __name__ == "__main__":
    main()
