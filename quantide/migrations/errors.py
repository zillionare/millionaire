"""Shared staged refusal errors for profile initialization and startup."""

from __future__ import annotations

from quantide.data.schema_guard import (
    SchemaInspection,
    StorageInspection,
    StorageState,
)


class StorageGateError(RuntimeError):
    """A storage gate refused to proceed, with a state and failed stage."""

    def __init__(
        self,
        state: StorageState | str,
        detail: str,
        *,
        stage: str,
        inspection: StorageInspection | SchemaInspection | None = None,
    ) -> None:
        super().__init__(detail)
        self.state = state
        self.detail = detail
        self.stage = stage
        self.inspection = inspection


__all__ = ["StorageGateError"]
