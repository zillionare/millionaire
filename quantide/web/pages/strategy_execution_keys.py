"""Execution-key validation shared by the backtest form and its callers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

_CLOSE_MODES = {"cheat_on_close", "auction_close", "auction", "close"}


def validate_execution_keys(
    config: Mapping[str, Any],
    strategy_cls: type[Any] | None = None,
    *,
    resolver: Callable[[Mapping[str, Any], type[Any] | None], Any] | None = None,
) -> None:
    """Reject conflicting legacy/modern execution keys before running.

    The wizard now always submits ``fill_mode`` and ``slippage``, while old
    configurations (or optimiser prefills) may still carry ``cheat_on_close`` /
    ``fill_timing``.  When both describe different execution moments we cannot
    silently pick one, because that would change the backtest the user asked for.

    ``resolver`` lets an already-trusted entry validate the same conflict rules
    against its own admission contract; the default remains the public
    :func:`resolve_execution`.
    """
    from quantide.service.backtest_options import resolve_execution

    mode = config.get("fill_mode")
    cheat = config.get("cheat_on_close")
    timing = config.get("fill_timing")
    minutes: set[str] = set()
    if mode is not None:
        minutes.add(str(mode).strip().lower())
    if timing is not None:
        minutes.add(str(timing).strip().lower())
    if len(minutes) > 1:
        raise ValueError(
            "成交模式参数冲突：fill_mode 与 fill_timing 指定了不同口径（"
            + "、".join(sorted(minutes))
            + "）。请只保留一个成交模式。"
        )
    if cheat is not None and mode is not None:
        requested = str(mode).strip().lower()
        if bool(cheat) != (requested in _CLOSE_MODES):
            raise ValueError(
                "成交模式参数冲突：cheat_on_close="
                f"{bool(cheat)} 与 fill_mode={requested} 不一致。请只保留一个成交模式。"
            )
    (resolver or resolve_execution)(config, strategy_cls)


__all__ = ["validate_execution_keys"]
