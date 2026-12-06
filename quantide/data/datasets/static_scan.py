"""Static (AST) scan that keeps a provider from hard-coding the answer key.

A provider is compared against the committed sample set, so a provider that can
read the sample files — or that carries a giant literal table of expected
values — can pass the tunnel without doing any real work.  The scan enforces a
strict ``quantide.*`` module allowlist plus a ban on dynamic execution and
module-table introspection before the wind tunnel runs, and its rules are part
of ``checker_version`` so changing them invalidates old verdicts.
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
#: R-03: Strict allowlist of ``quantide.*`` modules a provider may import.
#: Only the Provider SDK modules are permitted; internal sample, comparison,
#: registry, wind-tunnel, builtin-fetch and service modules are all refused.
ALLOWED_QUANTIDE_MODULES: frozenset[str] = frozenset(
    {
        "quantide.data.datasets.ports",
        "quantide.data.datasets.schema",
        "quantide.data.datasets.errors",
    }
)
#: Internal modules explicitly outside ``ALLOWED_QUANTIDE_MODULES`` (kept for
#: documentation/diagnostics compatibility; enforcement uses the allowlist).
BANNED_IMPORTS: tuple[str, ...] = (
    "quantide.data.datasets.samples",
    "quantide.data.datasets.wind_tunnel",
    "quantide.data.datasets.compare",
    "quantide.data.datasets.registry",
    "quantide.data.datasets.static_scan",
)
#: Modules whose import is forbidden regardless of submodule or alias (R-03).
BANNED_MODULE_PREFIXES: tuple[str, ...] = ("importlib", "builtins", "_imp", "runpy")
#: Names that turn a string into code or expose raw import/builtins state (R-03).
BANNED_NAMES: tuple[str, ...] = (
    "importlib",
    "__import__",
    "exec",
    "eval",
    "compile",
    "builtins",
    "__builtins__",
)
#: Sensitive attributes exposing builtins, globals, or interpreter internals (R-03).
BANNED_ATTRS: frozenset[str] = frozenset(
    {"__builtins__", "__import__", "__globals__", "__subclasses__"}
)
SCAN_VERSION = "1.2.0"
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


def _parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _sys_info(tree: ast.AST) -> tuple[bool, frozenset[str]]:
    """Return whether ``sys`` is imported and the local names bound to it."""
    imported = False
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys" or alias.name.startswith("sys."):
                    imported = True
                    aliases.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module == "sys":
            imported = True
    return imported, frozenset(aliases)


def _dotted_chain(node: ast.Name, parents: dict[int, ast.AST]) -> str:
    """Return the full attribute path rooted at ``node``."""
    parts = [node.id]
    cur: ast.AST = node
    while True:
        parent = parents.get(id(cur))
        if isinstance(parent, ast.Attribute) and parent.value is cur:
            parts.append(parent.attr)
            cur = parent
        else:
            break
    return ".".join(parts)


def _is_quantide_name(name: str) -> bool:
    return name == "quantide" or name.startswith("quantide.")


def _is_allowed_quantide_path(path: str) -> bool:
    return any(
        path == allowed or path.startswith(allowed + ".") for allowed in ALLOWED_QUANTIDE_MODULES
    )


def _matches_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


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


def _import_findings(tree: ast.AST) -> list[ScanFinding]:
    """Enforce the ``quantide.*`` allowlist and block dynamic/bypass vectors (R-03)."""
    parents = _parent_map(tree)
    sys_imported, sys_aliases = _sys_info(tree)
    findings: list[ScanFinding] = []
    for child in ast.walk(tree):
        finding = _node_finding(child, parents, sys_imported, sys_aliases)
        if finding is not None:
            findings.append(finding)
    return findings


def _node_finding(
    child: ast.AST,
    parents: dict[int, ast.AST],
    sys_imported: bool,
    sys_aliases: frozenset[str],
) -> ScanFinding | None:
    if isinstance(child, ast.Import):
        return _import_alias_finding(child)
    if isinstance(child, ast.ImportFrom):
        return _import_from_finding(child)
    if isinstance(child, ast.Name):
        return _name_finding(child, parents)
    if isinstance(child, ast.Attribute):
        return _attribute_finding(child, sys_imported, sys_aliases)
    if isinstance(child, ast.Call):
        return _call_finding(child, sys_aliases)
    return None


def _banned_module_finding(lineno: int, module: str) -> ScanFinding:
    is_builtins = module == "builtins" or module.startswith("builtins.")
    code = "dynamic_exec" if is_builtins else "answer_key_import"
    return ScanFinding(code, lineno, f"Provider 不得导入动态执行/内部模块：{module}")


def _import_alias_finding(node: ast.Import) -> ScanFinding | None:
    for alias in node.names:
        name = alias.name
        if _matches_prefix(name, BANNED_MODULE_PREFIXES) or name.split(".")[-1] in BANNED_NAMES:
            return _banned_module_finding(node.lineno, name)
        if _is_quantide_name(name) and name not in ALLOWED_QUANTIDE_MODULES:
            return ScanFinding(
                "answer_key_import",
                node.lineno,
                f"Provider 不得导入白名单之外的 quantide 模块：{name}",
            )
    return None


def _import_from_finding(node: ast.ImportFrom) -> ScanFinding | None:
    if node.level > 0:
        return ScanFinding("answer_key_import", node.lineno, "Provider 不得使用相对导入")
    module = node.module or ""
    if _matches_prefix(module, BANNED_MODULE_PREFIXES) or module.split(".")[-1] in BANNED_NAMES:
        return _banned_module_finding(node.lineno, module)
    if _is_quantide_name(module) and module not in ALLOWED_QUANTIDE_MODULES:
        return ScanFinding(
            "answer_key_import",
            node.lineno,
            f"Provider 不得导入白名单之外的 quantide 模块：{module}",
        )
    if module == "sys" and any(alias.name in {"modules", "*"} for alias in node.names):
        return ScanFinding("answer_key_import", node.lineno, "Provider 不得访问 sys.modules")
    if any(alias.name in BANNED_NAMES for alias in node.names):
        return ScanFinding(
            "dynamic_exec",
            node.lineno,
            f"Provider 不得导入动态执行名称：{module}",
        )
    return None


def _name_finding(node: ast.Name, parents: dict[int, ast.AST]) -> ScanFinding | None:
    if node.id in BANNED_NAMES:
        return ScanFinding("dynamic_exec", node.lineno, f"Provider 不得使用动态执行：{node.id}")
    if node.id == "quantide":
        chain = _dotted_chain(node, parents)
        if not _is_allowed_quantide_path(chain):
            return ScanFinding(
                "answer_key_import",
                node.lineno,
                f"Provider 不得访问白名单之外的 quantide 包路径：{chain}",
            )
    return None


def _attribute_finding(
    node: ast.Attribute, sys_imported: bool, sys_aliases: frozenset[str]
) -> ScanFinding | None:
    if node.attr in BANNED_ATTRS:
        return ScanFinding(
            "dynamic_exec",
            node.lineno,
            f"Provider 不得访问敏感属性：{node.attr}",
        )
    if sys_imported and node.attr == "modules":
        return ScanFinding("answer_key_import", node.lineno, "Provider 不得访问 sys.modules")
    if (
        isinstance(node.value, ast.Name)
        and node.value.id in sys_aliases
        and node.attr == "__dict__"
    ):
        return ScanFinding("answer_key_import", node.lineno, "Provider 不得访问 sys.__dict__")
    return None


def _call_finding(node: ast.Call, sys_aliases: frozenset[str]) -> ScanFinding | None:
    if not isinstance(node.func, ast.Name) or not node.args:
        return None
    target = node.args[0]
    if node.func.id == "getattr":
        if isinstance(target, ast.Name) and target.id in sys_aliases:
            return ScanFinding(
                "answer_key_import", node.lineno, "Provider 不得通过 getattr 访问 sys"
            )
        if (
            len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value in (BANNED_ATTRS | {"modules"})
        ):
            return ScanFinding(
                "dynamic_exec",
                node.lineno,
                f"Provider 不得通过 getattr 访问敏感属性：{node.args[1].value}",
            )
    if node.func.id == "vars" and isinstance(target, ast.Name) and target.id in sys_aliases:
        return ScanFinding("answer_key_import", node.lineno, "Provider 不得通过 vars 访问 sys")
    return None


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
    "ALLOWED_QUANTIDE_MODULES",
    "BANNED_ATTRS",
    "BANNED_IMPORTS",
    "BANNED_MODULE_PREFIXES",
    "BANNED_NAMES",
    "MAX_LITERAL_ELEMENTS",
    "SAMPLE_PATH_MARKERS",
    "SCAN_VERSION",
    "ScanFinding",
    "ScanResult",
    "scan_file",
    "scan_source",
]
