"""Admin log endpoints: message search, and SQL off the event loop."""

import asyncio
import uuid

import pytest
from sqlalchemy import insert

from app.api.endpoints import admin_logs
from app.core.dependencies import require_admin
from app.main import app
from app.models.system_logs import SystemLog


@pytest.fixture
def admin_client(async_client):
    app.dependency_overrides[require_admin] = lambda: None  # async_client clears the overrides
    return async_client


@pytest.fixture
def marker(db_session):
    marker = f"search-{uuid.uuid4().hex}"
    messages = ["Coverage 100% done", "coverage 100 done", "file_a\\b.txt", "fileXa.txt"]
    db_session.execute(
        insert(SystemLog.__table__),
        [{"level": "INFO", "logger": marker, "message": m} for m in messages],
    )
    db_session.flush()
    return marker


@pytest.mark.parametrize(
    ("search", "found"),
    [
        ("COVERAGE", {"Coverage 100% done", "coverage 100 done"}),
        ("100%", {"Coverage 100% done"}),
        ("file_a", {"file_a\\b.txt"}),
        ("a\\b", {"file_a\\b.txt"}),
        ("nothing like this", set()),
    ],
)
async def test_search_matches_the_message_literally(admin_client, marker, search, found):
    response = await admin_client.get(
        "/api/admin/logs/", params={"source": marker, "search": search}
    )
    assert response.status_code == 200
    body = response.json()
    assert {log["message"] for log in body["logs"]} == found
    assert body["pagination"]["total"] == len(found)


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_pages_of_equal_values_are_ordered_by_id(admin_client, db_session, marker, order):
    ids = [i for (i,) in db_session.query(SystemLog.id).filter_by(logger=marker).order_by("id")]
    # A changed row moves behind the others on disk, so ties do not come out in id order by chance
    db_session.query(SystemLog).filter_by(id=ids[0]).update({"message": "moved"})
    db_session.flush()
    listed = []
    for offset in range(len(ids)):
        params = {"source": marker, "sort_by": "level", "sort_order": order}
        response = await admin_client.get(
            "/api/admin/logs/", params={**params, "limit": 1, "offset": offset}
        )
        listed += [log["id"] for log in response.json()["logs"]]
    assert listed == (ids if order == "asc" else ids[::-1])


async def test_source_filter_is_literal_too(admin_client, marker):
    response = await admin_client.get("/api/admin/logs/", params={"source": f"{marker[:-1]}_"})
    assert response.json()["pagination"]["total"] == 0


@pytest.mark.parametrize("name", ["search", "source", "request_id", "level"])
async def test_nul_is_rejected(admin_client, name):
    response = await admin_client.get("/api/admin/logs/", params={name: "a\x00b"})
    assert response.status_code == 422


def test_log_queries_do_not_run_on_the_event_loop():
    """FastAPI runs plain functions in its threadpool and coroutines on the loop."""
    for route in admin_logs.router.routes:
        assert not asyncio.iscoroutinefunction(route.endpoint), route.path
