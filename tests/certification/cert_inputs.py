"""Fixture integrity and isolated extraction shared by the offline certification command."""

import hashlib
import json
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

ASSETS = Path(__file__).resolve().parents[1] / "assets/strategy_certification"


def verify(folder, manifest, outputs):
    expected = manifest["output_sha256"]
    if set(expected) != outputs:
        raise ValueError("Incomplete strategy baseline manifest")
    for name, want in expected.items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != want:
            raise ValueError(f"{folder / name}: differs from the frozen SHA-256")


def extract_controlled(target, manifest):
    archive = ASSETS / manifest["input"]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != manifest["input_sha256"]:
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
            if name in tables and hashlib.sha256(content).hexdigest() != tables[name]["sha256"]:
                raise ValueError(f"Invalid table: {name}")
            dest = target.joinpath(*path.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as output:
                output.write(content)
    return target / "controlled"
