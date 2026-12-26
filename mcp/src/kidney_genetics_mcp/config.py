"""Runtime configuration for the Kidney-Genetics-DB MCP server."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-driven settings (prefix ``KGDB_MCP_``)."""

    model_config = SettingsConfigDict(
        env_prefix="KGDB_MCP_",
        env_file=".env",
        # A retired variable left in .env must not stop the server.
        extra="ignore",
        # A validation error must not print the value: it could be the token.
        hide_input_in_errors=True,
    )

    api_base_url: str = "http://localhost:8000"
    #: Sent as ``X-KGDB-Service-Token`` to ``api_base_url`` only, so the API counts
    #: this server in its own rate-limit bucket. Unset: anonymous per-IP limits.
    backend_service_token: SecretStr | None = None
    request_timeout_seconds: float = 30.0
    cache_ttl_default_seconds: int = 300
    host: str = "0.0.0.0"
    port: int = 8789
    mode_char_budgets: dict[str, Annotated[int, Field(ge=1000)]] = {
        "minimal": 4000,
        "compact": 12000,
        "standard": 24000,
        "full": 48000,
    }
    #: Hard cap on one serialized tool result, envelope included. The floor keeps
    #: ``get_capabilities`` (about 11,500 characters) whole.
    max_response_chars_cap: int = Field(default=80000, ge=16000)
    allowed_origins: Annotated[list[str], NoDecode] = [
        "https://claude.ai",
        "https://claude.com",
    ]
    redis_url: str | None = None
    rate_limit_global_rps: float = 10.0

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _split_csv_origins(cls, value: object) -> object:
        """Accept a comma-separated string for allowed_origins from env vars.

        pydantic-settings would otherwise expect a JSON array for a ``list``
        field, so a plain ``KGDB_MCP_ALLOWED_ORIGINS=https://a,https://b``
        env value fails to parse. Split it into a list here.

        Args:
            value: The raw value from the environment or default.

        Returns:
            A list of stripped origin strings when *value* is a CSV string,
            otherwise *value* unchanged.
        """
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("backend_service_token")
    @classmethod
    def _clean_token(cls, value: SecretStr | None) -> SecretStr | None:
        """Strip the token; blank means unset (Compose passes ``""`` for unset).

        Args:
            value: The configured token.

        Returns:
            The stripped token, or ``None`` when blank.

        Raises:
            ValueError: If the token cannot be sent as an HTTP header value.
        """
        token = value.get_secret_value().strip() if value else ""
        if not token:
            return None
        if not all("!" <= char <= "~" for char in token):
            raise ValueError("must be printable ASCII without spaces")
        return SecretStr(token)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached :class:`Settings` instance (loaded once at startup)."""
    return Settings()
