"""Reject static payloads that would make every page slow to load.

The checker measures the shared page head plus assets referenced by each web
module. Budgets are compressed sizes, because that is the number a slow link
pays; the raw limit catches files that cannot shrink enough to stay usable.

Module references are a static upper-bound proxy, not a rendered page total:
one page can combine assets from several modules, and runtime-composed URLs
are outside the scan. The e2e delivery test remains the contract for actual
compression and cache headers.

Run it from ``scripts.check_quality`` so an oversized addition fails CI rather
than being discovered on a customer's network.
"""

from __future__ import annotations

import gzip
import re
from dataclasses import dataclass
from pathlib import Path

from fastcore.xml import to_xml
from fasthtml import fastapp as fasthtml_fastapp
from fasthtml.core import def_hdrs

import quantide.web.application  # noqa: F401  (installs local vendor defaults)
import quantide.web.theme as theme_module
from quantide.web.theme import AppTheme

ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = ROOT / "quantide/web"
STATIC_ROOT = WEB_ROOT / "static"

#: Shared head every page ships: ~483 KB compressed today.
GLOBAL_BUDGET = 700 * 1024
#: Worst-case module reference set (shared head plus chart bundles): ~856 KB.
#: This is a static upper bound, not the byte count of a rendered page.
PAGE_BUDGET = 1100 * 1024
#: One file must stay quick to fetch on a slow connection.
ASSET_BUDGET = 400 * 1024
#: Even compressed, a larger raw file cannot arrive promptly.
RAW_ASSET_LIMIT = 4 * 1024 * 1024

#: Capture query-versioned references too; the query is stripped for lookup.
_STATIC_REFERENCE = re.compile(r'["\'](/static/[^"\'\s]+)["\']')

#: Compressing the ~3 MB vendor bundle once keeps the check fast.
_MEASURED: dict[str, AssetSize] = {}


@dataclass(frozen=True)
class AssetSize:
    """One referenced asset and the bytes it costs on the wire."""

    url: str
    raw: int
    compressed: int

    @property
    def path(self) -> Path:
        return STATIC_ROOT / self.url.removeprefix("/static/")


def static_references(text: str) -> set[str]:
    """Find concrete ``/static`` references, including ``?v=`` cache busts."""
    urls: set[str] = set()
    for raw in _STATIC_REFERENCE.findall(text):
        url = raw.split("?", 1)[0].split("#", 1)[0].rstrip(",;")
        if any(marker in url for marker in ("{", "}", "$")):
            continue
        if not Path(url).suffix:
            continue
        urls.add(url)
    return urls


def shared_head_urls() -> set[str]:
    """Assets injected into every page by FastHTML, monsterui and the theme."""
    html = to_xml(tuple(fasthtml_fastapp.picolink) + tuple(def_hdrs()) + tuple(AppTheme.headers()))
    return static_references(html)


def optional_urls() -> set[str]:
    """Assets referenced through module constants rather than literals."""
    urls: set[str] = set()
    for value in vars(theme_module).values():
        if isinstance(value, str) and value.startswith("/static/"):
            urls |= static_references(f'"{value}"')
    return urls


def module_urls() -> dict[str, set[str]]:
    """List the static assets each web module names.

    Modules are the unit of aggregation: this is a review-friendly upper-bound
    proxy, not a rendered page total (a page may combine several modules).
    """
    found: dict[str, set[str]] = {}
    for path in sorted(WEB_ROOT.rglob("*.py")):
        urls = static_references(path.read_text(encoding="utf-8"))
        if urls:
            found[path.relative_to(ROOT).as_posix()] = urls
    return found


#: Backwards-compatible name for callers that used the earlier helper.
page_urls = module_urls


def measure(urls: set[str]) -> list[AssetSize]:
    """Read every referenced file; a missing reference fails loudly."""
    sizes: list[AssetSize] = []
    for url in sorted(urls):
        size = _MEASURED.get(url)
        if size is None:
            path = STATIC_ROOT / url.removeprefix("/static/")
            if not path.is_file():
                raise FileNotFoundError(f"referenced static asset is missing: {url}")
            data = path.read_bytes()
            size = AssetSize(url, len(data), len(gzip.compress(data, 6)))
            _MEASURED[url] = size
        sizes.append(size)
    return sizes


def budget_violations(sizes: list[AssetSize], *, total_budget: int, label: str) -> list[str]:
    """Return one readable message per exceeded budget."""
    problems: list[str] = []
    total = sum(size.compressed for size in sizes)
    if total > total_budget:
        problems.append(f"{label}: {_kb(total)} compressed exceeds the {_kb(total_budget)} budget")
    for size in sizes:
        if size.compressed > ASSET_BUDGET:
            problems.append(
                f"{size.url}: {_kb(size.compressed)} compressed exceeds {_kb(ASSET_BUDGET)}"
            )
        if size.raw > RAW_ASSET_LIMIT:
            problems.append(f"{size.url}: {_kb(size.raw)} raw exceeds {_kb(RAW_ASSET_LIMIT)}")
    return problems


def collect_violations() -> tuple[list[str], list[str]]:
    """Return (violations, summary lines) for the current tree."""
    shared = measure(shared_head_urls())
    problems = budget_violations(shared, total_budget=GLOBAL_BUDGET, label="shared head")
    summary = [f"shared head: {_kb(sum(size.compressed for size in shared))} compressed"]

    extras = optional_urls()
    largest = ("", 0)
    for module, urls in module_urls().items():
        sizes = measure({size.url for size in shared} | urls | extras)
        total = sum(size.compressed for size in sizes)
        largest = max(largest, (module, total), key=lambda item: item[1])
        problems.extend(budget_violations(sizes, total_budget=PAGE_BUDGET, label=module))
    if extras:
        summary.append(f"optional bundles: {', '.join(sorted(extras))}")
    if largest[0]:
        summary.append(f"largest module reference set: {largest[0]} at {_kb(largest[1])}")
    summary.append(f"module budget: {_kb(PAGE_BUDGET)} compressed")
    return problems, summary


def _kb(value: int) -> str:
    return f"{value / 1024:.0f} KB"


def main() -> int:
    """Print the measured payload; exit nonzero on any budget violation."""
    try:
        problems, summary = collect_violations()
    except (OSError, ValueError) as exc:
        print(f"web payload check cannot run: {exc}")
        return 1
    for line in summary:
        print(line)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
