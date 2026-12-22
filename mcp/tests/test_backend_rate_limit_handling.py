"""Backend 429 mapping and the service token that gives MCP its own bucket."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client
from pydantic import SecretStr, ValidationError

from kidney_genetics_mcp.client.api_client import SERVICE_TOKEN_HEADER, ApiClient
from kidney_genetics_mcp.config import Settings
from kidney_genetics_mcp.server import build_app
from kidney_genetics_mcp.services.errors import McpToolError

_BASE = "http://test-backend"
_SUMMARY = f"{_BASE}/api/statistics/summary"
_TOKEN = "svc-token-0123456789"


async def _error(headers: dict[str, str]) -> McpToolError:
    respx.get(_SUMMARY).mock(return_value=httpx.Response(429, headers=headers))
    client = ApiClient(base_url=_BASE)
    try:
        with pytest.raises(McpToolError) as exc:
            await client.get("/api/statistics/summary")
        return exc.value
    finally:
        await client.aclose()


@respx.mock
@pytest.mark.parametrize(
    ("header", "seconds"),
    [("37", 37), (" 5 ", 5), ("0", 1), ("999999999999", 3600), ("-4", None)],
)
async def test_429_is_rate_limited_with_the_delay(
    header: str, seconds: int | None
) -> None:
    err = await _error({"Retry-After": header})
    assert err.code == "rate_limited"
    assert err.details.get("retry_after_seconds") == seconds
    assert err.to_envelope()["retryable"] is True


@respx.mock
async def test_429_accepts_an_http_date() -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    err = await _error({"Retry-After": when})
    assert 55 <= err.details["retry_after_seconds"] <= 60


@respx.mock
@pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}])
async def test_429_without_usable_delay_still_says_rate_limited(
    headers: dict[str, str],
) -> None:
    err = await _error(headers)
    assert err.code == "rate_limited"
    assert "retry_after_seconds" not in err.details
    assert err.details["hint"]


@respx.mock
async def test_429_is_not_cached() -> None:
    respx.get(_SUMMARY).mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json={"ok": True})]
    )
    client = ApiClient(base_url=_BASE)
    try:
        with pytest.raises(McpToolError):
            await client.get("/api/statistics/summary")
        assert await client.get("/api/statistics/summary") == {"ok": True}
    finally:
        await client.aclose()


async def _call_stats(settings: Settings) -> dict[str, Any]:
    async with Client(build_app(settings)) as client:
        result = await client.call_tool("get_database_stats", {}, raise_on_error=False)
    assert isinstance(result.structured_content, dict)
    return result.structured_content


@respx.mock
async def test_configured_token_reaches_every_backend_request() -> None:
    route = respx.get(url__startswith=_BASE).mock(
        return_value=httpx.Response(200, json={"data": {}})
    )
    await _call_stats(
        Settings(api_base_url=_BASE, backend_service_token=SecretStr(_TOKEN))
    )
    assert route.call_count == 2  # the summary and /version
    assert {c.request.headers[SERVICE_TOKEN_HEADER] for c in route.calls} == {_TOKEN}


@respx.mock
async def test_no_header_without_a_token() -> None:
    route = respx.get(url__startswith=_BASE).mock(
        return_value=httpx.Response(200, json={"data": {}})
    )
    await _call_stats(Settings(api_base_url=_BASE, backend_service_token=None))
    assert all(SERVICE_TOKEN_HEADER not in c.request.headers for c in route.calls)


@respx.mock
async def test_token_is_not_forwarded_to_a_redirect_target() -> None:
    respx.get(_SUMMARY).mock(
        return_value=httpx.Response(302, headers={"Location": "http://evil.example/x"})
    )
    other = respx.get(url__startswith="http://evil.example").mock(
        return_value=httpx.Response(200, json={})
    )
    client = ApiClient(base_url=_BASE, service_token=_TOKEN)
    try:
        with pytest.raises(McpToolError):
            await client.get("/api/statistics/summary")
    finally:
        await client.aclose()
    assert not other.called


async def test_plain_http_token_requests_bypass_an_environment_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    client = ApiClient(base_url=_BASE, service_token=_TOKEN)
    try:
        transport = client._client._transport_for_url(httpx.URL(_SUMMARY))
        assert transport is client._client._transport  # direct, not the proxy mount
    finally:
        await client.aclose()


@respx.mock
@pytest.mark.parametrize(
    "outcome",
    [
        httpx.Response(429),
        httpx.Response(401),
        httpx.Response(500),
        httpx.ConnectError("refused"),
        RuntimeError(f"boom {_TOKEN}"),
    ],
)
async def test_token_never_reaches_errors_or_logs(
    outcome: Any, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    respx.get(url__startswith=_BASE).mock(side_effect=[outcome, outcome])
    envelope = await _call_stats(
        Settings(api_base_url=_BASE, backend_service_token=SecretStr(_TOKEN))
    )
    assert envelope["success"] is False
    captured = capfd.readouterr()
    assert _TOKEN not in str(envelope) + caplog.text + captured.out + captured.err


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_token_means_unset(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv("KGDB_MCP_BACKEND_SERVICE_TOKEN", blank)
    assert Settings().backend_service_token is None


def test_token_is_stripped_and_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KGDB_MCP_BACKEND_SERVICE_TOKEN", f" {_TOKEN}\n")
    settings = Settings()
    assert settings.backend_service_token is not None
    assert settings.backend_service_token.get_secret_value() == _TOKEN
    assert _TOKEN not in repr(settings)


def test_unusable_token_is_refused_without_printing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KGDB_MCP_BACKEND_SERVICE_TOKEN", "sécret token")
    with pytest.raises(ValidationError) as exc:
        Settings()
    assert "sécret" not in str(exc.value)
