"""Targeted regression tests for Group A audit fixes."""

import asyncio
import base64
import importlib.util
import inspect
import logging
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from starlette.requests import Request as StarletteRequest

from app.core.rate_limit import RateLimitMiddleware, ServiceTokenMiddleware
from app.middleware.logging_middleware import LoggingMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware


def _make_request(
    headers: dict[str, str] | None = None,
    client: tuple[str, int] = ("172.18.0.5", 4321),
    path: str = "/test",
    method: str = "GET",
) -> StarletteRequest:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return StarletteRequest(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": raw_headers,
            "client": client,
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )


# ---------------------------------------------------------------------------
# 1. cache.py & monitoring.py
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestCacheAndMonitoringFixes:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/admin/cache/stats",
            "/api/admin/cache/stats/hgnc",
            "/api/admin/cache/health",
            "/api/admin/cache/keys/hgnc",
            "/api/admin/cache/config",
            "/api/admin/cache/metrics/prometheus",
            "/api/admin/cache/monitoring/dashboard",
            "/api/admin/cache/monitoring/performance",
            "/api/admin/cache/monitoring/health",
            "/api/admin/cache/database/pool-health",
        ],
    )
    def test_cache_get_endpoints_require_admin_auth(self, path: str) -> None:
        from app.main import app

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(path)
        assert resp.status_code == 401, (
            f"Expected 401 for unauthenticated {path}, got {resp.status_code}"
        )

    @pytest.mark.asyncio
    async def test_pool_health_uses_checked_out_key(self) -> None:
        from app.api.endpoints.cache import get_database_pool_health

        fake_pool = {
            "size": 15,
            "checked_out": 3,
            "overflow": 0,
            "total": 15,
            "stats": {"connections_checked_out": 10, "connections_checked_in": 7},
        }
        with patch("app.api.endpoints.cache.get_pool_status", return_value=fake_pool):
            result = await get_database_pool_health()

        assert result["status"] == "healthy"
        assert result["pool"]["checked_out"] == 3

    def test_get_monitoring_service_is_not_global_singleton(self) -> None:
        from app.core.monitoring import get_monitoring_service

        db1, db2 = MagicMock(), MagicMock()
        with (
            patch("app.core.monitoring.get_cache_service", return_value=MagicMock()),
            patch("app.core.monitoring.get_cached_http_client", return_value=MagicMock()),
            patch("app.core.monitoring.CacheMonitoringService._initialize_clients"),
        ):
            svc1 = get_monitoring_service(db1)
            svc2 = get_monitoring_service(db2)

        assert svc1 is not svc2
        assert svc1.db_session is db1
        assert svc2.db_session is db2

    @pytest.mark.asyncio
    async def test_monitoring_database_stats_parameterizes_timestamps(self) -> None:
        from app.core.monitoring import CacheMonitoringService

        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = 5
        mock_result.fetchall.return_value = []
        mock_db.execute.return_value = mock_result

        with (
            patch("app.core.monitoring.get_cache_service", return_value=MagicMock()),
            patch("app.core.monitoring.get_cached_http_client", return_value=MagicMock()),
            patch("app.core.monitoring.CacheMonitoringService._initialize_clients"),
        ):
            svc = CacheMonitoringService(mock_db)

        stats = await svc._get_database_stats()
        assert stats["expired_entries"] == 5
        assert stats["entries_last_24h"] == 5

        executed = [(str(call.args[0]), call.args[1]) for call in mock_db.execute.call_args_list]
        expired_q = next((q, p) for q, p in executed if "expires_at" in q)
        recent_q = next((q, p) for q, p in executed if "created_at" in q)
        assert ":now" in expired_q[0] and isinstance(expired_q[1]["now"], datetime)
        assert ":since" in recent_q[0] and isinstance(recent_q[1]["since"], datetime)


# ---------------------------------------------------------------------------
# 2. Dead shadow tests & get_current_user_optional
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestDeadModulesAndOptionalAuth:
    def test_dead_modules_deleted_and_unmounted(self) -> None:
        from app.main import app

        backend_root = Path(__file__).resolve().parents[1]
        for rel in (
            "app/api/endpoints/shadow_tests.py",
            "app/core/shadow_testing.py",
            "app/core/feature_flags.py",
            "app/core/view_monitoring.py",
            "app/core/logging/health.py",
        ):
            assert not (backend_root / rel).exists(), f"{rel} should be deleted"

        paths = [getattr(r, "path", "") for r in app.routes]
        assert not any("shadow-tests" in p for p in paths)

    def test_get_current_user_optional_returns_none_without_token(self) -> None:
        from fastapi import Depends

        from app.api.endpoints.auth import get_current_user_optional, oauth2_scheme_optional

        assert oauth2_scheme_optional.auto_error is False

        mini = FastAPI()

        @mini.get("/opt")
        async def opt_route(user=Depends(get_current_user_optional)):
            return {"user": user}

        # Override DB dependency so no live DB is needed
        from app.core.database import get_db

        mini.dependency_overrides[get_db] = lambda: MagicMock()

        resp = TestClient(mini).get("/opt")
        assert resp.status_code == 200
        assert resp.json() == {"user": None}


# ---------------------------------------------------------------------------
# 4. Auth hardening (bcrypt >72B, refresh endpoint, thread offload)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestAuthHardeningFixes:
    def test_long_password_does_not_crash_bcrypt(self) -> None:
        from app.core.security import (
            get_password_hash,
            validate_password_strength,
            verify_password,
        )

        valid_hash = get_password_hash("StrongPass1!")
        overlong = "A" * 100
        overlong_utf8 = "Ä" * 40 + "a1!"  # > 72 UTF-8 bytes despite < 72 chars

        assert verify_password(overlong, valid_hash) is False
        assert verify_password(overlong_utf8, valid_hash) is False

        ok, errs = validate_password_strength(overlong + "a1!")
        assert ok is False
        assert any("72" in e for e in errs)

        ok_utf8, errs_utf8 = validate_password_strength(overlong_utf8)
        assert ok_utf8 is False
        assert any("72" in e for e in errs_utf8)

        with pytest.raises(ValueError, match="72"):
            get_password_hash(overlong)

    def test_refresh_endpoint_rate_limited_and_omits_refresh_token_from_body(self) -> None:
        from app.api.endpoints import auth
        from app.core.rate_limit import limiter

        assert "app.api.endpoints.auth.refresh_token" in limiter._route_limits
        params = inspect.signature(auth.refresh_token).parameters
        assert {"request", "response"} <= set(params)

        source = inspect.getsource(auth.refresh_token)
        assert '"refresh_token": token' not in source

    def test_auth_handlers_offload_bcrypt_to_thread(self) -> None:
        from app.api.endpoints import auth

        for fn in (auth.login, auth.reset_password, auth.change_password, auth.register_user):
            src = inspect.getsource(fn)
            assert "asyncio.to_thread" in src, (
                f"{fn.__name__} must offload bcrypt via asyncio.to_thread"
            )


# ---------------------------------------------------------------------------
# 5. /health endpoint
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestHealthEndpointFixes:
    def test_health_is_exempt_from_rate_limiter(self) -> None:
        from app.core.rate_limit import limiter
        from app.main import health_check  # noqa: F401

        assert "app.main.health_check" in limiter._exempt_routes

    def test_health_returns_503_without_leaking_exception_details(self) -> None:
        from app.main import app

        def boom() -> None:
            raise RuntimeError("secret-db-password-leak://internal:5432")

        with patch("app.main._check_db", side_effect=boom):
            resp = TestClient(app).get("/health")

        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unhealthy"
        assert body["database"] == "unhealthy"
        assert "secret-db-password-leak" not in resp.text

    def test_health_runs_db_probe_off_event_loop(self) -> None:
        from app.main import app

        probe_threads: list[int] = []
        main_thread = threading.get_ident()

        def spy_probe() -> None:
            probe_threads.append(threading.get_ident())

        with patch("app.main._check_db", side_effect=spy_probe):
            resp = TestClient(app).get("/health")

        assert resp.status_code == 200
        assert resp.json()["database"] == "healthy"
        assert probe_threads and probe_threads[0] != main_thread


# ---------------------------------------------------------------------------
# 6. CacheService & CachedHttpClient
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestCacheServiceAndHttpClientFixes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("falsy_value", [[], {}, 0, False, ""])
    async def test_l2_round_trip_preserves_falsy_values(self, falsy_value) -> None:
        from app.core.cache_service import CacheService

        svc = CacheService(db_session=object())
        expires = datetime.now(timezone.utc)
        row = SimpleNamespace(data=falsy_value, expires_at=expires)

        with patch.object(svc, "_run", new=AsyncMock(return_value=[row])):
            got = await svc.get("falsy_key", "ns", default="MISS")

        assert got == falsy_value
        assert type(got) is type(falsy_value)

    @pytest.mark.asyncio
    async def test_l2_reconstructs_dataframe_from_dict(self) -> None:
        from app.core.cache_service import CacheService

        svc = CacheService(db_session=object())
        df = pd.DataFrame({"gene": ["PKD1", "PKD2"], "score": [10, 20]})
        stored_dict = {
            "_type": "dataframe",
            "data": df.to_dict(orient="records"),
            "columns": list(df.columns),
            "index": list(df.index),
        }
        row = SimpleNamespace(data=stored_dict, expires_at=None)

        with patch.object(svc, "_run", new=AsyncMock(return_value=[row])):
            got = await svc.get("df_key", "ns")

        assert isinstance(got, pd.DataFrame)
        assert list(got["gene"]) == ["PKD1", "PKD2"]

    @pytest.mark.asyncio
    async def test_set_in_db_serializes_datetime_uuid_decimal_and_pydantic(self) -> None:
        from app.core.cache_service import CacheEntry, CacheService

        class SampleModel(BaseModel):
            id: uuid.UUID
            created_at: datetime
            score: Decimal

        svc = CacheService(db_session=object())
        captured: list[dict] = []

        async def fake_run(_query, params=None):
            captured.append(params or {})
            return 1

        with patch.object(svc, "_run", side_effect=fake_run):
            model = SampleModel(
                id=uuid.uuid4(),
                created_at=datetime.now(timezone.utc),
                score=Decimal("12.34"),
            )
            assert await svc._set_in_db("k1", CacheEntry("k1", model, "ns", 60)) is True
            raw_dict = {
                "ts": datetime.now(timezone.utc),
                "uid": uuid.uuid4(),
                "dec": Decimal("9.81"),
            }
            assert await svc._set_in_db("k2", CacheEntry("k2", raw_dict, "ns", 60)) is True

        assert len(captured) == 2
        assert "12.34" in captured[0]["data"]
        assert "9.81" in captured[1]["data"]

    @pytest.mark.asyncio
    async def test_invalidate_gene_deletes_concrete_keys(self) -> None:
        import app.core.cache_service as cache_mod

        svc = cache_mod.CacheService(db_session=None)
        with patch.object(cache_mod, "cache_service", svc):
            await cache_mod.set_annotation(42, {"a": 1}, source=None)
            await cache_mod.set_annotation(42, {"h": 2}, source="hgnc")
            await cache_mod.set_summary(42, {"s": 3})

            await cache_mod.invalidate_gene(42)

            assert await cache_mod.get_annotation(42, source=None) is None
            assert await cache_mod.get_annotation(42, source="hgnc") is None
            assert await cache_mod.get_summary(42) is None

    @pytest.mark.asyncio
    async def test_cached_http_client_download_file_bytes_l2_and_304(self) -> None:
        from app.core.cached_http_client import CachedHttpClient

        # Simulate a JSON-only cache store (like L2 JSONB)
        json_store: dict[tuple[str, str], object] = {}

        class JsonOnlyCache:
            def _get_ttl_for_namespace(self, _ns: str) -> int:
                return 3600

            async def get(self, key: str, namespace: str = "default", default=None):
                return json_store.get((namespace, key), default)

            async def set(self, key: str, value, namespace: str = "default", ttl=None) -> bool:
                # Enforce JSON round-trip like PostgreSQL JSONB
                import json

                json_store[(namespace, key)] = json.loads(json.dumps(value))
                return True

        client = CachedHttpClient(cache_service=JsonOnlyCache())  # type: ignore[arg-type]
        raw_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\xffbinary"

        resp_200 = httpx.Response(
            200,
            content=raw_bytes,
            headers={"etag": '"v1"', "content-type": "application/octet-stream"},
            request=httpx.Request("GET", "https://example.org/file.bin"),
        )
        resp_304 = httpx.Response(
            304,
            content=b"",
            request=httpx.Request("GET", "https://example.org/file.bin"),
        )

        with patch.object(
            client, "get", new=AsyncMock(side_effect=[resp_200, resp_304])
        ) as mock_get:
            first = await client.download_file("https://example.org/file.bin")
            assert first == raw_bytes
            stored = json_store[("files", "file:https://example.org/file.bin")]
            assert isinstance(stored, dict)
            assert stored["_type"] == "bytes"
            assert base64.b64decode(stored["b64"]) == raw_bytes

            second = await client.download_file("https://example.org/file.bin")
            assert second == raw_bytes
            assert mock_get.call_args_list[1].kwargs["headers"]["If-None-Match"] == '"v1"'

        await client.close()

    @pytest.mark.asyncio
    async def test_close_cached_http_client_resets_singleton(self) -> None:
        import app.core.cached_http_client as mod

        fake = MagicMock()
        fake.close = AsyncMock()
        with patch.object(mod, "_cached_http_client", fake):
            await mod.close_cached_http_client()
            fake.close.assert_awaited_once()
            assert mod._cached_http_client is None


# ---------------------------------------------------------------------------
# 7. system_logs, logging, client_log schema, maintenance, Alembic 0030
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestLoggingAndSystemLogsFixes:
    @pytest.mark.asyncio
    async def test_unified_logger_skips_db_when_level_disabled(self) -> None:
        from app.core.logging.unified_logger import UnifiedLogger

        ulog = UnifiedLogger("test.level.gate")
        ulog._console_logger.setLevel(logging.INFO)
        ulog._database_logger = MagicMock()
        ulog._database_logger.log = AsyncMock()

        await ulog.debug("noisy debug")
        ulog._database_logger.log.assert_not_awaited()

        await ulog.info("important info")
        ulog._database_logger.log.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_database_logger_serializes_non_json_extra_data(self) -> None:
        from app.core.logging.database_logger import DatabaseLogger

        session = MagicMock()
        factory = MagicMock(
            return_value=MagicMock(__enter__=lambda s: session, __exit__=lambda *a: None)
        )
        extra = {
            "when": datetime.now(timezone.utc),
            "uid": uuid.uuid4(),
            "amount": Decimal("4.50"),
        }

        db_logger = DatabaseLogger()
        with patch("app.core.database.SessionLocal", factory):
            await db_logger.log("INFO", "msg", "test", request_id="req-1", extra_data=extra)
            assert db_logger.flush(timeout=5)

        session.execute.assert_called_once()
        (params,) = session.execute.call_args.args[1]
        assert "4.50" in params["context"]

    def test_client_log_context_size_capped_at_16kb(self) -> None:
        from app.schemas.client_log import ClientLogCreate

        ok = ClientLogCreate(level="ERROR", message="boom", context={"k": "x" * 1000})
        assert ok.context is not None

        with pytest.raises(ValidationError, match="16384"):
            ClientLogCreate(level="ERROR", message="boom", context={"blob": "x" * 20_000})

    @pytest.mark.asyncio
    async def test_log_maintenance_cleanup_runs_off_event_loop(self) -> None:
        from app.core.logging.maintenance import LogMaintenance

        threads: list[int] = []
        main_thread = threading.get_ident()
        maint = LogMaintenance()

        def fake_sync():
            threads.append(threading.get_ident())
            return 0, datetime.now(timezone.utc)

        with patch.object(maint, "_cleanup_old_logs_sync", side_effect=fake_sync):
            res = await maint.cleanup_old_logs()

        assert res == {"logs_deleted": 0}
        assert threads and threads[0] != main_thread

    def test_system_logs_indexes_model_and_alembic_0030(self) -> None:
        from app.models.system_logs import SystemLog

        idx_names = {idx.name for idx in SystemLog.__table__.indexes}
        assert {
            "ix_system_logs_timestamp_desc",
            "ix_system_logs_level_timestamp_desc",
            "ix_system_logs_request_id",
        } <= idx_names

        mig_path = (
            Path(__file__).resolve().parents[1]
            / "alembic"
            / "versions"
            / "0030_system_logs_indexes.py"
        )
        assert mig_path.exists()
        spec = importlib.util.spec_from_file_location("mig_0030", mig_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.revision == "0030"
        assert mod.down_revision == "0029"


# ---------------------------------------------------------------------------
# 8. Middleware stack & ErrorHandlingMiddleware removal
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestMiddlewareStackFixes:
    def test_dead_error_handling_middleware_removed(self) -> None:
        from app.middleware import error_handling

        assert not hasattr(error_handling, "ErrorHandlingMiddleware")

    def test_middleware_order_cors_security_token_logging_rate_limit(self) -> None:
        from app.main import app

        classes = [m.cls for m in app.user_middleware]
        assert classes == [
            CORSMiddleware,
            SecurityHeadersMiddleware,
            ServiceTokenMiddleware,
            LoggingMiddleware,
            RateLimitMiddleware,
        ]


# ---------------------------------------------------------------------------
# 9. Rate limiting (tiered defaults, Redis close + redaction, get_client_ip)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestRateLimitFixes:
    def test_tiered_default_limits_and_limiter_check(self) -> None:
        from app.core.rate_limit import (
            LIMIT_ADMIN,
            LIMIT_ANONYMOUS,
            LIMIT_AUTHENTICATED,
            _default_limit_for_current_request,
            _get_default_limit,
            _get_rate_limit_key,
            _TieredLimiter,
        )

        assert _get_default_limit("admin:alice") == LIMIT_ADMIN
        assert _get_default_limit("user:bob") == LIMIT_AUTHENTICATED
        assert _get_default_limit("ip:1.2.3.4") == LIMIT_ANONYMOUS

        lim = _TieredLimiter(
            key_func=_get_rate_limit_key,
            storage_uri="memory://",
            default_limits=[_default_limit_for_current_request],
        )
        # Must not crash with "`request` object can't be None"
        lim._check_request_limit(_make_request(), None, in_middleware=True)

    def test_get_storage_uri_closes_client_and_redacts_credentials(self) -> None:
        from app.core import rate_limit

        assert (
            rate_limit._redact_redis_uri("redis://:supersecret@redis.internal:6379/1")
            == "redis://***@redis.internal:6379/1"
        )
        assert (
            rate_limit._redact_redis_uri("redis://localhost:6379/1") == "redis://localhost:6379/1"
        )

        fake_client = MagicMock()
        fake_redis_mod = MagicMock()
        fake_redis_mod.from_url.return_value = fake_client

        logged_uris: list[str] = []

        def capture_info(_msg, **kwargs):
            if "uri" in kwargs:
                logged_uris.append(kwargs["uri"])

        with (
            patch.object(
                rate_limit, "_build_redis_url", return_value="redis://user:topsecret@host:6379/1"
            ),
            patch.dict("sys.modules", {"redis": fake_redis_mod}),
            patch.object(rate_limit.logger, "sync_info", side_effect=capture_info),
        ):
            uri = rate_limit._get_storage_uri()

        assert uri == "redis://user:topsecret@host:6379/1"
        fake_client.close.assert_called_once()
        assert logged_uris == ["redis://***@host:6379/1"]


# ---------------------------------------------------------------------------
# 10. EventBus & WebSocket broadcast + progress trigger/resume
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestEventBusAndWebSocketFixes:
    @pytest.mark.asyncio
    async def test_event_bus_bounded_queue_drops_oldest_and_snapshots_subscribers(self) -> None:
        from app.core.events import EventBus

        bus = EventBus(maxsize=2)
        await bus.publish("evt", 1)
        await bus.publish("evt", 2)
        # Overflow must not block or raise; drops oldest (1) and enqueues (3)
        await bus.publish("evt", 3)

        items = [bus._queue.get_nowait(), bus._queue.get_nowait()]
        assert [data for _, data in items] == [2, 3]

        seen: list[str] = []

        def sub1(data: str) -> None:
            seen.append(f"s1:{data}")
            bus.unsubscribe("evt", sub1)

        def sub2(data: str) -> None:
            seen.append(f"s2:{data}")

        bus.subscribe("evt", sub1)
        bus.subscribe("evt", sub2)
        await bus.start()
        try:
            await bus.publish("evt", "ok")
            await asyncio.sleep(0.05)
        finally:
            await bus.stop()

        assert seen == ["s1:ok", "s2:ok"]

    @pytest.mark.asyncio
    async def test_websocket_broadcast_concurrent_timeout_disconnects_slow_socket(self) -> None:
        from app.api.endpoints.progress import ConnectionManager

        mgr = ConnectionManager()
        fast_ws = MagicMock()
        fast_ws.client_state.value = 1
        fast_ws.send_json = AsyncMock()

        slow_ws = MagicMock()
        slow_ws.client_state.value = 1

        async def hang(_msg):
            await asyncio.sleep(10)

        slow_ws.send_json = hang
        mgr.active_connections = [slow_ws, fast_ws]

        real_wait_for = asyncio.wait_for

        async def fast_timeout(coro, timeout):
            return await real_wait_for(coro, timeout=0.05)

        with patch("app.api.endpoints.progress.asyncio.wait_for", side_effect=fast_timeout):
            await mgr.broadcast({"type": "progress_update", "data": []})

        fast_ws.send_json.assert_awaited_once()
        assert fast_ws in mgr.active_connections
        assert slow_ws not in mgr.active_connections

    @pytest.mark.asyncio
    async def test_trigger_update_propagates_resource_conflict(self) -> None:
        from app.api.endpoints.progress import trigger_update
        from app.core.exceptions import ResourceConflictError
        from app.models.progress import SourceStatus

        fake_progress = SimpleNamespace(status=SourceStatus.idle)
        fake_db = MagicMock()
        fake_db.query.return_value.filter_by.return_value.first.return_value = fake_progress
        fake_user = SimpleNamespace(id=1, username="admin")

        with patch(
            "app.core.background_tasks.task_manager.run_source",
            new=AsyncMock(side_effect=ResourceConflictError("Data source", "already running")),
        ):
            with pytest.raises(ResourceConflictError):
                await trigger_update("HGNC", db=fake_db, current_user=fake_user)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 11. Pool hook, startup L2 pruning & shared get_client_ip
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestPoolHookPruneAndIpFixes:
    def test_invalidate_pool_hook_uses_console_pool_logger(self) -> None:
        from app.core import database

        with (
            patch.object(database._pool_logger, "warning") as pool_warn,
            patch.object(database.logger, "sync_warning") as unified_warn,
        ):
            database.increment_invalidate(None, None, RuntimeError("conn reset"))

        pool_warn.assert_called_once()
        unified_warn.assert_not_called()

    @pytest.mark.asyncio
    async def test_prune_expired_cache_deletes_only_expired_entries(self) -> None:
        from app.core.database_init import prune_expired_cache

        db = MagicMock()
        db.execute.return_value.rowcount = 4
        deleted = await prune_expired_cache(db)

        assert deleted == 4
        sql = str(db.execute.call_args.args[0])
        assert "DELETE FROM cache_entries" in sql
        assert "expires_at IS NOT NULL" in sql
        assert "expires_at <= NOW()" in sql
        db.commit.assert_called_once()

    def test_ip_extraction_ignores_spoofed_xff_across_modules(self) -> None:
        from app.core.logging.context import extract_context_from_request
        from app.core.rate_limit import get_client_ip

        spoofed_req = _make_request(
            headers={"X-Forwarded-For": "203.0.113.99"},
            client=("10.0.0.5", 1234),
        )
        proxied_req = _make_request(
            headers={"X-Forwarded-For": "203.0.113.99", "X-Real-IP": "198.51.100.7"},
            client=("10.0.0.5", 1234),
        )

        assert get_client_ip(spoofed_req) == "10.0.0.5"
        assert get_client_ip(proxied_req) == "198.51.100.7"

        assert extract_context_from_request(spoofed_req)["ip_address"] == "10.0.0.5"
        assert extract_context_from_request(proxied_req)["ip_address"] == "198.51.100.7"

        mw = LoggingMiddleware(app=MagicMock())
        assert mw._extract_client_info(spoofed_req)["ip_address"] == "10.0.0.5"
        assert mw._extract_client_info(proxied_req)["ip_address"] == "198.51.100.7"
