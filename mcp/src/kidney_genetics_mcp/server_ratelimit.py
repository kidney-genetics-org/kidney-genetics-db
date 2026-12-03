"""Token-bucket rate limiter for the Kidney-Genetics-DB MCP server.

Provides a layered rate limiter with:
- A global requests-per-second ceiling (token bucket).
- Per-tool cost budgets so heavy tools get a smaller individual allowance.

The in-process implementation requires no external dependencies and is fully
deterministic when a custom clock is injected (useful for unit tests).

If ``settings.redis_url`` is set, a thin async Redis backend is used instead
for the global bucket, keyed on a per-second window with INCR+EXPIRE semantics.
The Redis path is optional — the in-process path is always available and is the
default. If a Redis operation fails, the limiter falls back to the in-process
global bucket; that fallback ceiling is per process, not shared across workers.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from typing import Any

#: Heavy tools that carry a smaller per-tool burst budget.
HEAVY_TOOLS: frozenset[str] = frozenset(
    {"get_interaction_partners", "get_database_stats"}
)

#: Default per-tool budgets (tokens refilled continuously). Deliberately
#: generous so normal interactive or test use is never throttled.
DEFAULT_TOOL_CAPACITY: float = 30.0
HEAVY_TOOL_CAPACITY: float = 10.0
DEFAULT_MAX_TOOL_BUCKETS: int = 64
REDIS_BACKOFF_SECONDS: float = 30.0


class _TokenBucket:
    """A single token-bucket with capacity and refill rate.

    Tokens are refilled continuously at *rate* tokens/second up to *capacity*.
    Each call to :meth:`consume` removes *cost* tokens and returns whether the
    bucket had enough.
    """

    def __init__(
        self,
        capacity: float,
        rate: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialise the bucket full to *capacity*.

        Args:
            capacity: Maximum number of tokens the bucket can hold.
            rate: Refill rate in tokens per second.
            clock: Monotonic clock callable (injectable for deterministic tests).
        """
        self._capacity = capacity
        self._rate = rate
        self._clock = clock
        self._tokens: float = capacity
        self._last_refill: float = clock()

    def _refill(self) -> None:
        """Add tokens proportional to elapsed time since the last refill."""
        now = self._clock()
        elapsed = now - self._last_refill
        self._last_refill = now
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)

    def consume(self, cost: float = 1.0) -> bool:
        """Attempt to consume *cost* tokens.

        Args:
            cost: Number of tokens to consume (default 1).

        Returns:
            ``True`` when the bucket had enough tokens; ``False`` otherwise (the
            bucket is not modified on failure).
        """
        self._refill()
        if self._tokens >= cost:
            self._tokens -= cost
            return True
        return False

    @property
    def available(self) -> float:
        """Current token count (after refill)."""
        self._refill()
        return self._tokens


class RateLimiter:
    """Layered token-bucket rate limiter (global ceiling + per-tool budgets)."""

    def __init__(
        self,
        global_rps: float = 10.0,
        tool_capacity: float = DEFAULT_TOOL_CAPACITY,
        heavy_tool_capacity: float = HEAVY_TOOL_CAPACITY,
        heavy_tools: frozenset[str] = HEAVY_TOOLS,
        clock: Callable[[], float] = time.monotonic,
        redis_url: str | None = None,
        known_tools: frozenset[str] | None = None,
        max_tool_buckets: int = DEFAULT_MAX_TOOL_BUCKETS,
    ) -> None:
        """Initialise the layered rate limiter.

        Args:
            global_rps: Server-wide requests-per-second ceiling.
            tool_capacity: Burst budget for standard tools.
            heavy_tool_capacity: Burst budget for heavy tools.
            heavy_tools: Set of tool names treated as heavy.
            clock: Monotonic clock callable (injectable for tests).
            redis_url: Optional Redis URL for the global bucket backend.
            known_tools: Optional allowlist of registered tool names; unknown
                names share a single bounded fallback bucket.
            max_tool_buckets: Hard cap on distinct per-tool buckets retained in
                memory; overflow tool names share the fallback bucket.
        """
        self._global_rps = global_rps
        self._tool_capacity = tool_capacity
        self._heavy_tool_capacity = heavy_tool_capacity
        self._heavy_tools = heavy_tools
        self._clock = clock
        self._redis_url = redis_url
        self._known_tools = known_tools
        self._max_tool_buckets = max(1, max_tool_buckets)

        # In-process global bucket (capacity = 2 × rps for burst headroom).
        self._global_bucket = _TokenBucket(
            capacity=max(global_rps * 2, 1.0),
            rate=global_rps,
            clock=clock,
        )
        self._tool_buckets: dict[str, _TokenBucket] = {}
        self._unknown_bucket = _TokenBucket(
            capacity=tool_capacity,
            rate=tool_capacity / 2.0,
            clock=clock,
        )
        self._redis_backoff_until: float = float("-inf")

        self._redis: Any = None
        if redis_url:
            self._redis = self._try_connect_redis(redis_url)

    @staticmethod
    def _try_connect_redis(url: str) -> Any:
        """Attempt to create an async Redis client; return ``None`` on failure.

        The client connects lazily on first use, inside the running event loop.

        Args:
            url: The Redis connection URL.

        Returns:
            A ``redis.asyncio`` client, or ``None`` if the client setup fails.
        """
        try:
            import redis.asyncio as _redis

            # Short timeouts so a stalled Redis falls back instead of hanging calls.
            return _redis.from_url(
                url,
                decode_responses=True,
                socket_timeout=0.5,
                socket_connect_timeout=0.5,
            )
        except Exception:  # noqa: BLE001
            return None

    async def _allow_global(self) -> bool:
        """Check the global limit via Redis INCR+EXPIRE (fixed window).

        Returns:
            Whether the request fits the global ceiling. Without Redis, or when a
            Redis operation fails (or is in its failure backoff window), the
            in-process global bucket decides.
        """
        if self._global_rps <= 0:
            return False
        if self._redis is None or self._clock() < self._redis_backoff_until:
            return self._global_bucket.consume()
        window = max(1, math.ceil(1.0 / self._global_rps))
        limit = max(1, int(self._global_rps * window))
        try:
            window_key = f"kgdb_mcp:ratelimit:global:{int(time.time() // window)}"
            current = await self._redis.incr(window_key)
            await self._redis.expire(window_key, window + 1)
            return int(current) <= limit
        except Exception:  # noqa: BLE001
            self._redis_backoff_until = self._clock() + REDIS_BACKOFF_SECONDS
            return self._global_bucket.consume()

    def _get_tool_bucket(self, tool_name: str) -> _TokenBucket:
        """Return (or lazily create) the per-tool bucket for *tool_name*.

        Unknown tool names (outside ``known_tools``) or names beyond
        ``max_tool_buckets`` share a single bounded fallback bucket so
        attacker-controlled tool names cannot grow memory without bound.

        Args:
            tool_name: The MCP tool name.

        Returns:
            The bucket sized for a heavy, standard, or fallback tool.
        """
        if self._known_tools is not None and tool_name not in self._known_tools:
            return self._unknown_bucket
        bucket = self._tool_buckets.get(tool_name)
        if bucket is not None:
            return bucket
        if len(self._tool_buckets) >= self._max_tool_buckets:
            return self._unknown_bucket
        capacity = (
            self._heavy_tool_capacity
            if tool_name in self._heavy_tools
            else self._tool_capacity
        )
        bucket = _TokenBucket(
            capacity=capacity,
            rate=capacity / 2.0,
            clock=self._clock,
        )
        self._tool_buckets[tool_name] = bucket
        return bucket

    async def allow(self, tool_name: str) -> bool:
        """Return whether this request is within the global and per-tool limits.

        Args:
            tool_name: The MCP tool name being invoked.

        Returns:
            ``True`` when allowed, ``False`` when it should be rejected with a
            ``upstream_unavailable`` error.
        """
        if not await self._allow_global():
            return False
        return self._get_tool_bucket(tool_name).consume()

    async def aclose(self) -> None:
        """Close the optional Redis client and release its connections."""
        if self._redis is not None:
            await self._redis.aclose()

    def stats(self) -> dict[str, Any]:
        """Return a snapshot of current bucket states for observability.

        Returns:
            A dict with ``global_available`` and a per-tool ``tools`` map.
        """
        return {
            "global_available": round(self._global_bucket.available, 2),
            "tools": {
                name: round(bucket.available, 2)
                for name, bucket in self._tool_buckets.items()
            },
        }

    @classmethod
    def from_settings_params(
        cls,
        global_rps: float,
        redis_url: str | None = None,
        known_tools: frozenset[str] | None = None,
    ) -> RateLimiter:
        """Construct a :class:`RateLimiter` from server settings parameters.

        Args:
            global_rps: Global requests-per-second ceiling from settings.
            redis_url: Optional Redis URL from settings.
            known_tools: Optional set of known registered tool names.

        Returns:
            A configured :class:`RateLimiter` instance.
        """
        return cls(
            global_rps=global_rps,
            tool_capacity=DEFAULT_TOOL_CAPACITY,
            heavy_tool_capacity=HEAVY_TOOL_CAPACITY,
            redis_url=redis_url,
            known_tools=known_tools,
        )


# Module-level singleton — populated by build_app(); None until then.
_limiter: RateLimiter | None = None


def get_limiter() -> RateLimiter | None:
    """Return the module-level singleton limiter, or ``None`` if uninitialised."""
    return _limiter


def set_limiter(limiter: RateLimiter | None) -> None:
    """Set the module-level singleton limiter (called by ``build_app``).

    Args:
        limiter: The limiter to install, or ``None`` to clear it.
    """
    global _limiter  # noqa: PLW0603
    _limiter = limiter


def rate_limit_info_json() -> str:
    """Return a JSON string with current limiter stats (for /health or debug).

    Returns:
        A JSON string of the limiter snapshot, or a ``not_initialised`` marker.
    """
    lim = get_limiter()
    if lim is None:
        return json.dumps({"rate_limiter": "not_initialised"})
    return json.dumps({"rate_limiter": lim.stats()})
