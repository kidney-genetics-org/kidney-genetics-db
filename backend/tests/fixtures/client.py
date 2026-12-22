"""
HTTPX AsyncClient fixtures for true async testing.
Following FastAPI best practices for integration testing.
"""

from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.main import app


@pytest.fixture
async def async_client(db_session: Session) -> AsyncGenerator[AsyncClient, None]:
    """
    Async client with dependency overrides for testing.
    Uses HTTPX with ASGI transport for true async testing.
    """
    # Override database dependency to use test session
    app.dependency_overrides[get_db] = lambda: db_session

    # Create async client with ASGI transport
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        timeout=30.0,  # Longer timeout for complex operations
    ) as client:
        yield client

    # Clean up overrides after test
    app.dependency_overrides.clear()
