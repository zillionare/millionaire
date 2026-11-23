"""The fixed 30-minute example universe.

The wizard's "example pool only" download option and the v0.5-003 default
strategy universe both read this one constant, so neither duplicates the list.
Every name is a liquid SH/SZ listing with stable BaoStock 30-minute coverage.
"""

from __future__ import annotations

#: 30 large, liquid SH/SZ names (main board and ChiNext), pinned by spec
#: interfaces §7. Changing this list is a sample-scope change: bump the sample
#: version and record the decision.
EXAMPLE_POOL_30M: tuple[str, ...] = (
    "600000.SH",
    "600009.SH",
    "600016.SH",
    "600028.SH",
    "600030.SH",
    "600036.SH",
    "600048.SH",
    "600050.SH",
    "600104.SH",
    "600276.SH",
    "600309.SH",
    "600519.SH",
    "600585.SH",
    "600690.SH",
    "600887.SH",
    "601012.SH",
    "601088.SH",
    "601166.SH",
    "601318.SH",
    "601398.SH",
    "000001.SZ",
    "000002.SZ",
    "000063.SZ",
    "000333.SZ",
    "000338.SZ",
    "000651.SZ",
    "000725.SZ",
    "000858.SZ",
    "002415.SZ",
    "002594.SZ",
)

#: The wizard's three download choices for 30-minute data.
MINUTE30_MODES: tuple[str, ...] = ("example_pool", "all_shsz", "none")


def example_pool_markets() -> frozenset[str]:
    return frozenset(asset.rsplit(".", 1)[-1] for asset in EXAMPLE_POOL_30M)
