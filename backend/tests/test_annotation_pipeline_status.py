"""GET /api/annotations/pipeline/status reports every source to an admin."""

import pytest

from app.core.dependencies import require_admin
from app.main import app


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pipeline_status_lists_the_sources(async_client):
    app.dependency_overrides[require_admin] = lambda: None  # async_client clears the overrides
    response = await async_client.get("/api/annotations/pipeline/status")
    assert response.status_code == 200
    body = response.json()
    sources = {s["source"]: s for s in body["sources"]}
    assert "hgnc" in sources
    assert body["updates_due"] == [name for name, s in sources.items() if s["update_due"]]
    assert body["pipeline_ready"] is all(s["is_active"] for s in body["sources"])
