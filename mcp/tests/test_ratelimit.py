"""Tests for the layered rate limiter and its optional Redis backend."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import Client

from kidney_genetics_mcp.config import Settings, get_settings
from kidney_genetics_mcp.server import RateLimitMiddleware, build_app
from kidney_genetics_mcp.server_ratelimit import RateLimiter, get_limiter


class _FailingRedis:
    """Async Redis stand-in whose every operation fails."""

    async def incr(self, key: str) -> int:
        raise ConnectionError("redis down")

    async def expire(self, key: str, seconds: int) -> bool:
        raise ConnectionError("redis down")


class _GatedRedis:
    """Async Redis stand-in that blocks INCR until the test releases it."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def incr(self, key: str) -> int:
        self.entered.set()
        await self.release.wait()
        return 2

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def aclose(self) -> None:
        self.closed = True


def _frozen_limiter(**kwargs: Any) -> RateLimiter:
    return RateLimiter(
        global_rps=10.0, tool_capacity=1000.0, clock=lambda: 0.0, **kwargs
    )


async def test_failing_redis_falls_back_to_local_global_bucket() -> None:
    local = _frozen_limiter()
    local_allowed = sum([await local.allow("get_gene") for _ in range(30)])

    failing = _frozen_limiter()
    failing._redis = _FailingRedis()
    failing_allowed = sum([await failing.allow("get_gene") for _ in range(30)])

    assert local_allowed == 20
    assert failing_allowed == local_allowed


async def test_slow_redis_does_not_block_the_event_loop() -> None:
    limiter = _frozen_limiter()
    redis = _GatedRedis()
    limiter._redis = redis
    middleware = RateLimitMiddleware(limiter)
    context: Any = SimpleNamespace(message=SimpleNamespace(name="get_gene"))

    async def call_next(_context: Any) -> str:
        return "ok"

    call = asyncio.create_task(middleware.on_call_tool(context, call_next))
    await asyncio.wait_for(redis.entered.wait(), timeout=1)
    # Other work on the loop progresses while the Redis call is in flight.
    heartbeat = await asyncio.wait_for(asyncio.sleep(0, result="beat"), timeout=1)
    assert heartbeat == "beat"
    assert not call.done()

    redis.release.set()
    assert await asyncio.wait_for(call, timeout=1) == "ok"


async def test_server_lifespan_closes_redis_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KGDB_MCP_API_BASE_URL", "http://test-backend:8000")
    monkeypatch.setenv("KGDB_MCP_REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    settings: Settings = get_settings()
    get_settings.cache_clear()

    mcp = build_app(settings)
    limiter = get_limiter()
    assert limiter is not None and limiter._redis is not None
    await limiter._redis.aclose()  # release the real lazy client before swapping
    redis = _GatedRedis()
    limiter._redis = redis

    async with Client(mcp):
        assert not redis.closed
    assert redis.closed


async def test_unknown_and_overflow_tools_are_bounded() -> None:
    limiter = RateLimiter(
        global_rps=1000.0,
        tool_capacity=5.0,
        clock=lambda: 0.0,
        known_tools=frozenset({"get_gene"}),
    )
    for i in range(100):
        await limiter.allow(f"bogus_tool_{i}")
    assert limiter._tool_buckets == {}
    # Unknown tools share one bounded bucket, so later calls are rejected.
    assert await limiter.allow("bogus_tool_extra") is False

    capped = RateLimiter(
        global_rps=1000.0,
        tool_capacity=100.0,
        clock=lambda: 0.0,
        max_tool_buckets=4,
    )
    for i in range(20):
        await capped.allow(f"tool_{i}")
    assert len(capped._tool_buckets) == 4


async def test_build_app_wires_known_tools_and_preserves_heavy_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KGDB_MCP_API_BASE_URL", "http://test-backend:8000")
    monkeypatch.setenv("KGDB_MCP_RATE_LIMIT_GLOBAL_RPS", "1000")
    monkeypatch.delenv("KGDB_MCP_REDIS_URL", raising=False)
    get_settings.cache_clear()
    settings: Settings = get_settings()
    get_settings.cache_clear()

    mcp = build_app(settings)
    limiter = get_limiter()
    assert limiter is not None
    limiter._clock = lambda: 0.0

    async with Client(mcp):
        for i in range(65):
            await limiter.allow(f"fake_tool_{i}")
        assert limiter._tool_buckets == {}

        heavy_allowed = sum(
            [await limiter.allow("get_interaction_partners") for _ in range(15)]
        )
        assert heavy_allowed == 10
        assert limiter._tool_buckets["get_interaction_partners"]._capacity == 10.0


async def test_sub_one_rps_redis_window_and_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "kidney_genetics_mcp.server_ratelimit.time.time", lambda: 1000.0
    )

    class _CountingRedis:
        def __init__(self) -> None:
            self.counts: dict[str, int] = {}
            self.expires: list[tuple[str, int]] = []

        async def incr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

        async def expire(self, key: str, seconds: int) -> bool:
            self.expires.append((key, seconds))
            return True

    limiter = RateLimiter(global_rps=0.5, tool_capacity=100.0, clock=lambda: 0.0)
    redis = _CountingRedis()
    limiter._redis = redis

    # 0.5 rps => window=2s, limit=1, TTL=3s; first passes, second rejected.
    assert await limiter.allow("get_gene") is True
    assert await limiter.allow("get_gene") is False
    # expire is called on every Redis hit to heal orphan keys.
    assert len(redis.expires) == 2
    assert all(ttl == 3 for _, ttl in redis.expires)


async def test_redis_outage_backoff_skips_repeated_calls() -> None:
    class _FlakyRedis:
        def __init__(self) -> None:
            self.calls = 0
            self.fail = True

        async def incr(self, key: str) -> int:
            self.calls += 1
            if self.fail:
                raise ConnectionError("redis down")
            return 1

        async def expire(self, key: str, seconds: int) -> bool:
            return True

    now = 100.0
    limiter = RateLimiter(global_rps=10.0, tool_capacity=100.0, clock=lambda: now)
    redis = _FlakyRedis()
    limiter._redis = redis

    assert await limiter.allow("get_gene") is True
    assert redis.calls == 1
    # Subsequent calls during the 30s backoff window skip Redis completely.
    for _ in range(5):
        await limiter.allow("get_gene")
    assert redis.calls == 1

    # Once backoff expires, Redis is retried and used again.
    now = 131.0
    redis.fail = False
    assert await limiter.allow("get_gene") is True
    assert redis.calls == 2


async def test_server_lifespan_closes_api_client_and_limiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kidney_genetics_mcp.client.api_client import ApiClient

    closed_clients: list[ApiClient] = []
    orig_aclose = ApiClient.aclose

    async def tracking_aclose(self: ApiClient) -> None:
        closed_clients.append(self)
        await orig_aclose(self)

    monkeypatch.setattr(ApiClient, "aclose", tracking_aclose)
    monkeypatch.setenv("KGDB_MCP_API_BASE_URL", "http://test-backend:8000")
    monkeypatch.setenv("KGDB_MCP_REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    settings: Settings = get_settings()
    get_settings.cache_clear()

    mcp = build_app(settings)
    limiter = get_limiter()
    assert limiter is not None and limiter._redis is not None
    await limiter._redis.aclose()
    redis = _GatedRedis()
    limiter._redis = redis

    async with Client(mcp):
        assert len(closed_clients) == 0
        assert not redis.closed
    assert len(closed_clients) == 1
    assert redis.closed
