"""Refresh tokens are stored as SHA-256 hashes only, and existing sessions survive the change."""

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.core.security import create_access_token, create_refresh_token, hash_token
from tests.fixtures.auth import get_or_create_user
from tests.test_audit_migration_views import _alembic, baseline_db  # noqa: F401 - fixture

PASSWORD = "Synthetic-Refresh-Pw-5Tn!"
XHR = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
def user(db_session):
    return get_or_create_user(
        db_session, "refresh_hash", "refresh_hash@example.com", PASSWORD, "viewer"
    )


async def _refresh(client: AsyncClient, token: str) -> int:
    client.cookies.clear()
    resp = await client.post("/api/auth/refresh", headers=XHR, json={"refresh_token": token})
    return resp.status_code


@pytest.mark.unit
def test_token_hash_is_deterministic() -> None:
    assert hash_token("a") == hash_token("a") != hash_token("b")
    assert len(hash_token("a")) == 64


@pytest.mark.integration
async def test_login_stores_only_the_hash(async_client: AsyncClient, db_session, user) -> None:
    resp = await async_client.post(
        "/api/auth/login", data={"username": user.username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    token = resp.cookies["refresh_token"]
    db_session.refresh(user)
    assert user.refresh_token == hash_token(token)

    assert await _refresh(async_client, token) == 200
    # What a database reader sees is no credential
    assert await _refresh(async_client, user.refresh_token) == 401

    await async_client.post(
        "/api/auth/logout",
        headers={"Authorization": f"Bearer {create_access_token(subject=user.username)}"},
    )
    assert await _refresh(async_client, token) == 401


@pytest.mark.integration
def test_migration_hashes_existing_tokens_in_place(baseline_db) -> None:  # noqa: F811
    engine, url = baseline_db
    token = create_refresh_token(subject="mig0036")
    insert = text(
        "INSERT INTO users (email, username, hashed_password, role, is_active, is_verified,"
        " failed_login_attempts, refresh_token) VALUES (:e, :u, 'x', 'viewer', true, true, 0, :t)"
    )
    stored = text("SELECT refresh_token FROM users WHERE username = :u")
    table = text("SELECT to_regclass('refresh_tokens') IS NOT NULL")

    _alembic(url, "upgrade", "0033")
    with engine.begin() as conn:
        conn.execute(insert, {"e": "mig0036@example.org", "u": "mig0036", "t": token})
        conn.execute(insert, {"e": "out0036@example.org", "u": "out0036", "t": None})

    _alembic(url, "upgrade", "0036")
    with engine.begin() as conn:
        assert conn.execute(stored, {"u": "mig0036"}).scalar_one() == hash_token(token)
        assert conn.execute(stored, {"u": "out0036"}).scalar_one() is None
        assert conn.execute(table).scalar_one() is False

    _alembic(url, "downgrade", "0033")
    with engine.begin() as conn:
        assert conn.execute(stored, {"u": "mig0036"}).scalar_one() is None
        assert conn.execute(table).scalar_one() is True
    _alembic(url, "upgrade", "head")
