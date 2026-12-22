"""API rate limiting using SlowAPI with Redis backend.

Tiered default limits, counted per client and endpoint function:
- Anonymous (IP-based): 60 req/min
- Authenticated (JWT): 300 req/min
- Admin: 1000 req/min (safety net)
- MCP service (X-KGDB-Service-Token, GET only): 1200 req/min

They cover every router endpoint through ``enforce_default_limit``, an app-level dependency.
``@limiter.limit`` replaces the default on the endpoints that carry it. The default is per
endpoint, not one bucket per client: a gene page alone needs four requests, and a hospital's
users share one NAT address. It is keyed by endpoint function, not URL, so walking
``/api/genes/{symbol}`` fills one bucket.

Uses Redis DB 1 (separate from ARQ on DB 0). While Redis is unavailable, limits are counted in
memory (``RedisWithFallbackStorage``).
"""

import contextvars
import hmac
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import urlparse

from limits.storage import MemoryStorage, RedisStorage, Storage
from redis.backoff import NoBackoff
from redis.retry import Retry
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection, Request
from starlette.routing import Match, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Limit strings for per-endpoint and tiered default use
LIMIT_ANONYMOUS = "60/minute"
LIMIT_AUTHENTICATED = "300/minute"
LIMIT_ADMIN = "1000/minute"
LIMIT_SERVICE = "1200/minute"  # per endpoint; the MCP server caps itself at 10 req/s in total
LIMIT_AUTH_LOGIN = "5/minute"
LIMIT_AUTH_REGISTER = "3/minute"
LIMIT_AUTH_REFRESH = "30/minute"
LIMIT_GENE_LIST = "30/minute"
LIMIT_NETWORK = "10/minute"
LIMIT_STATISTICS = "30/minute"
LIMIT_PIPELINE = "5/hour"
LIMIT_CLIENT_LOGS = "30/minute"
LIMIT_CURATION_REPORT = "5/hour"  # public report form, per IP
LIMIT_VOLUNTEER_APPLICATION = "3/hour"  # public volunteer form, per IP

SERVICE_TOKEN_HEADER = b"x-kgdb-service-token"
SERVICE_KEY = "service:mcp"
_SERVICE_STATE = "rate_limit_service"

# A stalled Redis blocks the event loop for at most this long, once per outage
_REDIS_TIMEOUT_SECONDS = 0.25
_REDIS_PROBE_SECONDS = 5.0

_current_request: contextvars.ContextVar[Request | None] = contextvars.ContextVar(
    "rate_limit_request", default=None
)


def get_client_ip(request: Request) -> str:
    """Client IP from our nginx's X-Real-IP, else the direct peer.

    Never the left end of X-Forwarded-For: clients write it, so it let anyone rotate
    their rate-limit key (#374). nginx.prod.conf resolves the address behind NPM.
    """
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    if request.client and request.client.host:
        return str(request.client.host)
    return str(get_remote_address(request))


# Backward-compatible alias used by tests
_get_real_ip = get_client_ip


def _get_rate_limit_key(request: Request) -> str:
    """Rate limit key: the MCP service, else admin/user ID if authenticated, else IP address."""
    if _is_service_request(request):
        return SERVICE_KEY
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            from app.core.security import verify_token

            payload = verify_token(auth_header.split(" ", 1)[1], token_type="access")
            if payload and "sub" in payload:
                # Check for admin role — give higher limits
                role = payload.get("role", "")
                if role == "admin":
                    return f"admin:{payload['sub']}"
                return f"user:{payload['sub']}"
        except Exception:
            pass
    return f"ip:{get_client_ip(request)}"


def _is_service_request(request: Request) -> bool:
    """True for a read carrying the MCP service token (checked by ServiceTokenMiddleware).

    Reads only: the MCP server never writes, so a leaked token does not lift the login limit.
    """
    return request.scope.get("state", {}).get(_SERVICE_STATE) is True and request.scope.get(
        "method"
    ) in ("GET", "HEAD")


def _get_default_limit(key: str) -> str:
    """Return tiered default limit string based on rate limit key prefix."""
    if key == SERVICE_KEY:
        return LIMIT_SERVICE
    if key.startswith("admin:"):
        return LIMIT_ADMIN
    if key.startswith("user:"):
        return LIMIT_AUTHENTICATED
    return LIMIT_ANONYMOUS


def _default_limit_for_current_request() -> str:
    """Resolve tiered default limit for the active request bound by _TieredLimiter."""
    request = _current_request.get()
    if request is None:
        return LIMIT_ANONYMOUS
    return _get_default_limit(_get_rate_limit_key(request))


def _build_redis_url() -> str:
    """Build Redis URL for rate limiting using separate DB."""
    base = settings.REDIS_URL
    # Replace DB number in URL
    if "/" in base.rsplit(":", 1)[-1]:
        # URL has a DB number, replace it
        return base.rsplit("/", 1)[0] + f"/{settings.REDIS_RATE_LIMIT_DB}"
    return f"{base}/{settings.REDIS_RATE_LIMIT_DB}"


def _redact_redis_uri(uri: str) -> str:
    """Redact credentials from a Redis URI before logging."""
    parsed = urlparse(uri)
    if parsed.password is None and parsed.username is None:
        return uri
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return parsed._replace(netloc=f"***@{host}{port}").geturl()


def _get_storage_uri() -> str:
    """Redis URI for the limits, with a log line on whether it answers right now."""
    uri = _build_redis_url()
    r = None
    try:
        import redis

        r = redis.from_url(
            uri,
            socket_timeout=_REDIS_TIMEOUT_SECONDS,
            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
        )
        r.ping()
        logger.sync_info("Rate limiter using Redis storage", uri=_redact_redis_uri(uri))
    except Exception:
        logger.sync_warning(
            "Redis unavailable for rate limiting, using in-memory storage until it is back"
        )
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass
    return uri


_R = TypeVar("_R")


class RedisWithFallbackStorage(Storage):
    """Redis counters that switch to memory while Redis fails, so limits never break requests.

    slowapi's own fallback raises when Redis dies between counting a hit and writing the headers,
    and probes for recovery on the event loop. Here the first failure (bounded by the socket
    timeouts) switches to memory, and a daemon thread switches back.
    """

    STORAGE_SCHEME = ["fallback+redis", "fallback+rediss"]

    def __init__(self, uri: str, wrap_exceptions: bool = False, **options: Any) -> None:
        super().__init__(uri, wrap_exceptions=wrap_exceptions)
        self._redis = RedisStorage(
            uri.removeprefix("fallback+"),
            socket_timeout=_REDIS_TIMEOUT_SECONDS,
            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
            retry=Retry(NoBackoff(), 0),  # type: ignore[arg-type]
            **options,
        )
        self._memory = MemoryStorage()
        self._lock = threading.Lock()
        self.redis_down = False

    @property
    def base_exceptions(self) -> type[Exception]:
        return Exception

    def _call(self, operation: Callable[[Storage], _R]) -> _R:
        if not self.redis_down:
            try:
                return operation(self._redis)
            except Exception as e:
                self._mark_down(e)
        return operation(self._memory)

    def _mark_down(self, error: Exception) -> None:
        with self._lock:
            if self.redis_down:
                return
            self.redis_down = True
        logger.sync_warning(
            "Redis failed, counting rate limits in memory", error_type=type(error).__name__
        )
        threading.Thread(target=self._probe, name="rate-limit-redis-probe", daemon=True).start()

    def _probe(self) -> None:
        while True:
            time.sleep(_REDIS_PROBE_SECONDS)
            try:
                # A write, not a ping: a full or read-only Redis answers pings
                self._redis.incr("probe", 1)
            except Exception:
                continue
            self.redis_down = False
            logger.sync_info("Redis is back, counting rate limits there again")
            return

    def incr(self, key: str, expiry: int, amount: int = 1) -> int:
        return self._call(lambda s: s.incr(key, expiry, amount=amount))

    def get(self, key: str) -> int:
        return self._call(lambda s: s.get(key))

    def get_expiry(self, key: str) -> float:
        return self._call(lambda s: s.get_expiry(key))

    def check(self) -> bool:
        return True

    def reset(self) -> int | None:
        return self._call(lambda s: s.reset())

    def clear(self, key: str) -> None:
        self._call(lambda s: s.clear(key))


class _TieredLimiter(Limiter):
    """Limiter subclass that binds the active request so default limits can be tiered."""

    def _check_request_limit(
        self,
        request: Request,
        endpoint_func: Any,
        in_middleware: bool = True,
    ) -> None:
        token = _current_request.set(request)
        try:
            super()._check_request_limit(request, endpoint_func, in_middleware=in_middleware)
        finally:
            _current_request.reset(token)

    def check_default_limit(self, request: Request, endpoint: Callable[..., Any]) -> None:
        """Count the request against its tier's default limit for this endpoint."""
        # getattr: a class-based endpoint or functools.partial has no __name__
        name = f"{endpoint.__module__}.{getattr(endpoint, '__name__', type(endpoint).__name__)}"
        if name in self._exempt_routes:
            return
        service = _is_service_request(request)
        if not service and name in self._route_limits and not request.path_params:
            return  # the decorator counts it
        # Decorated limits are counted per URL. With path parameters the default limit applies as
        # well, or walking e.g. /api/genes/{symbol}/position-statistics would be unlimited.
        # slowapi keys by request path; hand it the endpoint name instead.
        state = request.state  # creates scope["state"], which the copy then shares
        by_endpoint = Request({**request.scope, "path": name})
        self._check_request_limit(by_endpoint, endpoint, in_middleware=True)
        if service:
            state._rate_limiting_complete = True  # the decorator must not apply its own limit


limiter = _TieredLimiter(
    key_func=_get_rate_limit_key,
    storage_uri=f"fallback+{_get_storage_uri()}",
    default_limits=[_default_limit_for_current_request],
    headers_enabled=True,
)


async def enforce_default_limit(connection: HTTPConnection) -> None:
    """App-level dependency applying the default limit to every router endpoint.

    A dependency runs after routing, so it knows the endpoint however FastAPI nests routers;
    slowapi's middleware scans ``app.routes`` and treats every nested route as exempt.
    """
    if connection.scope["type"] == "http" and limiter.enabled:
        limiter.check_default_limit(Request(connection.scope), connection.scope["endpoint"])


class RateLimitMiddleware:
    """Writes the X-RateLimit headers, and limits the plain routes that have no dependencies.

    Those are FastAPI's own /docs, /redoc and /openapi.json.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not limiter.enabled:
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        state = request.state

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                current = getattr(state, "view_rate_limit", None)
                if current is not None and "X-RateLimit-Limit" not in headers:
                    limiter._inject_asgi_headers(headers, current)
            await send(message)

        for route in scope["app"].routes:
            if type(route) is Route and route.matches(scope)[0] == Match.FULL:
                try:
                    limiter.check_default_limit(request, route.endpoint)
                except RateLimitExceeded as e:
                    response = _rate_limit_exceeded_handler(request, e)
                    await response(scope, receive, send)
                    return
                break

        await self.app(scope, receive, send_with_headers)


class ServiceTokenMiddleware:
    """Checks X-KGDB-Service-Token and removes it before anything can log the headers.

    Must stay outside LoggingMiddleware, which writes request headers to system_logs.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            sent = [v for k, v in scope["headers"] if k == SERVICE_TOKEN_HEADER]
            if sent:
                headers = [(k, v) for k, v in scope["headers"] if k != SERVICE_TOKEN_HEADER]
                state = {**scope.get("state", {}), _SERVICE_STATE: _is_service_token(sent[0])}
                scope = {**scope, "headers": headers, "state": state}
        await self.app(scope, receive, send)


def _is_service_token(value: bytes) -> bool:
    configured = settings.MCP_SERVICE_TOKEN
    expected = configured.get_secret_value().strip().encode() if configured else b""
    # An empty setting (unset variable in Compose) must not match an empty header
    return bool(expected) and hmac.compare_digest(value.strip(), expected)
