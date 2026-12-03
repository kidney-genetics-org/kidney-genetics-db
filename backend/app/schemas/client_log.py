"""Schemas for client-side log reporting."""

import json
from typing import Any

from pydantic import BaseModel, Field, field_validator

MAX_CLIENT_LOG_CONTEXT_BYTES = 16_384


class ClientLogCreate(BaseModel):
    """Schema for incoming client-side log entries."""

    level: str = Field(
        ...,
        pattern="^(DEBUG|INFO|WARN|ERROR|CRITICAL)$",
        description="Log level",
    )
    message: str = Field(..., max_length=2000, description="Log message")
    error_type: str | None = Field(None, max_length=200, description="Error class name")
    error_message: str | None = Field(None, max_length=2000, description="Error message")
    stack_trace: str | None = Field(None, max_length=10000, description="Error stack trace")
    url: str | None = Field(None, max_length=2000, description="Page URL where error occurred")
    user_agent: str | None = Field(None, max_length=500, description="Browser user agent")
    context: dict[str, Any] | None = Field(None, description="Additional context (JSONB)")

    @field_validator("context")
    @classmethod
    def validate_context_size(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        """Cap serialized context payload size to prevent unbounded JSONB writes."""
        if v is not None:
            encoded = json.dumps(v, default=str).encode("utf-8")
            if len(encoded) > MAX_CLIENT_LOG_CONTEXT_BYTES:
                raise ValueError(
                    f"context payload exceeds maximum size of {MAX_CLIENT_LOG_CONTEXT_BYTES} bytes"
                )
        return v


class ClientLogResponse(BaseModel):
    """Response after accepting a client log."""

    status: str = "accepted"
