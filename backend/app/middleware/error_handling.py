"""
Standardized exception handlers for the Kidney Genetics Database API.
"""

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.core.exceptions import log_exception
from app.core.logging import get_logger
from app.core.responses import ResponseBuilder
from app.middleware.logging_middleware import redact_url

logger = get_logger(__name__)


def register_error_handlers(app: FastAPI) -> None:
    """Register exception handlers with FastAPI application.

    Args:
        app: FastAPI application instance
    """

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        """Handle HTTP exceptions with standardized format."""
        response = ResponseBuilder.build_error_response(
            status_code=exc.status_code,
            error_code="HTTP_ERROR",
            title="HTTP Error",
            detail=exc.detail,
            request=request,
        )
        response.headers.update(exc.headers or {})  # Retry-After, WWW-Authenticate
        return response

    @app.exception_handler(RequestValidationError)
    async def request_validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Handle request validation errors with standardized format."""
        errors = exc.errors()
        if errors:
            # Use first error for main message
            first_error = errors[0]
            field = ".".join(str(loc) for loc in first_error["loc"] if loc != "body")
            reason = first_error["msg"]

            return ResponseBuilder.build_validation_error(field, reason, request)
        else:
            return ResponseBuilder.build_validation_error(request=request)

    @app.exception_handler(SQLAlchemyError)
    async def database_exception_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        """Handle database errors."""
        error_id = log_exception(exc, {"request_path": redact_url(str(request.url))})

        return ResponseBuilder.build_error_response(
            status_code=503,
            error_code="DATABASE_ERROR",
            title="Database Service Unavailable",
            detail="Database service temporarily unavailable. Please try again later.",
            error_id=error_id,
            request=request,
        )

    @app.exception_handler(ResponseValidationError)
    async def response_validation_exception_handler(
        request: Request, exc: ResponseValidationError
    ) -> JSONResponse:
        """Handle response validation errors (500 - internal server error)."""
        error_id = log_exception(
            exc, {"request_path": redact_url(str(request.url)), "validation_errors": exc.errors()}
        )

        logger.sync_error(
            "Response validation error", error_id=error_id, validation_errors=exc.errors()
        )

        return ResponseBuilder.build_error_response(
            status_code=500,
            error_code="RESPONSE_VALIDATION_ERROR",
            title="Internal Server Error",
            detail="Server response validation failed. This is a server-side error.",
            error_id=error_id,
            request=request,
        )

    logger.sync_info("Exception handlers registered")
