"""On-demand LightGBM1D certification; no run mode writes or updates the golden files."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
ASSETS = REPO / "tests/assets/strategy_certification"
GOLD = ASSETS / "lightgbm_1d"
OUTPUTS = {
    "decisions.csv",
    "orders_fills.csv",
    "daily_ledger.csv",
    "training.csv",
    "framework_liquidation.csv",
    "summary.json",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(folder, manifest):
    expected = manifest["output_sha256"]
    if set(expected) != OUTPUTS:
        raise ValueError("Incomplete daily baseline manifest")
    for name, want in expected.items():
        if digest((folder / name).read_bytes()) != want:
            raise ValueError(f"{folder / name}: differs from the frozen SHA-256")


def extract_controlled(target, manifest):
    archive = ASSETS / manifest["input"]
    if digest(archive.read_bytes()) != manifest["input_sha256"]:
        raise ValueError("RC1 market input digest mismatch")
    target.mkdir(exist_ok=False)
    with ZipFile(archive) as zf:
        tables = json.loads(zf.read("manifest.json"))["tables"]
        for name in zf.namelist():
            if not name.startswith("controlled/data/") or name.endswith("/"):
                continue
            path = PurePosixPath(name)
            if ".." in path.parts or "\\" in name or ":" in name:
                raise ValueError(f"Invalid fixture member: {name}")
            content = zf.read(name)
            if name in tables and digest(content) != tables[name]["sha256"]:
                raise ValueError(f"Invalid table: {name}")
            dest = target.joinpath(*path.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as output:
                output.write(content)
    return target / "controlled"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["all", "oracle", "replay"], default="all")
    args = parser.parse_args()
    sys.path.insert(0, str(REPO))
    from scripts.artifact_paths import artifact_root

    root = artifact_root()
    root.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="cert-1d-", dir=root))
    print(f"Run evidence: {run}", flush=True)
    manifest = json.loads((GOLD / "manifest.json").read_text())
    verify(GOLD, manifest)
    home = extract_controlled(run / "input", manifest)
    env = {
        **os.environ,
        "TZ": "Asia/Shanghai",
        "QUANTIDE_DATA_HOME": str(home),
        "QUANTIDE_CONFIG_HOME": str(run / "config"),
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
    if args.mode in ("all", "oracle"):
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(HERE / "daily_oracle.py"),
                str(home.parent),
                str(run / "rebuilt"),
            ],
            cwd=REPO,
            env=env,
            check=True,
        )
        verify(run / "rebuilt", manifest)
        print(
            "PASS: all six independently rebuilt golden files match their frozen hashes.",
            flush=True,
        )
    if args.mode in ("all", "replay"):
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import sys,json;from pathlib import Path;sys.path[:0]=sys.argv[1:3];"
                "from daily_actual import run; home,out=map(Path,sys.argv[3:]);"
                '(out/"actual.json").write_text(json.dumps(run(home,out),default=str))',
                str(REPO),
                str(HERE),
                str(home),
                str(run),
            ],
            cwd=REPO,
            env=env,
            check=True,
        )
        sys.path.insert(0, str(HERE))
        from daily_compare import compare

        compare(GOLD, json.loads((run / "actual.json").read_text()))
        print("PASS: production replay matches the frozen daily baseline.")


if __name__ == "__main__":
    main()
