"""Local-only, bounded evidence for repairing an observed wire declaration."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from quantide.core.atomic_files import atomic_path
from quantide.providers import quote_wire
from quantide.providers.quote_plan import binding, digest, normalize, parse_plan
from quantide.providers.workshop import QuoteError, Row, opening_minute, read_batch
from quantide.service import quote_day

_MAX_BYTES = 32 * 1024**2
_MAX_FRAMES = 320
_HEADER = 30  # ISO naive exchange timestamp with microseconds + 4-byte payload length
_INVALID = "回放样本不完整、已变更或不属于当前观察，请重新观察。"


def _seed(path: Path, state: Row) -> str:
    keys = ("day", "identity", "run_id", "symbols")
    return digest(json.dumps([path.stem, *[state[k] for k in keys]]))


def _chain(previous: str, entry: bytes) -> str:
    return hashlib.sha256(previous.encode() + entry).hexdigest()


def _file(path: Path) -> Path:
    target = path.with_suffix(".frames")
    if target.is_symlink():
        raise QuoteError(_INVALID)
    return target


def reset(path: Path) -> None:
    """Keep one preceding capture per draft, separately from the new run."""
    target = _file(path)
    if target.exists():
        target.replace(path.with_suffix(".previous.frames"))


def record(path: Path, state: Row, raw: bytes, received: dt.datetime) -> None:
    """Append a response even when its decoder failed. Never put payloads in reports."""
    target = _file(path)
    entry = received.isoformat(timespec="microseconds").encode() + len(raw).to_bytes(4) + raw
    count = state.get("frames", 0)
    size = state.get("frame_bytes", 0) + len(entry)
    if count >= _MAX_FRAMES or size > _MAX_BYTES:
        raise QuoteError("本次观察超过本地回放容量，请减少观察证券数量。")
    if count:
        if target.stat().st_size != state["frame_bytes"]:
            raise QuoteError(_INVALID)
        with target.open("ab") as stream:
            stream.write(entry)
    else:
        with atomic_path(target) as tmp:
            tmp.write_bytes(entry)
            reset(path)
    previous = state.get("frame_digest") or _seed(path, state)
    state.update(frames=count + 1, frame_bytes=size, frame_digest=_chain(previous, entry))


def _frames(path: Path, state: Row) -> Iterator[tuple[dt.datetime, bytes]]:
    target = _file(path)
    size = target.stat().st_size
    if not 0 < size <= _MAX_BYTES or size != state.get("frame_bytes"):
        raise QuoteError(_INVALID)
    chain = _seed(path, state)
    with target.open("rb") as stream:
        for _ in range(state["frames"]):
            header = stream.read(_HEADER)
            length = int.from_bytes(header[-4:])
            if len(header) != _HEADER or length > 2 * 1024**2:
                raise QuoteError(_INVALID)
            raw = stream.read(length)
            if len(raw) != length:
                raise QuoteError(_INVALID)
            chain = _chain(chain, header + raw)
            yield dt.datetime.fromisoformat(header[:-4].decode("ascii")), raw
        if stream.read(1) or chain != state.get("frame_digest"):
            raise QuoteError(_INVALID)


def _shape(plan: Row, raw: bytes) -> str:
    """Give the model only numeric positions and arities, never upstream strings."""
    if not plan["separator"]:
        return "JSON 数据，请核对列表层级、字段和单位。"
    text = raw[:12000].decode(plan["encoding"], errors="replace")
    line = text.partition(";" if plan["prefix"] else "\n")[0].strip()
    cells = line.split(plan["separator"], 256)
    parts = []
    for i, cell in enumerate(cells):
        if re.fullmatch(r"\d+(?:\.\d+)?(?:[/:]\d+(?:\.\d+)?){1,8}", cell):
            sep = "/" if "/" in cell else ":"
            parts.append(f"{i} 列有 {len(cell.split(sep))} 个数值分量，以 {sep} 分隔")
    return f"首条记录约 {len(cells)} 列。" + "；".join(parts[:8])


def _rebuild(
    plan: Row, state: Row, frames: list[tuple[dt.datetime, bytes]], cancel: threading.Event | None
) -> Row:
    rebuilt: Row = {"assets": {}, "symbols": state["symbols"], "day": state["day"]}
    for received, raw in frames:
        if cancel and cancel.is_set():
            raise QuoteError("已停止回放。")
        rows = read_batch(
            lambda _, data=raw: quote_wire.decode_bytes(plan, data),
            lambda row: normalize(plan, row, live=True),
            state["symbols"],
            live=True,
            received=received,
        )
        if (
            not rows
            and not opening_minute(received)
            and not (dt.time(13) <= received.time() < dt.time(13, 1))
        ):
            raise QuoteError("已记录的报文未能解析出任何报价。")
        for row in rows:
            quote_day.accumulate(rebuilt, row, received)
    if set(rebuilt["assets"]) != set(state["symbols"]):
        raise QuoteError("回放未覆盖全部原始证券。")
    return rebuilt


@dataclass(frozen=True, repr=False)
class Repair:
    """Bind retained evidence to a repair round in the owning session."""

    path: Path
    state: Row
    original: Row
    frames: list[tuple[dt.datetime, bytes]]
    references: dict[str, Row]

    @classmethod
    def open(cls, path: Path, source: str, state: Row) -> Repair:
        plan = parse_plan(source)
        if (
            plan["source"] != "wire"
            or state.get("status") != "FAIL"
            or state.get("fingerprint") != digest(source)
            or state.get("identity") != binding(source, plan["endpoint"])
            or quote_day.sample_issue(state["symbols"])
            or not 0 < state.get("frames", 0) <= _MAX_FRAMES
        ):
            raise QuoteError(_INVALID)
        try:
            frames = list(_frames(path, state))
        except (OSError, ValueError, KeyError) as exc:
            raise QuoteError(_INVALID) from exc
        refs = state.get("reference_rows") or {}
        if state.get("differences") and not refs:
            raise QuoteError(_INVALID)
        return cls(path, state, plan, frames, refs)

    def instruction(self) -> str:
        return (
            f"\n本轮已绑定 {len(self.frames)} 批本地报文。"
            + _shape(self.original, self.frames[-1][1])
            + "请直接调用 write_quote_plan，plan 只传需修正的字段（fields 可局部修改）"
            "和更新的自造 sample。"
            "保留原服务和查阅证据，无需重新检索。系统将自动回放，按诊断继续修复，最多三次。"
            "若成交额有偏差，检查组合列是否含未取整的累计成交额。回放不等于通过一日观察。"
        )

    def candidate(self, patch: Row) -> Row:
        if not isinstance(patch, dict) or set(patch) - {
            "fields",
            "amount",
            "volume",
            "sample",
            "prefix",
            "encoding",
            "separator",
            "rows_key",
        }:
            raise QuoteError("只修改解析字段、单位、样例或格式，不能更换观察目标。")
        fields = {**self.original["fields"], **patch.get("fields", {})}
        candidate = {**self.original, **patch, "fields": fields}
        if all(candidate[k] == v for k, v in self.original.items() if k != "sample"):
            raise QuoteError("未修改解析方案。仅修改自造样例不能修复真实报文。")
        return candidate

    def check(self, path: Path, plan: Row, cancel: threading.Event | None) -> str:
        if (
            path != self.path
            or digest(path.read_text(encoding="utf-8")) != self.state["fingerprint"]
        ):
            raise QuoteError(_INVALID)
        replayed = _rebuild(plan, self.state, self.frames, cancel)
        if cancel and cancel.is_set():
            raise QuoteError("已停止回放。")
        if digest(path.read_text(encoding="utf-8")) != self.state["fingerprint"]:
            raise QuoteError(_INVALID)
        conclusion = "仅验证了解析和时序，未验证完整交易日"
        if self.references:
            status, message = quote_day.reconcile(replayed, self.references)
            if status == "FAIL":
                raise QuoteError(
                    "回放仍不一致：" + "；".join(quote_day.difference_lines(replayed)[:3])
                )
            if status != "PASS":
                raise QuoteError("回放证据不足：" + message)
            conclusion = (
                "达到原交易日多数匹配标准"
                if replayed["differences"]
                else "与原交易日未复权日线一致"
            )
        return f"已回放 {len(self.frames)} 批、{len(replayed['assets'])} 只证券，{conclusion}。"
