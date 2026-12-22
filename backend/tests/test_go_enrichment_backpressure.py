"""A slow Enrichr must not pin DB connections, outlive its request, or queue up later requests."""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from httpx import ASGITransport, AsyncClient
from requests.adapters import HTTPAdapter
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from urllib3.exceptions import MaxRetryError, ReadTimeoutError

from app.api.deps import get_db
from app.core.exceptions import RateLimitExceededError
from app.main import app
from app.services.enrichment_service import (
    EnrichmentService,
    EnrichrTimeoutError,
    _DeadlineRetry,
)
from tests.conftest import get_test_database_url

NO_HITS = SimpleNamespace(results=[])


@pytest.fixture
def committed_genes(test_engine):
    """Gene IDs visible to every connection (the pool under test opens its own)."""
    with test_engine.begin() as conn:
        ids = [
            conn.execute(
                text(
                    "INSERT INTO genes (hgnc_id, approved_symbol, aliases) "
                    "VALUES (:h, :s, '{}') RETURNING id"
                ),
                {"h": f"HGNC:9900090{i}", "s": f"ZZGOQUEUE{i}"},
            ).scalar_one()
            for i in range(8)
        ]
    yield ids
    with test_engine.begin() as conn:
        conn.execute(text("DELETE FROM genes WHERE id = ANY(:ids)"), {"ids": ids})


def _pool(size: int, **options):
    return create_engine(
        get_test_database_url(), pool_size=size, max_overflow=0, pool_timeout=1, **options
    )


@pytest.fixture
async def small_pool_client(committed_genes):
    """Client on a real two-connection pool."""
    engine = _pool(2)

    def session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, engine
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_waiting_requests_hold_no_connection_and_the_queue_is_bounded(
    small_pool_client, committed_genes
):
    client, engine = small_pool_client
    service = EnrichmentService()
    release = threading.Event()

    def slow_enrichr(*_args):
        release.wait(20)
        return NO_HITS

    with (
        patch("app.api.endpoints.network_analysis.enrichment_service", service),
        patch.object(service, "_run_gseapy_enrichr_safe", side_effect=slow_enrichr),
    ):
        pending = [
            asyncio.create_task(
                client.post("/api/network/enrich/go", json={"cluster_genes": [gene_id]})
            )
            for gene_id in committed_genes[: service._enrichr_max_pending]
        ]
        try:
            for _ in range(200):
                if len(service._enrichr_jobs) == len(pending):
                    break
                await asyncio.sleep(0.02)
            assert len(service._enrichr_jobs) == len(pending) == 5
            assert engine.pool.checkedout() == 0
            assert (await client.get("/api/genes/ZZGOQUEUE0")).status_code == 200

            refused = await client.post(
                "/api/network/enrich/go", json={"cluster_genes": [committed_genes[-1]]}
            )
            assert refused.status_code == 429
            assert int(refused.headers["Retry-After"]) > 0
        finally:
            release.set()
        assert [r.status_code for r in await asyncio.gather(*pending)] == [200] * len(pending)
        assert not service._enrichr_jobs


@pytest.mark.integration
@pytest.mark.asyncio
async def test_timeout_longer_than_the_idle_transaction_limit_stays_a_timeout(committed_genes):
    """Postgres kills idle transactions after 30 s in the app; 300 ms here."""
    engine = _pool(1, connect_args={"options": "-c idle_in_transaction_session_timeout=300"})
    service = EnrichmentService()
    release = threading.Event()
    try:
        with (
            patch.object(
                service, "_run_gseapy_enrichr_safe", side_effect=lambda *_: release.wait(20)
            ),
            Session(engine) as db,  # closing it raised OperationalError (503 instead of 504)
        ):
            with pytest.raises(EnrichrTimeoutError):
                await service.enrich_go_terms(committed_genes[:2], db, timeout_seconds=1)
            assert db.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        release.set()
        engine.dispose()


def _session() -> MagicMock:
    session = MagicMock()
    session.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(id=1, approved_symbol="PKD1")
    ]
    return session


@pytest.mark.unit
@pytest.mark.asyncio
async def test_requests_are_refused_while_an_abandoned_call_occupies_the_worker():
    service = EnrichmentService()
    release = threading.Event()
    with patch.object(service, "_run_gseapy_enrichr_safe", side_effect=lambda *_: release.wait(20)):
        with pytest.raises(EnrichrTimeoutError):
            await service.enrich_go_terms([1], _session(), timeout_seconds=0.05)

        started = time.monotonic()
        with pytest.raises(RateLimitExceededError):
            await service.enrich_go_terms([1], _session(), timeout_seconds=5)
        assert time.monotonic() - started < 1  # refused at once, not after its own timeout
        release.set()

    with patch.object(service, "_run_gseapy_enrichr_safe", return_value=NO_HITS):
        for _ in range(100):  # the thread ends shortly after the release
            if not service._enrichr_jobs:
                break
            await asyncio.sleep(0.01)
        assert await service.enrich_go_terms([1], _session(), timeout_seconds=5) == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_call_that_times_out_in_the_queue_never_runs():
    service = EnrichmentService()
    release = threading.Event()
    seen = []

    def enrichr(genes, *_args):
        seen.append(genes)
        release.wait(20)
        return NO_HITS

    with patch.object(service, "_run_gseapy_enrichr_safe", side_effect=enrichr):
        running = asyncio.create_task(service.enrich_go_terms([1], _session(), timeout_seconds=20))
        while not seen:
            await asyncio.sleep(0.01)
        with pytest.raises(EnrichrTimeoutError):
            await service.enrich_go_terms([1], _session(), timeout_seconds=0.05)
        assert len(service._enrichr_jobs) == 1  # only the running call is left
        release.set()
        assert await running == []
    assert len(seen) == 1


@pytest.mark.unit
def test_no_http_call_or_retry_starts_after_the_deadline():
    request = MagicMock()
    with pytest.raises(EnrichrTimeoutError):
        EnrichmentService._request_until(time.monotonic() - 1, request, timeout=(10, 120))
    request.assert_not_called()

    error = ReadTimeoutError(MagicMock(), "u", "slow")
    alive = _DeadlineRetry.until(time.monotonic() + 60).increment("GET", "u", error=error)
    assert (alive.total, alive.deadline > time.monotonic()) == (4, True)  # deadline is inherited
    with pytest.raises(EnrichrTimeoutError):
        _DeadlineRetry.until(time.monotonic() - 1).increment("GET", "u", error=error)
    with pytest.raises(MaxRetryError):
        retry = _DeadlineRetry.until(time.monotonic() + 60)
        for _ in range(6):
            retry = retry.increment("GET", "u", error=error)


@pytest.mark.unit
def test_a_hanging_retry_ends_at_the_deadline():
    """Local server: a 500 after 0.6 s, then no answer. The retry has only the rest of the 1 s."""
    release, attempts = threading.Event(), []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                time.sleep(0.6)
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                release.wait(10)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    started = time.monotonic()
    deadline = started + 1
    session = requests.Session()
    session.trust_env = False  # no proxy
    session.mount("http://", HTTPAdapter(max_retries=_DeadlineRetry.until(deadline)))
    try:
        # requests wraps the timeout; _run_gseapy_enrichr_safe reports it as EnrichrTimeoutError
        with pytest.raises(requests.ConnectionError):
            EnrichmentService._request_until(
                deadline,
                session.request,
                "GET",
                f"http://127.0.0.1:{server.server_port}/",
                timeout=(1, 1),
            )
        assert time.monotonic() - started < 1.3  # 1.6 with a full read timeout per attempt
        assert len(attempts) == 2
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.unit
def test_backoff_ends_at_the_deadline():
    error = ReadTimeoutError(MagicMock(), "u", "slow")
    retry = _DeadlineRetry.until(time.monotonic() + 0.2)
    for _ in range(4):
        retry = retry.increment("GET", "u", error=error)
    started = time.monotonic()
    retry.sleep()  # 8 s by the backoff factor
    assert time.monotonic() - started < 1
    with pytest.raises(EnrichrTimeoutError):
        retry.increment("GET", "u", error=error)
