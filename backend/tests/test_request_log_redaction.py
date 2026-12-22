"""Tokens in query strings and headers never reach the request log."""

from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.logging.unified_logger import UnifiedLogger
from app.middleware.error_handling import register_error_handlers
from app.middleware.logging_middleware import LoggingMiddleware

SECRET = "synthetic-secret-77"


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def log(self: UnifiedLogger, level: str, message: str, **kwargs: Any) -> None:
        seen.append((message, kwargs))

    def sync_log(self: UnifiedLogger, level: str, message: str, **kwargs: Any) -> None:
        seen.append((message, kwargs))

    monkeypatch.setattr(UnifiedLogger, "log", log)
    monkeypatch.setattr(UnifiedLogger, "sync_log", sync_log)
    return seen


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(LoggingMiddleware)
    register_error_handlers(app)

    @app.get("/ok")
    def ok() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/redirect")
    def redirect() -> RedirectResponse:
        return RedirectResponse(f"/login?oauth_code={SECRET}&next=%2Freviews", status_code=302)

    @app.get("/database")
    def database() -> None:
        raise OperationalError("SELECT 1", {}, Exception("down"))

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("boom")

    @app.get("/refused")
    def refused() -> None:
        raise HTTPException(status_code=403)

    return TestClient(app, follow_redirects=False)


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/ok", "/redirect", "/database", "/boom", "/refused"])
@pytest.mark.parametrize(
    "param",
    ["link_token", "token", "code", "state", "access_token", "refresh_token", "%74oken", "TOKEN"],
)
def test_token_parameters_are_redacted(
    client: TestClient, records: list[tuple[str, dict[str, Any]]], path: str, param: str
) -> None:
    client.get(
        f"{path}?search=PKD1&{param}={SECRET}",
        headers={"Referer": f"https://kg.example/reset-password?token={SECRET}"},
    )
    assert records
    assert SECRET not in repr(records)
    started = next(fields for message, fields in records if message == "Request started")
    assert started["query_params"]["search"] == "PKD1"
    assert "search=PKD1" in started["url"]
    assert "[REDACTED]" in started["url"]


@pytest.mark.unit
def test_service_token_header_is_redacted_and_plain_urls_are_kept(
    client: TestClient, records: list[tuple[str, dict[str, Any]]]
) -> None:
    client.get("/ok?q=a%20b&page[size]=5", headers={"X-KGDB-Service-Token": SECRET})
    assert SECRET not in repr(records)
    assert records[0][1]["url"] == "http://testserver/ok?q=a%20b&page[size]=5"


@pytest.mark.unit
def test_a_malformed_referer_does_not_break_the_request(
    client: TestClient, records: list[tuple[str, dict[str, Any]]]
) -> None:
    assert client.get("/ok", headers={"Referer": "http://["}).status_code == 200
