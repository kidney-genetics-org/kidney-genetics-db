"""API rate limiting using SlowAPI with Redis backend.

Provides tiered rate limiting:
- Anonymous (IP-based): 60 req/min
- Authenticated (JWT): 300 req/min
- Admin: 1000 req/min (safety net)

Uses Redis DB 1 (separate from ARQ on DB 0).
Falls back to in-memory if Redis unavailable.
"""

import contextvars
from typing import Any
from urllib.parse import urlparse

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Limit strings for per-endpoint and tiered default use
LIMIT_ANONYMOUS = "60/minute"
LIMIT_AUTHENTICATED = "300/minute"
LIMIT_ADMIN = "1000/minute"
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
    """Determine rate limit key: admin/user ID if authenticated, else IP address."""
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


def _get_default_limit(key: str) -> str:
    """Return tiered default limit string based on rate limit key prefix."""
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
    """Get storage URI with Redis fallback to in-memory."""
    uri = _build_redis_url()
    r = None
    try:
        import redis

        r = redis.from_url(uri)
        r.ping()
        logger.sync_info("Rate limiter using Redis storage", uri=_redact_redis_uri(uri))
        return uri
    except Exception:
        logger.sync_warning("Redis unavailable for rate limiting, using in-memory storage")
        return "memory://"
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass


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


limiter = _TieredLimiter(
    key_func=_get_rate_limit_key,
    storage_uri=_get_storage_uri(),
    default_limits=[_default_limit_for_current_request],
    headers_enabled=True,
)
