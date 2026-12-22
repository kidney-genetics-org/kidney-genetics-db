"""Rate limits on the real app with the limiter on (conftest turns it off for all other tests)."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from pydantic import SecretStr
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from app.api.deps import get_db
from app.core import rate_limit
from app.core.config import settings
from app.core.rate_limit import (
    LIMIT_ADMIN,
    LIMIT_ANONYMOUS,
    LIMIT_AUTHENTICATED,
    LIMIT_GENE_LIST,
    LIMIT_SERVICE,
    limiter,
)
from app.core.security import create_access_token
from app.main import app

TOKEN = "mcp-service-token-for-tests"


def _amount(limit: str) -> int:
    return int(limit.split("/")[0])


@pytest.fixture
def client(monkeypatch, disable_rate_limits, db_session):
    """The real app, limiter on, counting in a fresh memory store."""
    storage = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
    monkeypatch.setattr(limiter, "enabled", True)
    app.dependency_overrides[get_db] = lambda: db_session
    yield TestClient(app)
    app.dependency_overrides.clear()


def _statuses(client: TestClient, paths: list[str], **kwargs) -> list[int]:
    return [client.get(p, **kwargs).status_code for p in paths]


def test_undecorated_router_endpoint_is_limited_with_headers(client):
    limit = _amount(LIMIT_ANONYMOUS)
    first = client.get("/api/annotations/sources")
    assert first.status_code == 200
    assert first.headers["X-RateLimit-Limit"] == str(limit)
    assert first.headers["X-RateLimit-Remaining"] == str(limit - 1)

    assert set(_statuses(client, ["/api/annotations/sources"] * (limit - 1))) == {200}
    blocked = client.get("/api/annotations/sources")
    assert blocked.status_code == 429
    assert blocked.json() == {"error": "Rate limit exceeded: 60 per 1 minute"}
    assert 0 < int(blocked.headers["Retry-After"]) <= 61
    assert blocked.headers["X-RateLimit-Remaining"] == "0"

    # Per endpoint, not one bucket for the whole site: the rest of the page still loads
    assert client.get("/api/datasources/").status_code == 200
    # Per client: another address is not affected
    other = {"X-Real-IP": "203.0.113.7"}
    assert client.get("/api/annotations/sources", headers=other).status_code == 200


def test_walking_a_path_parameter_fills_one_bucket(client):
    limit = _amount(LIMIT_ANONYMOUS)
    statuses = _statuses(client, [f"/api/genes/NOGENE{i}" for i in range(limit + 5)])
    assert statuses == [404] * limit + [429] * 5


def test_walking_a_decorated_path_parameter_is_limited_too(client):
    limit = _amount(LIMIT_ANONYMOUS)
    paths = [f"/api/genes/NOGENE{i}/position-statistics" for i in range(limit + 2)]
    assert _statuses(client, paths) == [404] * limit + [429] * 2


def test_decorated_endpoint_counts_each_request_once(client):
    limit = _amount(LIMIT_GENE_LIST)
    first = client.get("/api/genes/")
    assert first.headers["X-RateLimit-Limit"] == str(limit)
    assert first.headers.get_list("X-RateLimit-Remaining") == [str(limit - 1)]
    assert _statuses(client, ["/api/genes/"] * limit) == [200] * (limit - 1) + [429]


@pytest.mark.parametrize(
    ("method", "path", "rejected"),
    [
        ("POST", "/api/network/build", 400),  # invalid body
        ("POST", "/api/annotations/pipeline/update", 401),  # not signed in
    ],
)
def test_requests_rejected_before_a_decorator_runs_are_limited(client, method, path, rejected):
    limit = _amount(LIMIT_ANONYMOUS)
    statuses = [client.request(method, path).status_code for _ in range(limit + 2)]
    assert statuses == [rejected] * limit + [429] * 2


@pytest.mark.parametrize(
    ("role", "limit"), [("public", LIMIT_AUTHENTICATED), ("admin", LIMIT_ADMIN)]
)
def test_signed_in_tiers(client, role, limit):
    token = create_access_token(f"rl-{uuid.uuid4().hex[:8]}", role=role)
    response = client.get("/api/annotations/sources", headers={"Authorization": f"Bearer {token}"})
    assert response.headers["X-RateLimit-Limit"] == str(_amount(limit))


def test_health_stays_exempt(client):
    responses = [client.get("/health") for _ in range(_amount(LIMIT_ANONYMOUS) + 5)]
    assert {r.status_code for r in responses} == {200}
    assert "X-RateLimit-Limit" not in responses[0].headers


def test_plain_docs_routes_are_limited(client):
    limit = _amount(LIMIT_ANONYMOUS)
    assert _statuses(client, ["/docs"] * (limit + 1)) == [200] * limit + [429]


def test_websocket_upgrade_is_not_rate_limited(client):
    """The app-level dependency also runs for the socket; it must not break the handshake."""
    try:
        with client.websocket_connect("/api/progress/ws") as ws:
            ws.close()
    except (WebSocketDisconnect, WebSocketDenialResponse):
        pass  # refused for want of a token is fine, a server error is not


def _endpoints(router_app: FastAPI) -> list[APIRoute]:
    """Every endpoint, however FastAPI nests included routers."""
    from fastapi import routing

    if hasattr(routing, "iter_route_contexts"):
        return [c for c in routing.iter_route_contexts(router_app.routes) if c.endpoint]
    return [r for r in router_app.routes if getattr(r, "endpoint", None)]


def test_every_http_endpoint_carries_the_default_limit():
    missing = []
    for route in _endpoints(app):
        dependant = getattr(route, "dependant", None)
        if dependant is None or not getattr(route, "methods", None):
            continue  # /docs and friends (covered above) and the WebSocket
        if rate_limit.enforce_default_limit not in [d.call for d in dependant.dependencies]:
            missing.append(route.path)
    assert missing == []
    assert len(_endpoints(app)) > 100


class TestMcpServiceToken:
    @pytest.fixture(autouse=True)
    def configured(self, monkeypatch):
        monkeypatch.setattr(settings, "MCP_SERVICE_TOKEN", SecretStr(TOKEN))

    def test_own_bucket_with_a_high_ceiling_for_default_and_decorated_limits(self, client):
        headers = {"X-KGDB-Service-Token": TOKEN}
        ceiling = str(_amount(LIMIT_SERVICE))
        assert _statuses(client, ["/api/genes/"] * 35, headers=headers) == [200] * 35
        for path in ("/api/genes/", "/api/annotations/sources"):
            response = client.get(path, headers=headers)
            assert response.headers["X-RateLimit-Limit"] == ceiling
        # It did not use up the anonymous bucket of the same address
        anonymous = client.get("/api/genes/")
        assert anonymous.headers["X-RateLimit-Remaining"] == str(_amount(LIMIT_GENE_LIST) - 1)

    @pytest.mark.parametrize("sent", ["wrong", "", TOKEN + "x", "tökén".encode("latin-1")])
    def test_wrong_token_gets_the_anonymous_limit(self, client, sent):
        response = client.get("/api/annotations/sources", headers={"X-KGDB-Service-Token": sent})
        assert response.headers["X-RateLimit-Limit"] == str(_amount(LIMIT_ANONYMOUS))

    @pytest.mark.parametrize("unset", [None, SecretStr(""), SecretStr("  ")])
    def test_unset_token_never_matches(self, client, monkeypatch, unset):
        monkeypatch.setattr(settings, "MCP_SERVICE_TOKEN", unset)
        response = client.get("/api/annotations/sources", headers={"X-KGDB-Service-Token": ""})
        assert response.headers["X-RateLimit-Limit"] == str(_amount(LIMIT_ANONYMOUS))

    def test_token_does_not_lift_the_login_limit(self, client):
        headers = {"X-KGDB-Service-Token": TOKEN}
        form = {"username": "nobody", "password": "wrong"}
        statuses = [
            client.post("/api/auth/login", data=form, headers=headers).status_code for _ in range(6)
        ]
        assert statuses[-1] == 429

    def test_token_is_gone_before_headers_are_logged(self, client, monkeypatch):
        from app.middleware import logging_middleware

        seen: list[dict[str, str]] = []
        original = logging_middleware.LoggingMiddleware._sanitize_headers

        def spy(self, headers):
            seen.append(headers)
            return original(self, headers)

        monkeypatch.setattr(logging_middleware.LoggingMiddleware, "_sanitize_headers", spy)
        client.get("/api/annotations/sources", headers={"X-KGDB-Service-Token": TOKEN})
        assert seen and all(TOKEN not in str(h) for h in seen)
