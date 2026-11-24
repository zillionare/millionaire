"""Static (AST) scan that keeps a provider from hard-coding the answer key.

A provider is compared against the committed sample set, so a provider that can
read the sample files — or that carries a giant literal table of expected
values — can pass the tunnel without doing any real work.  The scan rejects
both patterns before the wind tunnel runs, and its rules are part of
``checker_version`` so changing them invalidates old verdicts.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

#: Substrings that betray a path into the sample bundle.
SAMPLE_PATH_MARKERS: tuple[str, ...] = ("samples/v1", "samples\\v1", "assets/samples")
#: A literal with more elements than this is a hard-coded answer table, not a
#: field mapping; the contract asks for tables split per dataset instead.
MAX_LITERAL_ELEMENTS = 50
SCAN_VERSION = "1.0.0"
_LITERAL_NODES = (ast.Set, ast.Dict, ast.Tuple, ast.List)


@dataclass(frozen=True)
class ScanFinding:
    """One static-scan refusal with the line that produced it."""

    code: str
    line: int
    message: str

    def as_dict(self) -> dict[str, object]:
        return {"code": self.code, "line": self.line, "message": self.message}


@dataclass(frozen=True)
class ScanResult:
    findings: tuple[ScanFinding, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return not self.findings

    def as_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "findings": [item.as_dict() for item in self.findings]}


def _string_findings(node: ast.AST) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Constant) or not isinstance(child.value, str):
            continue
        text = child.value.replace("\\\\", "/").replace("\\", "/")
        if any(marker.replace("\\\\", "/") in text for marker in SAMPLE_PATH_MARKERS):
            findings.append(
                ScanFinding("sample_path", child.lineno, "Provider 源码引用了样本集路径")
            )
    return findings


def _collection_size(node: ast.AST) -> int:
    if isinstance(node, ast.Dict):
        return len(node.keys)
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        return len(node.elts)
    return 0


def _literal_findings(tree: ast.AST) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, _LITERAL_NODES):
            continue
        size = _collection_size(node)
        if size > MAX_LITERAL_ELEMENTS:
            findings.append(
                ScanFinding(
                    "large_literal",
                    node.lineno,
                    f"单个字面量含 {size} 项（上限 {MAX_LITERAL_ELEMENTS}），"
                    "疑似硬编码答案表；请按数据集拆成多个小表",
                )
            )
    return findings


def scan_source(source: str, *, filename: str = "<provider>") -> ScanResult:
    """Scan one provider source string; a syntax error is reported, not raised."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return ScanResult(
            (ScanFinding("syntax_error", int(exc.lineno or 0), f"语法错误：{exc.msg}"),)
        )
    findings = [*_string_findings(tree), *_literal_findings(tree)]
    return ScanResult(tuple(sorted(findings, key=lambda item: (item.line, item.code))))


def scan_file(path: str | Path) -> ScanResult:
    """Scan one provider file on disk."""
    target = Path(path)
    try:
        source = target.read_text(encoding="utf-8")
    except OSError as exc:
        return ScanResult((ScanFinding("unreadable", 0, f"无法读取源码：{exc}"),))
    return scan_source(source, filename=str(target))


__all__ = [
    "MAX_LITERAL_ELEMENTS",
    "SAMPLE_PATH_MARKERS",
    "SCAN_VERSION",
    "ScanFinding",
    "ScanResult",
    "scan_file",
    "scan_source",
]
