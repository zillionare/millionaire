"""Project data frames onto an explicit storage schema."""

from __future__ import annotations

from typing import Any

import polars as pl


def project_schema(frame: pl.DataFrame, schema: dict[str, Any] | None) -> pl.DataFrame:
    """Cast and select declared columns, adding missing ones as typed NULLs."""
    if not schema:
        return frame
    expressions = [
        pl.col(name).cast(dtype).alias(name)
        for name, dtype in schema.items()
        if name in frame.columns
    ]
    if expressions:
        frame = frame.with_columns(expressions)
    missing = [name for name in schema if name not in frame.columns]
    if missing:
        frame = frame.with_columns(
            [pl.lit(None, dtype=schema[name]).alias(name) for name in missing]
        )
    return frame.select(list(schema))
