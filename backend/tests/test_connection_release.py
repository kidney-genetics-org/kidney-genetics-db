"""Public endpoints wait for a worker thread without holding a pooled connection. Threads waiting
for a connection and requests waiting for a thread otherwise block each other into 503s."""

import asyncio
from unittest.mock import patch

import anyio.to_thread
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.security import create_access_token
from app.main import app
from tests.conftest import get_test_database_url
from tests.test_db_queries_off_event_loop import insert_release

ENDPOINTS = [
    ("GET", "/version"),
    ("GET", "/sitemap.xml"),
    ("GET", "/api/datasources/"),
    ("GET", "/api/datasources/HPO"),
    ("GET", "/api/genes/"),
    ("GET", "/api/genes/ZZRELEASE"),
    ("GET", "/api/genes/ZZRELEASE/evidence"),
    ("GET", "/api/genes/resolve?query=ZZRELEASE"),
    ("GET", "/api/annotations/genes/{id}/annotations"),
    ("GET", "/api/annotations/genes/{id}/annotations/summary"),
    ("GET", "/api/annotations/sources"),
    ("GET", "/api/annotations/statistics"),
    ("GET", "/api/releases/"),
    ("GET", "/api/releases/2998.1"),
    ("GET", "/api/releases/2998.1/genes"),
    ("GET", "/api/releases/2998.1/export"),
    ("GET", "/api/progress/status"),
    ("GET", "/api/progress/status/ZZSRC"),
    ("GET", "/api/progress/dashboard"),
    ("GET", "/api/ingestion/DiagnosticPanels/status"),
    ("GET", "/api/ingestion/DiagnosticPanels/identifiers"),
    ("GET", "/api/curation/associations/?gene_symbol=ZZRELEASE"),
    ("GET", "/api/auth/me"),
    ("POST", "/api/volunteer-applications/"),
    ("POST", "/api/annotations/batch"),
    ("POST", "/api/genes/hpo-classifications"),
]


@pytest.fixture
def gene_id(test_engine, tmp_path, monkeypatch):
    """A gene (and a release, a source and a user) that every connection sees."""
    monkeypatch.setattr("app.core.config.settings.EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr("app.core.config.settings.SMTP_HOST", None)
    with test_engine.begin() as conn:
        insert_release(conn, tmp_path)
        conn.execute(
            text(
                "INSERT INTO data_source_progress (source_name, status, items_processed, "
                "items_added, items_updated, items_failed) VALUES ('ZZSRC', 'idle', 0, 0, 0, 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO users (email, username, hashed_password, role, is_active, "
                "is_verified, failed_login_attempts) "
                "VALUES ('zzrelease@example.org', 'zzrelease', 'x', 'viewer', true, true, 0)"
            )
        )
        gene_id = conn.execute(
            text(
                "INSERT INTO genes (hgnc_id, approved_symbol, aliases) "
                "VALUES ('HGNC:99001001', 'ZZRELEASE', '{}') RETURNING id"
            )
        ).scalar_one()
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_annotations_summary"))
    yield gene_id
    with test_engine.begin() as conn:
        conn.execute(text("DELETE FROM volunteer_application WHERE gene_id = :id"), {"id": gene_id})
        conn.execute(text("DELETE FROM genes WHERE id = :id"), {"id": gene_id})
        conn.execute(text("DELETE FROM data_releases WHERE version = '2998.1'"))
        conn.execute(text("DELETE FROM data_source_progress WHERE source_name = 'ZZSRC'"))
        conn.execute(text("DELETE FROM users WHERE username = 'zzrelease'"))
        conn.execute(text("REFRESH MATERIALIZED VIEW gene_annotations_summary"))


@pytest.fixture
async def client_and_pool(gene_id):
    """Client whose requests share a pool of two connections."""
    import app.api.endpoints.seo as seo

    engine = create_engine(
        get_test_database_url(), pool_size=2, max_overflow=0, pool_timeout=2, pool_pre_ping=True
    )

    def session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = session
    seo._sitemap_cache = (b"", 0.0)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        yield client, engine.pool
    app.dependency_overrides.clear()
    seo._sitemap_cache = (b"", 0.0)
    engine.dispose()


def _body(url: str, gene_id: int):
    if "volunteer" in url:
        return {
            "gene_symbol": "ZZRELEASE",
            "name": "Ada Expert",
            "email": "ada@example.org",
            "motivation": "I study this gene.",
        }
    return {"gene_ids": [gene_id]} if "classifications" in url else [gene_id]


def _headers(url: str) -> dict[str, str]:
    if "/auth/" not in url:
        return {}
    return {"Authorization": f"Bearer {create_access_token(subject='zzrelease')}"}


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "url"), ENDPOINTS)
async def test_no_connection_is_held_while_waiting_for_a_thread(
    client_and_pool, gene_id, method, url
):
    client, pool = client_and_pool
    held: list[tuple[int, str]] = []
    loop_type = type(asyncio.get_running_loop())
    anyio_run, executor_run = anyio.to_thread.run_sync, loop_type.run_in_executor

    async def record_anyio(func, *args, **kwargs):
        # FastAPI closes the session through its own limiter: that never waits for a free thread
        if kwargs.get("limiter") is None:
            held.append((pool.checkedout(), repr(func)))
        return await anyio_run(func, *args, **kwargs)

    def record_executor(loop, executor, func, *args):
        held.append((pool.checkedout(), repr(func)))
        return executor_run(loop, executor, func, *args)

    with (
        patch.object(anyio.to_thread, "run_sync", record_anyio),
        patch.object(loop_type, "run_in_executor", record_executor),
    ):
        response = await client.request(
            method,
            url.format(id=gene_id),
            json=_body(url, gene_id) if method == "POST" else None,
            headers=_headers(url),
        )
    assert response.status_code in (200, 202)
    assert held
    assert [job for count, job in held if count] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_burst_larger_than_the_pool_is_served(client_and_pool, gene_id):
    client, _pool = client_and_pool
    limiter = anyio.to_thread.current_default_thread_limiter()
    tokens, limiter.total_tokens = limiter.total_tokens, 3  # more threads than connections
    try:
        responses = await asyncio.gather(
            *(
                client.request(
                    method,
                    url.format(id=gene_id),
                    json=_body(url, gene_id) if method == "POST" else None,
                    headers=_headers(url),
                )
                for method, url in ENDPOINTS * 6
            )
        )
    finally:
        limiter.total_tokens = tokens
    assert {r.status_code for r in responses} <= {200, 202}
