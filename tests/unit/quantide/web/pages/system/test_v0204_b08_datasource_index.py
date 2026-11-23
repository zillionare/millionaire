"""B08-datasource-2: datasource index page renders the pure configuration view."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from quantide.web.pages.system.datasource import index


@pytest.mark.asyncio
async def test_index_calls_render():
    resp = await index(MagicMock())
    assert resp is not None


@pytest.mark.asyncio
async def test_index_with_mocked_db_state():
    with patch("quantide.web.pages.system.datasource.db") as mock_db:
        mock_db.table_names.return_value = ["app_state"]
        resp = await index(MagicMock())
    assert resp is not None
