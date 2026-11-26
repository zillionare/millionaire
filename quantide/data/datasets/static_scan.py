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
SAMPLE_PATH_MARKERS: tuple[str, ...] = ("samples/v", "assets/samples")
#: A literal with more elements than this is a hard-coded answer table, not a
#: field mapping; the contract asks for tables split per dataset instead.
MAX_LITERAL_ELEMENTS = 50
#: R-03: modules that hold the answer key or the comparison logic.  A provider
#: that imports them can return the expected values directly and pass without
#: doing any work, so importing them is refused.
BANNED_IMPORTS: tuple[str, ...] = (
    "quantide.data.datasets.samples",
    "quantide.data.datasets.wind_tunnel",
    "quantide.data.datasets.compare",
    "quantide.data.datasets.registry",
    "quantide.data.datasets.static_scan",
)
#: Names that turn a string into arbitrary code at import time (R-03).
BANNED_NAMES: tuple[str, ...] = ("importlib", "__import__", "exec", "eval")
SCAN_VERSION = "1.1.0"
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


def _import_findings(node: ast.AST) -> list[ScanFinding]:
    """Reject imports of the answer key and dynamic-import builtins (R-03)."""
    findings: list[ScanFinding] = []
    for child in ast.walk(node):
        finding = _node_import_finding(child)
        if finding is not None:
            findings.append(finding)
    return findings


def _node_import_finding(child: ast.AST) -> ScanFinding | None:
    """Return the refusal for one AST node, or ``None`` when it is clean."""
    if isinstance(child, ast.Import):
        return _import_alias_finding(child)
    if isinstance(child, ast.ImportFrom):
        return _import_from_finding(child)
    if isinstance(child, ast.Name) and child.id in BANNED_NAMES:
        return ScanFinding("dynamic_exec", child.lineno, f"Provider 不得使用动态执行：{child.id}")
    if (
        isinstance(child, ast.Attribute)
        and isinstance(child.value, ast.Name)
        and child.value.id in {"importlib", "builtins"}
    ):
        return ScanFinding(
            "dynamic_exec",
            child.lineno,
            f"Provider 不得使用动态执行：{child.value.id}.{child.attr}",
        )
    return None


def _import_alias_finding(node: ast.Import) -> ScanFinding | None:
    for alias in node.names:
        if _banned_module(alias.name) or alias.name.split(".")[-1] in BANNED_NAMES:
            return ScanFinding(
                "answer_key_import",
                node.lineno,
                f"Provider 不得导入比对/样本模块：{alias.name}",
            )
    return None


def _import_from_finding(node: ast.ImportFrom) -> ScanFinding | None:
    module = node.module or ""
    # ``from quantide.data.datasets import samples`` names the module in the
    # imported alias, not in ``module``.
    targets = [module, *(f"{module}.{alias.name}" for alias in node.names)]
    banned = (
        any(_banned_module(target) for target in targets)
        or module.split(".")[-1] in BANNED_NAMES
        or any(alias.name in BANNED_NAMES for alias in node.names)
    )
    if not banned:
        return None
    return ScanFinding(
        "answer_key_import",
        node.lineno,
        f"Provider 不得导入比对/样本模块：{module}",
    )


def _banned_module(module: str) -> bool:
    """Whether ``module`` is, or is a submodule of, a banned answer-key module."""
    return any(module == banned or module.startswith(banned + ".") for banned in BANNED_IMPORTS)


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
    findings = [
        *_string_findings(tree),
        *_import_findings(tree),
        *_literal_findings(tree),
    ]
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
    "BANNED_IMPORTS",
    "BANNED_NAMES",
    "MAX_LITERAL_ELEMENTS",
    "SAMPLE_PATH_MARKERS",
    "SCAN_VERSION",
    "ScanFinding",
    "ScanResult",
    "scan_file",
    "scan_source",
]
