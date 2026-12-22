"""HTTP fallback entries, not-found HGNC lookups and percentile threads versus the shared cache."""

import asyncio
import time
import uuid
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import text

import app.core.cache_service as cache_module
import app.core.percentile_service as percentile_module
from app.core.cached_http_client import CachedHttpClient
from app.core.hgnc_client import HGNCClientCached
from app.core.percentile_service import PercentileService


@pytest.fixture
def svc(test_engine, monkeypatch):
    monkeypatch.setattr(cache_module, "cache_service", None)
    service = cache_module.get_cache_service(object())
    service.clear_namespace_sync("hgnc")
    yield service
    service.clear_namespace_sync("hgnc")


def _transport(client: CachedHttpClient, handler) -> None:
    client.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_http_fallback_copies_stay_out_of_the_memory_cache(svc):
    ns = f"http-{uuid.uuid4().hex[:8]}"
    await svc.set("web", 1, ns)
    client = CachedHttpClient(svc, max_retries=0)
    _transport(client, lambda request: httpx.Response(200, text="x" * 1000))
    for i in range(5):
        await client.get(f"https://source.test/{i}", namespace=ns)
    assert len(svc.memory_cache) == 1

    def down(request):
        raise httpx.ConnectError("down")

    _transport(client, down)
    assert (await client.get("https://source.test/3", namespace=ns)).text == "x" * 1000


async def test_parallel_requests_for_one_url_keep_the_outage_fallback(svc, monkeypatch):
    ns = f"http-{uuid.uuid4().hex[:8]}"
    client = CachedHttpClient(svc, max_retries=0)
    _transport(client, lambda request: httpx.Response(200, text="data"))
    await client.get("https://source.test/a", namespace=ns)

    both_written = asyncio.Barrier(2)
    set_in_db = svc._set_in_db

    async def write_then_wait(*args):
        result = await set_in_db(*args)
        await both_written.wait()
        return result

    monkeypatch.setattr(svc, "_set_in_db", write_then_wait)
    await asyncio.gather(*(client.get("https://source.test/a", namespace=ns) for _ in range(2)))

    def down(request):
        raise httpx.ConnectError("down")

    _transport(client, down)
    response = await client.get("https://source.test/a", namespace=ns)
    assert (response.status_code, response.text) == (200, "data")


async def test_download_without_cached_content_is_not_conditional(svc):
    ns = f"files-{uuid.uuid4().hex[:8]}"
    await svc.set("f:metadata", {"etag": "abc"}, ns)  # the content row is gone

    def handler(request):
        return (
            httpx.Response(304)
            if "if-none-match" in request.headers
            else httpx.Response(200, content=b"new")
        )

    client = CachedHttpClient(svc, max_retries=0)
    _transport(client, handler)
    assert await client.download_file("https://source.test/f", ns, "f") == b"new"


class _Hgnc:
    """Answers like HGNC for a database without any of the asked symbols."""

    def __init__(self) -> None:
        self.requests = 0
        self.down = False

    async def get(self, url, **_kwargs):
        self.requests += 1
        if self.down:
            raise httpx.ConnectError("down")
        return httpx.Response(
            200, json={"response": {"docs": []}}, request=httpx.Request("GET", url)
        )


async def test_unknown_symbols_are_asked_once(svc):
    http = _Hgnc()
    client = HGNCClientCached(cache_service=svc, http_client=http)
    symbols = [f"NOGENE{i}" for i in range(10)]
    first = await client.standardize_symbols_parallel(symbols)
    asked = http.requests
    assert asked > 0
    assert await client.standardize_symbols_parallel(symbols) == first
    assert first["NOGENE1"] == {"approved_symbol": "NOGENE1", "hgnc_id": None}
    assert await client.symbol_to_hgnc_id("NOGENE1") is None
    assert await client.get_gene_info("NOGENE1") is None
    assert http.requests == asked


async def test_an_hgnc_outage_is_not_cached_as_not_found(svc):
    http = _Hgnc()
    http.down = True
    client = HGNCClientCached(cache_service=svc, http_client=http)
    assert await client.symbol_to_hgnc_id("PKD1") is None
    assert "error" in (await client.standardize_symbols_batch(["PKD1"]))["PKD1"]
    http.down = False
    asked = http.requests
    await client.symbol_to_hgnc_id("PKD1")
    assert http.requests == asked + 1


async def test_percentile_thread_does_not_use_the_callers_session(db_session, monkeypatch):
    """The thread can outlive its 5 s timeout while the caller goes on using its session."""
    cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
    monkeypatch.setattr("app.core.percentile_service.get_cache_service", lambda _s: cache)
    session = MagicMock(wraps=db_session)
    await PercentileService(session).calculate_global_percentiles("string_ppi", "ppi_score", True)
    session.execute.assert_not_called()


async def test_abandoned_percentile_query_ends_with_the_callers_timeout(db_session, monkeypatch):
    slow = {"string_ppi": text("SELECT 1, 0.5 FROM pg_sleep(3)")}
    monkeypatch.setattr(percentile_module, "_PERCENTILE_QUERIES", slow)
    monkeypatch.setattr(percentile_module, "_TIMEOUT_SECONDS", 0.2, raising=False)
    started = time.monotonic()
    assert PercentileService(db_session)._calculate_sync("string_ppi", "ppi_score") == {}
    assert time.monotonic() - started < 2
