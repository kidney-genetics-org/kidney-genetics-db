"""Each request leaves one log row, which names its user and holds no token."""

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.logging.context import get_context
from app.core.logging.unified_logger import UnifiedLogger
from app.core.security import create_access_token
from app.middleware.error_handling import register_error_handlers
from app.middleware.logging_middleware import LoggingMiddleware
from tests.fixtures.auth import get_or_create_user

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

    @app.get("/busy")
    def busy() -> None:
        raise HTTPException(status_code=503, headers={"Retry-After": "7"})

    return TestClient(app, follow_redirects=False)


def _request_row(records: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    rows = [fields for message, fields in records if message.startswith("Request ")]
    assert len(rows) == 1, [message for message, _ in records]
    return rows[0]


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/ok", "/redirect", "/database", "/boom", "/refused"])
@pytest.mark.parametrize(
    "param",
    [
        "link_token",
        "token",
        "code",
        "state",
        "access_token",
        "refresh_token",
        "%74oken",
        "TOKEN",
        "token[]",
        "user%5Bpassword%5D",
        "api_key",
        "redirect=%2Freset-password%3Ftoken",
        "redirect=%252Freset-password%253Fa%253D1%2526token",
        "return_to=code",
    ],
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
    row = _request_row(records)
    assert row["query_params"]["search"] == "PKD1"
    assert "search=PKD1" in row["url"]
    assert "[REDACTED]" in row["url"]


@pytest.mark.unit
@pytest.mark.parametrize(("path", "status"), [("/ok", 200), ("/refused", 403), ("/boom", 500)])
def test_every_request_leaves_one_complete_row(
    client: TestClient, records: list[tuple[str, dict[str, Any]]], path: str, status: int
) -> None:
    assert client.get(path, headers={"X-Probe": "1"}).status_code == status
    row = _request_row(records)
    assert row["status_code"] == status
    assert row["headers"]["x-probe"] == "1"
    assert row["client_info"]["ip_address"]
    assert row["processing_time_ms"] >= 0


@pytest.mark.unit
def test_http_errors_keep_their_headers(client: TestClient) -> None:
    resp = client.get("/busy")
    assert (resp.status_code, resp.headers["Retry-After"]) == (503, "7")
    assert client.get("/refused").status_code == 403  # an error without headers


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/ok?search=a%00b", "/nope%00/x?a%00=1", "/boom?x=%00"])
def test_a_nul_character_does_not_lose_the_row(
    client: TestClient,
    records: list[tuple[str, dict[str, Any]]],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """PostgreSQL refuses NUL in text and jsonb, so the whole log row was dropped."""
    from app.middleware import logging_middleware

    bound: dict[str, Any] = {}
    monkeypatch.setattr(logging_middleware, "bind_context", lambda **kw: bound.update(kw))
    client.get(path)
    message = next(m for m, _ in records if m.startswith("Request "))
    row = json.dumps({"message": message, **bound, **_request_row(records)}, default=str)
    stored = db_session.execute(text("SELECT CAST(:r AS jsonb)"), {"r": row}).scalar_one()
    assert stored["message"] == message


@pytest.mark.unit
async def test_a_cancelled_request_leaves_a_row(
    records: list[tuple[str, dict[str, Any]]],
) -> None:
    async def cancelled(_request: Request) -> Response:
        raise asyncio.CancelledError

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "server": ("test", 80),
            "path": "/slow",
            "query_string": b"",
            "headers": [],
        }
    )
    with pytest.raises(asyncio.CancelledError):
        await LoggingMiddleware(FastAPI()).dispatch(request, cancelled)
    assert [message for message, _ in records] == ["Request cancelled: GET /slow"]


@pytest.mark.integration
async def test_the_row_names_the_signed_in_user(
    async_client: AsyncClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = get_or_create_user(db_session, "log_user", "log_user@example.org", "Pw-Log-1!", "viewer")
    rows: list[tuple[str, int | None]] = []

    async def log(self: UnifiedLogger, level: str, message: str, **kwargs: Any) -> None:
        rows.append((message, get_context().get("user_id")))

    monkeypatch.setattr(UnifiedLogger, "log", log)
    bearer = {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}
    for path in ("/api/auth/me", "/api/auth/oauth/identities"):  # an async and a sync endpoint
        await async_client.get(path, headers=bearer)
        assert rows[-1] == (f"Request completed: GET {path}", user.id)
    await async_client.get("/api/auth/me")
    assert rows[-1] == ("Request completed: GET /api/auth/me", None)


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
