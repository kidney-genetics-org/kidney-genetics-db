"""Admin cache endpoints must do what they say, and say when they failed."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

import app.core.cache_service as cache_module
from app.core.dependencies import require_admin
from app.main import app
from app.services.network_analysis_service import network_service

BASE = "/api/admin/cache"


@pytest.fixture
async def admin(async_client):
    app.dependency_overrides[require_admin] = lambda: MagicMock(id=1, username="admin")
    return async_client


@pytest.fixture
def svc(test_engine, monkeypatch):
    monkeypatch.setattr(cache_module, "cache_service", None)
    return cache_module.get_cache_service(object())


@pytest.fixture
def ns() -> str:
    return f"admin-{uuid.uuid4().hex[:8]}"


def _break_database(svc, monkeypatch):
    def fail(*_args, **_kwargs):
        raise ConnectionError("database is down")

    monkeypatch.setattr(svc, "_execute", fail)


async def test_clear_all_empties_every_namespace_in_both_layers(admin, svc, ns):
    for namespace in ("annotations", "network_analysis", "http", ns):
        await svc.set("k", 1, namespace)
    response = await admin.delete(BASE)
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True and body["entries_cleared"] >= 4
    assert len(svc.memory_cache) == 0
    assert (await svc.get_stats())["db_entries"] == 0


async def test_monitoring_clear_all_also_clears_every_namespace(admin, svc, ns):
    await svc.set("k", 1, ns)
    response = await admin.post(f"{BASE}/monitoring/clear-all")
    assert response.json()["results"]["total_entries_cleared"] >= 1
    assert await svc.get("k", ns, default="gone") == "gone"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", ""),
        ("DELETE", "/annotations"),
        ("DELETE", "/annotations/k"),
        ("POST", "/cleanup"),
        ("POST", "/monitoring/clear-all"),
        ("GET", "/stats"),
        ("GET", "/stats/annotations"),
    ],
)
async def test_database_failure_is_reported(admin, svc, monkeypatch, method, path):
    _break_database(svc, monkeypatch)
    response = await admin.request(method, BASE + path)
    assert response.status_code == 500


async def test_health_reports_a_lost_database(admin, svc, monkeypatch):
    assert (await admin.get(f"{BASE}/health")).json()["database_connected"] is True
    _break_database(svc, monkeypatch)
    body = (await admin.get(f"{BASE}/health")).json()
    assert body["database_connected"] is False
    assert body["status"] == "critical"


async def test_clearing_one_namespace_keeps_the_others(admin, svc, ns):
    await svc.set("k", 1, ns)
    await svc.set("k", 2, f"{ns}-2")
    body = (await admin.delete(f"{BASE}/{ns}")).json()
    assert (body["success"], body["entries_cleared"], body["namespace"]) == (True, 1, ns)
    assert await svc.get("k", f"{ns}-2") == 2


async def test_deleting_a_key_tells_whether_it_existed(admin, svc, ns):
    await svc.set("k", 1, ns)
    first = (await admin.delete(f"{BASE}/{ns}/k")).json()
    second = (await admin.delete(f"{BASE}/{ns}/k")).json()
    assert (first["success"], first["entries_cleared"]) == (True, 1)
    assert (second["success"], second["entries_cleared"]) == (False, 0)
    assert "not found" in second["message"]


async def test_stats_report_real_sizes(admin, svc, ns):
    await svc.set("k", "x" * 5000, ns)
    body = (await admin.get(f"{BASE}/stats", params={"namespace": ns})).json()
    assert body["total_size_bytes"] >= 5000


async def test_dashboard_leaves_out_bookkeeping_rows(admin, svc, ns):
    await svc.clear()  # writes a version row
    await svc.set("k", 1, ns)
    dashboard = (await admin.get(f"{BASE}/monitoring/dashboard")).json()
    database = dashboard["database"]
    assert database["total_entries"] == database["entries_last_24h"] == 1
    assert [e["namespace"] for e in database["most_accessed"]] == [ns]
    assert [e["namespace"] for e in database["largest_entries"]] == [ns]


async def test_noop_warm_endpoint_is_gone(admin):
    response = await admin.post(f"{BASE}/warm", json={"sources": ["hgnc"]})
    assert response.status_code in (404, 405)


@pytest.mark.parametrize(
    ("checked_out", "status"), [(1, "healthy"), (15, "healthy"), (26, "warning"), (33, "critical")]
)
async def test_pool_health_is_measured_against_capacity(admin, checked_out, status):
    """15 pooled + 20 overflow connections; ``total`` only counts those opened so far."""
    opened = max(checked_out, 1)
    pool = {
        "size": 15,
        "checked_out": checked_out,
        "overflow": opened - 15,
        "total": opened,
        "stats": {
            "connections_checked_out": 100 + checked_out,
            "connections_checked_in": 100,
        },
    }
    with (
        patch("app.api.endpoints.cache.get_pool_status", return_value=pool),
        patch("app.api.endpoints.cache.engine", MagicMock(pool=MagicMock(_max_overflow=20))),
    ):
        body = (await admin.get(f"{BASE}/database/pool-health")).json()
    assert body["status"] == status
    assert body["potential_leak"] is False
    assert body["pool"]["capacity"] == 35


@pytest.mark.parametrize(
    ("method", "path", "cleared"),
    [
        ("DELETE", "", True),
        ("DELETE", "/network_analysis", True),
        ("POST", "/monitoring/clear-all", True),
        ("DELETE", "/annotations", False),
    ],
)
async def test_clearing_network_responses_also_drops_the_graphs_behind_them(
    admin, svc, monkeypatch, method, path, cleared
):
    graphs = {("graph",): object()}
    monkeypatch.setattr(network_service, "_graph_cache", graphs)
    assert (await admin.request(method, f"{BASE}{path}")).status_code == 200
    assert (not graphs) is cleared
