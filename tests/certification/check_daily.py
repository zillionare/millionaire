"""Backwards-compatible entry point for the RC1 LightGBM1D regression."""

import argparse
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("all", "oracle", "replay"), default="all")
    mode = parser.parse_args().mode
    raise SystemExit(
        subprocess.call(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).with_name("check_strategies.py")),
                "--scenario",
                "lightgbm_1d",
                "--mode",
                mode,
            ]
        )
    )
