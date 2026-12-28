"""
Logging middleware for comprehensive request/response logging with correlation.

Replaces the existing error handling middleware with enhanced logging
capabilities, request correlation, and automatic context binding.
"""

import asyncio
import re
import time
import traceback
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.core.logging import get_logger
from app.core.logging.context import bind_context, clear_context, extract_context_from_request
from app.core.rate_limit import get_client_ip

REDACTED = "[REDACTED]"
# OAuth code and state, and anything named like a token, secret, password or API key
_SENSITIVE_NAME = re.compile(
    r"(^|_)(code|code_verifier|state)$|(token|secret|password|api[_-]?key)$", re.I
)
_NESTED_NAME = re.compile(r"(?:^|[?&;#])([^=?&;#]+)=")


def _is_sensitive_name(name: str) -> bool:
    """True for token, access_token, api_key, token[] or user[password]."""
    return any(_SENSITIVE_NAME.search(part) for part in re.split(r"[\[\]]", name))


def _holds_sensitive_param(value: str) -> bool:
    """True if a value is itself a URL or query string with a token, encoded or not."""
    for _ in range(5):
        if any(_is_sensitive_name(name) for name in _NESTED_NAME.findall(value)):
            return True
        decoded = unquote_plus(value)
        if decoded == value:
            return False
        value = decoded
    return True  # encoded so many times that it hides something


def redact_params(params: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Replace the values of token-like query parameters."""
    return [
        (k, REDACTED if _is_sensitive_name(k) or _holds_sensitive_param(v) else v)
        for k, v in params
    ]


def redact_url(url: str) -> str:
    """Replace the values of token-like query parameters in a URL; other URLs stay unchanged."""
    try:
        parts = urlsplit(url)
    except ValueError:  # a client can send any Referer
        return "[INVALID URL]"
    if _holds_sensitive_param(parts.fragment):
        parts = parts._replace(fragment=REDACTED)
        url = urlunsplit(parts)
    params = parse_qsl(parts.query, keep_blank_values=True)
    redacted = redact_params(params)
    if redacted == params:
        return url
    return urlunsplit(parts._replace(query=urlencode(redacted, safe="[]/")))


def _strip_nul(value: Any) -> Any:
    """Drop NUL characters, which PostgreSQL stores neither in text nor in jsonb."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    return value


class LoggingMiddleware(BaseHTTPMiddleware):
    """
    Comprehensive logging middleware for request/response lifecycle tracking.

    Provides:
    - Unique request ID generation for correlation
    - Automatic context binding for all logs in request
    - Request/response timing and performance tracking
    - Enhanced error logging with full context
    - Replaces existing error handling middleware
    """

    def __init__(
        self,
        app: ASGIApp,
        log_request_body: bool = False,
        log_response_body: bool = False,
        max_body_size: int = 10000,
        slow_request_threshold_ms: int = 1000,
        exclude_paths: list[str] | None = None,
    ) -> None:
        super().__init__(app)
        self.log_request_body = log_request_body
        self.log_response_body = log_response_body
        self.max_body_size = max_body_size
        self.slow_request_threshold_ms = slow_request_threshold_ms
        self.exclude_paths = exclude_paths or ["/health", "/docs", "/redoc", "/openapi.json"]
        self.logger = get_logger("request_middleware")

    def _should_log_request(self, request: Request) -> bool:
        """Determine if request should be logged."""
        return request.url.path not in self.exclude_paths

    def _sanitize_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """Remove sensitive headers from logging."""
        sensitive_headers = {
            "authorization",
            "cookie",
            "set-cookie",
            "x-api-key",
            "x-auth-token",
            "x-access-token",
            "authentication",
            "x-kgdb-service-token",
        }
        url_headers = {"referer", "location"}  # reset and OAuth links carry their token
        return {
            key: REDACTED
            if key.lower() in sensitive_headers
            else redact_url(value)
            if key.lower() in url_headers
            else value
            for key, value in headers.items()
        }

    async def _read_request_body(self, request: Request) -> str | None:
        """Safely read request body for logging."""
        # Auth bodies carry passwords, reset tokens and refresh tokens (#285)
        if not self.log_request_body or request.url.path.startswith("/api/auth"):
            return None

        try:
            body = await request.body()
            if len(body) > self.max_body_size:
                return f"[BODY TOO LARGE: {len(body)} bytes]"

            try:
                decoded: str = body.decode("utf-8")
                return decoded[: self.max_body_size]
            except UnicodeDecodeError:
                return f"[BINARY BODY: {len(body)} bytes]"
        except Exception:
            return "[ERROR READING BODY]"

    def _extract_client_info(self, request: Request) -> dict[str, str]:
        """Extract client information from request."""
        return {
            "ip_address": get_client_ip(request),
            "user_agent": request.headers.get("User-Agent", "unknown"),
            "referer": redact_url(request.headers.get("Referer", "")),
        }

    def _bind_user(self, request: Request) -> None:
        """Put the user that get_current_user found on this request's log row."""
        user_id = getattr(request.state, "user_id", None)
        if user_id is not None:
            bind_context(user_id=user_id)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process request and response with comprehensive logging."""
        if not self._should_log_request(request):
            return await call_next(request)

        # Clear any existing context and set up request context
        clear_context()

        # Extract and bind request context
        context = _strip_nul(extract_context_from_request(request))
        bind_context(**context)

        # Record start time
        start_time = time.perf_counter()

        # One row per request, written when it ends: "completed", "failed" or "cancelled"
        request_info: dict[str, Any] = _strip_nul(
            {
                "url": redact_url(str(request.url)),
                "query_params": dict(redact_params(request.query_params.multi_items())),
                "headers": self._sanitize_headers(dict(request.headers)),
                "client_info": self._extract_client_info(request),
                "request_body": await self._read_request_body(request),
            }
        )
        request_line = _strip_nul(f"{request.method} {request.url.path}")

        def elapsed_ms() -> float:
            return (time.perf_counter() - start_time) * 1000

        # Process request
        response = None
        try:
            response = await call_next(request)

        except asyncio.CancelledError:
            # The logger must not await here: the task is being cancelled
            self._bind_user(request)
            self.logger.sync_warning(
                f"Request cancelled: {request_line}",
                processing_time_ms=int(elapsed_ms()),
                **request_info,
            )
            raise

        except Exception as e:
            self._bind_user(request)

            # Log the error with full context
            await self.logger.error(
                "Request failed with unhandled exception",
                error=e,
                status_code=500,
                processing_time_ms=int(elapsed_ms()),
                error_type=e.__class__.__name__,
                error_message=_strip_nul(str(e)),
                traceback=_strip_nul(traceback.format_exc()),
                **request_info,
            )

            # Return standardized error response
            return JSONResponse(
                status_code=500,
                content={
                    "error_code": "INTERNAL_SERVER_ERROR",
                    "message": "An internal server error occurred",
                    "request_id": context.get("request_id", "unknown"),
                    "timestamp": time.time(),
                },
            )

        # Calculate processing time
        processing_time = elapsed_ms()
        self._bind_user(request)

        # Extract response information
        response_data: dict[str, Any] = {}
        if self.log_response_body and hasattr(response, "body"):
            try:
                body_bytes = getattr(response, "body", b"")
                if body_bytes and len(body_bytes) <= self.max_body_size:
                    try:
                        response_data["response_body"] = body_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        response_data["response_body"] = (
                            f"[BINARY RESPONSE: {len(body_bytes)} bytes]"
                        )
                else:
                    response_data["response_body"] = (
                        f"[RESPONSE TOO LARGE: {len(body_bytes)} bytes]"
                    )
            except Exception:
                response_data["response_body"] = "[ERROR READING RESPONSE]"

        # Determine log level based on status code and processing time
        status_code = response.status_code
        if status_code >= 500:
            log_level = "ERROR"
        elif status_code >= 400 or processing_time > self.slow_request_threshold_ms:
            log_level = "WARNING"
        else:
            log_level = "INFO"

        # Log request completion
        log_message = f"Request completed: {request_line}"

        # Build common kwargs for logging
        log_kwargs: dict[str, Any] = {
            "status_code": status_code,
            "processing_time_ms": int(processing_time),
            **request_info,
            "response_headers": self._sanitize_headers(dict(response.headers)),
        }
        log_kwargs.update(response_data)

        if log_level == "ERROR":
            await self.logger.error(log_message, **log_kwargs)
        elif log_level == "WARNING":
            await self.logger.warning(log_message, **log_kwargs)
        else:
            await self.logger.info(log_message, **log_kwargs)

        # Add performance and correlation headers
        response.headers["X-Request-ID"] = context.get("request_id", "unknown")
        response.headers["X-Processing-Time"] = f"{processing_time:.1f}ms"

        return response
