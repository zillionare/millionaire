"""Acceptance sample set: manifest parsing, verification and local install.

The sample set is a small, discrete, plaintext fixture used to check provider
correctness.  It is not market data distribution and must never be wired into
backtest equity curves.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import polars as pl

from quantide.config.paths import get_app_config_dir
from quantide.core.atomic_files import write_json
from quantide.data.datasets.schema import ALL_DATASETS, DatasetId

SAMPLE_VERSION = "v3"
MANIFEST_NAME = "manifest.json"
MAX_FILE_BYTES = 500 * 1024


class SampleSetError(ValueError):
    """The bundled sample set is missing, corrupt or inconsistent."""


@dataclass(frozen=True)
class SampleFile:
    """One dataset file in the sample set with its recorded checksum."""

    dataset: DatasetId
    file: str
    sha256: str
    rows: int
    start: str | None = None
    end: str | None = None


@dataclass(frozen=True)
class SampleManifest:
    """The versioned sample set description."""

    sample_version: str
    generated_at: str
    datasets: dict[DatasetId, SampleFile]
    cases: dict[str, tuple[str, ...]]

    @property
    def sample_digest(self) -> str:
        """Hash every declared file's sha256 so content edits invalidate PASS."""
        payload = {key: item.sha256 for key, item in sorted(self.datasets.items())}
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @property
    def fingerprint(self) -> str:
        payload = {
            "sample_version": self.sample_version,
            "sample_digest": self.sample_digest,
            "datasets": {
                key: {"sha256": item.sha256, "rows": item.rows}
                for key, item in sorted(self.datasets.items())
            },
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def bundled_sample_dir() -> Path:
    """Return the read-only sample directory shipped with the package."""
    return Path(__file__).resolve().parents[2] / "assets" / "samples" / SAMPLE_VERSION


def installed_sample_dir() -> Path:
    """Return the writable installed copy under the app config directory."""
    return get_app_config_dir() / "samples" / SAMPLE_VERSION


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_manifest(payload: dict[str, Any], root: Path) -> SampleManifest:
    version = str(payload.get("sample_version") or "").strip()
    if not version:
        raise SampleSetError("manifest 缺少 sample_version")
    datasets_payload = payload.get("datasets")
    if not isinstance(datasets_payload, dict) or not datasets_payload:
        raise SampleSetError("manifest 缺少 datasets")
    datasets: dict[DatasetId, SampleFile] = {}
    for key, entry in datasets_payload.items():
        if not isinstance(entry, dict):
            raise SampleSetError(f"manifest 数据集 {key} 不是对象")
        if key not in ALL_DATASETS:
            raise SampleSetError(f"manifest 数据集 ID 非法：{key}")
        datasets[cast(DatasetId, key)] = SampleFile(
            dataset=cast(DatasetId, key),
            file=str(entry.get("file") or ""),
            sha256=str(entry.get("sha256") or ""),
            rows=int(entry.get("rows") or 0),
            start=entry.get("start"),
            end=entry.get("end"),
        )
    cases_payload = payload.get("cases") or {}
    cases = {
        str(group): tuple(str(case) for case in values)
        for group, values in cases_payload.items()
        if isinstance(values, list)
    }
    return SampleManifest(
        sample_version=version,
        generated_at=str(payload.get("generated_at") or ""),
        datasets=datasets,
        cases=cases,
    )


def load_manifest(root: Path | None = None) -> SampleManifest:
    """Read and structurally validate the manifest; never trusts the files yet."""
    directory = root or bundled_sample_dir()
    path = directory / MANIFEST_NAME
    if not path.exists():
        raise SampleSetError(f"样本集 manifest 不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SampleSetError("manifest 不是 JSON 对象")
    return _parse_manifest(payload, directory)


def verify_samples(root: Path | None = None) -> SampleManifest:
    """Verify checksums, row counts and size budget for every declared file."""
    directory = root or bundled_sample_dir()
    manifest = load_manifest(directory)
    for item in manifest.datasets.values():
        path = directory / item.file
        if not path.exists():
            raise SampleSetError(f"样本文件缺失：{item.file}")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise SampleSetError(
                f"样本文件 {item.file} 为 {size} 字节，超过 {MAX_FILE_BYTES} 字节上限"
            )
        digest = file_sha256(path)
        if digest != item.sha256:
            raise SampleSetError(f"样本文件 {item.file} 的 sha256 不匹配")
        rows = pl.read_parquet(path).height
        if rows != item.rows:
            raise SampleSetError(f"样本文件 {item.file} 行数为 {rows}，manifest 记录 {item.rows}")
    return manifest


def _sample_file(
    directory: Path, manifest: SampleManifest, dataset: DatasetId
) -> pl.DataFrame | None:
    item = manifest.datasets.get(dataset)
    if item is None:
        return None
    return pl.read_parquet(directory / item.file)


def _standard_bars_1d(
    frame: pl.DataFrame, directory: Path, manifest: SampleManifest
) -> pl.DataFrame:
    """Assemble the 12-column minimum daily view from the legacy sample files.

    The committed v3 sample splits adjust/limit into separate files and does
    not carry them on every historical bar.  Wind-tunnel comparisons need those
    fields on the bar frame; a missing sample value stays NULL and means "no
    oracle for this row", never an invented 1.0/False/0.

    ST is deliberately not joined in: acceptance compares the standalone
    ``st_status`` dataset, and a bar frame's ``is_st`` is runtime convenience
    only.  Keeping it NULL here prevents a fused ST column from becoming an
    accidental oracle.
    """
    from quantide.data.datasets.schema import schema_for

    columns = list(schema_for("bars:1d").columns)
    result = frame.drop(
        [
            name
            for name in ("price_status", "turnover_rate", "turnover_status")
            if name in frame.columns
        ]
    )
    sources: dict[str, tuple[DatasetId, tuple[str, ...]]] = {
        "adjust": ("adj_factor", ("adjust",)),
        "up_limit": ("limit_price", ("up_limit", "down_limit")),
        "down_limit": ("limit_price", ("up_limit", "down_limit")),
    }
    for target, (dataset, fields) in sources.items():
        if target in result.columns:
            continue
        extra = _sample_file(directory, manifest, dataset)
        if extra is None or "date" not in extra.columns or "asset" not in extra.columns:
            result = result.with_columns(
                pl.lit(None, dtype=schema_for("bars:1d").columns[target]).alias(target)
            )
            continue
        selected = [name for name in ("date", "asset", *fields) if name in extra.columns]
        result = result.join(
            extra.select(selected).unique(["date", "asset"], keep="last"),
            on=["date", "asset"],
            how="left",
        )
    if "is_st" not in result.columns:
        result = result.with_columns(pl.lit(None, dtype=pl.Boolean).alias("is_st"))
    extras = [name for name in ("sec_type", "case", "layer") if name in result.columns]
    return result.select([*columns, *extras])


def _standard_bars_30m(frame: pl.DataFrame) -> pl.DataFrame:
    """Project the 30-minute sample onto date/asset/OHLCV/amount."""
    from quantide.data.datasets.schema import schema_for

    columns = list(schema_for("bars:30m").columns)
    result = frame.drop([name for name in ("price_status",) if name in frame.columns])
    if "amount" not in result.columns:
        result = result.with_columns(pl.lit(None, dtype=pl.Float64).alias("amount"))
    extras = [name for name in ("sec_type", "case", "layer") if name in result.columns]
    return result.select([*columns, *extras])


def read_sample(
    dataset: DatasetId,
    root: Path | None = None,
    *,
    layer: str | None = None,
) -> pl.DataFrame:
    """Read one sample dataset in its current canonical comparison shape."""
    directory = root or bundled_sample_dir()
    manifest = load_manifest(directory)
    frame = _sample_file(directory, manifest, dataset)
    if frame is None:
        return pl.DataFrame()
    if dataset == "bars:1d":
        frame = _standard_bars_1d(frame, directory, manifest)
    elif dataset == "bars:30m":
        frame = _standard_bars_30m(frame)
    if layer and "layer" in frame.columns:
        frame = frame.filter(pl.col("layer") == layer)
    return frame


def _already_installed(target: Path, version: str) -> bool:
    if not target.exists():
        return False
    try:
        existing = verify_samples(target)
    except SampleSetError:
        return False
    return existing.sample_version == version


def _clear_staging(staging: Path) -> None:
    if staging.exists():
        for stale in staging.iterdir():
            stale.unlink()
    staging.mkdir(exist_ok=True)


def _copy_into_staging(manifest: SampleManifest, source: Path, staging: Path) -> None:
    for item in manifest.datasets.values():
        (staging / item.file).write_bytes((source / item.file).read_bytes())
    payload = json.loads((source / MANIFEST_NAME).read_text(encoding="utf-8"))
    write_json(staging / MANIFEST_NAME, payload)
    verify_samples(staging)


def install_samples(*, force: bool = False, root: Path | None = None) -> dict[str, Any]:
    """Verify the bundled set and copy it into the app config directory."""
    manifest = verify_samples(root)
    source = root or bundled_sample_dir()
    target = installed_sample_dir()
    if not force and _already_installed(target, manifest.sample_version):
        return {
            "sample_version": manifest.sample_version,
            "target": str(target),
            "installed": False,
            "reason": "already installed",
        }
    target.mkdir(parents=True, exist_ok=True)
    staging = target / ".staging"
    _clear_staging(staging)
    try:
        _copy_into_staging(manifest, source, staging)
        for path in staging.iterdir():
            path.replace(target / path.name)
    except Exception:
        for leftover in staging.glob("*"):
            leftover.unlink(missing_ok=True)
        staging.rmdir()
        raise
    staging.rmdir()
    return {
        "sample_version": manifest.sample_version,
        "target": str(target),
        "installed": True,
        "reason": "installed",
    }
