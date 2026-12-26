"""Cache service: invalidation races, shared computations, cached None and the memory bound."""

import asyncio
import json
import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

import app.core.cache_service as cache_module
from app.api.endpoints import genes
from app.core.cache_decorator import cache as cache_decorator
from app.core.cache_service import MISS, CacheService
from app.core.config import settings
from app.db import safe_sql


@pytest.fixture
def ns() -> str:
    return f"consistency-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def svc(test_engine) -> CacheService:
    return CacheService(object())  # any non-None marks L2 enabled


def _other_process() -> CacheService:
    return CacheService(object())


class _Pause:
    """Stops one L2 statement in its worker thread, before or after it ran."""

    def __init__(self, svc: CacheService, monkeypatch, needle: str, after: bool) -> None:
        self.reached = threading.Event()
        self.go_on = threading.Event()
        execute = svc._execute

        def paused(query, params=None):
            match = needle in str(query) and not self.reached.is_set()
            if match and not after:
                self._wait()
            result = execute(query, params)
            if match and after:
                self._wait()
            return result

        monkeypatch.setattr(svc, "_execute", paused)

    def _wait(self) -> None:
        self.reached.set()
        assert self.go_on.wait(5)

    async def until_reached(self) -> None:
        assert await asyncio.to_thread(self.reached.wait, 5)


# ── Invalidation races ────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", ["delete", "namespace", "everything"])
async def test_read_in_flight_does_not_bring_back_an_invalidated_value(svc, ns, monkeypatch, how):
    await svc.set("k", "old", ns)
    svc.memory_cache.clear()
    pause = _Pause(svc, monkeypatch, "SET last_accessed", after=True)

    reader = asyncio.create_task(svc.get("k", ns))
    await pause.until_reached()  # the old row is read but not yet in L1
    if how == "delete":
        await svc.delete("k", ns)
    elif how == "namespace":
        await svc.clear_namespace(ns)
    else:
        await svc.clear()
    pause.go_on.set()
    await reader

    assert await svc.get("k", ns, default="gone") == "gone"


@pytest.mark.parametrize("after_write", [False, True])
async def test_set_in_flight_does_not_survive_an_invalidation(svc, ns, monkeypatch, after_write):
    pause = _Pause(svc, monkeypatch, "INSERT INTO cache_entries", after=after_write)
    writer = asyncio.create_task(svc.set("k", "old", ns))
    await pause.until_reached()
    # The clear also INSERTs its version row; only the first INSERT is paused
    await svc.clear_namespace(ns)
    pause.go_on.set()

    assert await writer is False
    assert await svc.get("k", ns, default="gone") == "gone"
    assert await _other_process().get("k", ns, default="gone") == "gone"


@pytest.mark.parametrize("how", ["delete", "namespace"])
async def test_read_during_an_invalidation_leaves_nothing_in_memory(svc, ns, monkeypatch, how):
    """It starts after the first memory drop and still finds the row: the second drop's job."""
    await svc.set("k", "old", ns)
    pause = _Pause(svc, monkeypatch, "DELETE FROM cache_entries", after=False)
    clearing = svc.delete("k", ns) if how == "delete" else svc.clear_namespace(ns)
    task = asyncio.create_task(clearing)
    await pause.until_reached()
    assert await svc.get("k", ns) == "old"
    pause.go_on.set()
    await task
    assert await svc.get("k", ns, default="gone") == "gone"


@pytest.mark.parametrize("finish_when", ["cleared", "before the delete", "after the delete"])
async def test_value_computed_while_another_process_clears_is_not_cached(
    svc, ns, monkeypatch, finish_when
):
    other = _other_process()
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_old() -> str:
        started.set()
        await finish.wait()
        return "old"

    computing = asyncio.create_task(svc.get_or_set("k", slow_old, ns))
    await started.wait()
    if finish_when == "cleared":
        await other.clear_namespace(ns)
        finish.set()
        assert await computing == "old"
    else:
        after = finish_when == "after the delete"
        pause = _Pause(other, monkeypatch, "DELETE FROM cache_entries", after=after)
        clearing = asyncio.create_task(other.clear_namespace(ns))
        await pause.until_reached()
        finish.set()
        assert await computing == "old"
        pause.go_on.set()
        await clearing
    for service in (svc, _other_process()):
        assert await service.get("k", ns, default="gone") == "gone"


async def test_an_earlier_clear_does_not_discard_new_values(svc, ns, test_engine):
    await svc.set("k", "old", ns)
    await svc.clear_namespace(ns)
    with test_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE cache_entries SET last_accessed = NOW() - interval '1 minute' "
                "WHERE cache_key = :ns"
            ),
            {"ns": ns},
        )
    fresh = _other_process()  # has not seen the clear yet
    assert await fresh.set("k", "new", ns) is True
    assert await _other_process().get("k", ns) == "new"


async def test_value_computed_before_an_invalidation_is_returned_but_not_cached(svc, ns):
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_old() -> str:
        started.set()
        await finish.wait()
        return "old"

    first = asyncio.create_task(svc.get_or_set("k", slow_old, ns))
    await started.wait()
    await svc.clear_namespace(ns)
    # A caller arriving after the invalidation must not be given the outdated computation
    assert await svc.get_or_set("k", lambda: "new", ns) == "new"
    finish.set()
    assert await first == "old"
    assert await svc.get("k", ns) == "new"


async def test_older_read_does_not_overwrite_a_newer_write_in_memory(svc, ns, monkeypatch):
    await svc.set("k", "old", ns)
    svc.memory_cache.clear()
    pause = _Pause(svc, monkeypatch, "SET last_accessed", after=True)
    reader = asyncio.create_task(svc.get("k", ns))
    await pause.until_reached()
    await svc.set("k", "new", ns)
    pause.go_on.set()
    await reader
    assert await svc.get("k", ns) == "new"


async def test_clearing_reaches_the_memory_of_other_processes(svc, ns, monkeypatch):
    monkeypatch.setattr(cache_module, "_VERSION_CHECK_SECONDS", 0)
    other = _other_process()
    await svc.set("k", "old", ns)
    await svc.set("k", "kept", f"{ns}-2")
    assert await other.get("k", ns) == "old"
    assert await other.get("k", f"{ns}-2") == "kept"

    svc.clear_namespace_sync(ns)
    assert await other.get("k", ns, default="gone") == "gone"
    assert await other.get("k", f"{ns}-2") == "kept"
    assert ns not in await svc.get_distinct_namespaces()  # the marker row stays internal
    assert "_cache_versions" not in await svc.get_distinct_namespaces()


# ── One computation per key ───────────────────────────────────────────────────


async def test_concurrent_callers_share_one_computation(svc, ns):
    calls = 0

    async def compute() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return calls

    assert await asyncio.gather(*(svc.get_or_set("k", compute, ns) for _ in range(20))) == [1] * 20
    assert await svc.get_or_set("other", compute, ns) == 2


async def test_decorated_function_runs_once_for_concurrent_calls(monkeypatch, ns):
    monkeypatch.setattr(cache_module, "cache_service", CacheService(None))
    calls: list[int] = []

    @cache_decorator(namespace=ns, ttl=60)
    async def endpoint(n: int) -> int | None:
        calls.append(n)
        await asyncio.sleep(0.02)
        return None if n == 0 else n

    assert await asyncio.gather(endpoint(1), endpoint(1), endpoint(2)) == [1, 1, 2]
    assert sorted(calls) == [1, 2]
    assert [await endpoint(0), await endpoint(0)] == [None, None]
    assert calls.count(0) == 1


async def test_exception_reaches_every_caller_and_is_not_cached(svc, ns):
    calls = 0

    async def fail() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        raise ValueError("source down")

    results = await asyncio.gather(
        *(svc.get_or_set("k", fail, ns) for _ in range(5)), return_exceptions=True
    )
    assert [str(r) for r in results] == ["source down"] * 5
    assert calls == 1
    assert await svc.get_or_set("k", lambda: "ok", ns) == "ok"


async def test_cancelling_the_computing_caller_lets_another_take_over(svc, ns):
    started = asyncio.Event()
    calls = 0

    async def compute() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(0.1)
        return "value"

    leader = asyncio.create_task(svc.get_or_set("k", compute, ns))
    await started.wait()
    followers = [asyncio.create_task(svc.get_or_set("k", compute, ns)) for _ in range(5)]
    await asyncio.sleep(0.02)
    leader.cancel()

    assert await asyncio.wait_for(asyncio.gather(*followers), 3) == ["value"] * 5
    assert leader.cancelled()
    assert calls == 2
    assert not svc._computing and not svc._flights


async def test_cancelling_a_waiting_caller_does_not_affect_the_others(svc, ns):
    started = asyncio.Event()

    async def compute() -> str:
        started.set()
        await asyncio.sleep(0.05)
        return "value"

    leader = asyncio.create_task(svc.get_or_set("k", compute, ns))
    await started.wait()
    waiting = [asyncio.create_task(svc.get_or_set("k", compute, ns)) for _ in range(2)]
    await asyncio.sleep(0.01)
    waiting[0].cancel()
    assert await leader == await waiting[1] == "value"


# ── None is a value ───────────────────────────────────────────────────────────


async def test_none_is_cached_and_distinct_from_a_miss(svc, ns):
    calls = 0

    def not_found() -> None:
        nonlocal calls
        calls += 1

    for _ in range(3):
        assert await svc.get_or_set("k", not_found, ns) is None
    assert calls == 1

    for service in (svc, _other_process()):  # L1, then L2
        assert await service.get("k", ns, default="miss") is None
        assert await service.get("absent", ns, default=MISS) is MISS


async def test_unmarked_null_rows_from_before_are_misses(svc, ns, test_engine):
    """Older versions also stored null when a lookup failed."""
    await svc.set("k", None, ns)
    with test_engine.begin() as conn:
        conn.execute(
            text("UPDATE cache_entries SET metadata = '{}' WHERE namespace = :ns"), {"ns": ns}
        )
    svc.memory_cache.clear()
    assert await svc.get_or_set("k", lambda: "found", ns) == "found"


# ── Memory bound ──────────────────────────────────────────────────────────────


async def test_memory_is_bounded_by_bytes(test_engine, ns, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_MAX_MEMORY_MB", 4)
    svc = CacheService(object())
    payload = {"rows": ["x" * 90] * 1000}  # ~100 KB of JSON, counted as ~500 KB
    json_bytes = len(json.dumps(payload))
    for i in range(20):
        assert await svc.set(f"k{i}", payload, ns)

    stats = await svc.get_stats(ns)
    assert 0 < stats["memory_entries"] < 10
    assert stats["memory_size"] <= 4 * 1024 * 1024
    assert (stats["db_entries"], stats["db_size"]) == (20, 20 * json_bytes)
    # Evicted entries still come from the database, and count again once promoted
    assert await svc.get("k0", ns) == payload
    assert (await svc.get_stats(ns))["memory_size"] <= 4 * 1024 * 1024


async def test_one_huge_entry_stays_out_of_memory(test_engine, ns, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_MAX_MEMORY_MB", 4)
    svc = CacheService(object())
    await svc.set("small", 1, ns)
    huge = {"rows": ["x" * 90] * 5000}
    assert await svc.set("huge", huge, ns)
    assert await svc.get("huge", ns) == huge  # from L2
    assert [v.key for v in svc.memory_cache.values()] == ["small"]


async def test_entry_count_limit_still_applies(ns, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_MAX_MEMORY_SIZE", 3)
    svc = CacheService(None)
    for i in range(5):
        await svc.set(str(i), i, ns)
    assert [await svc.get(str(i), ns) for i in range(5)] == [None, None, 2, 3, 4]


async def test_statistics_are_counted_per_namespace(svc, ns):
    await svc.set("k", 1, ns)
    await svc.get("k", ns)
    await svc.get("k", f"{ns}-other")
    mine, other = await svc.get_stats(ns), await svc.get_stats(f"{ns}-other")
    assert (mine["hits"], mine["misses"], mine["hit_rate"]) == (1, 0, 1.0)
    assert (other["hits"], other["misses"], other["hit_rate"]) == (0, 1, 0.0)
    assert (await svc.get_stats())["hit_rate"] == 0.5


async def test_cleanup_removes_expired_entries_from_both_layers(svc, ns, test_engine):
    await svc.set("old", 1, ns, ttl=-1)
    await svc.set("new", 2, ns)
    assert await svc.cleanup_expired() >= 2
    assert [v.value for v in svc.memory_cache.values()] == [2]
    assert (await svc.get_stats(ns))["db_entries"] == 1
    assert svc.last_cleanup is not None


async def test_new_scores_drop_cached_filter_counts_of_a_process_without_a_session(
    svc, test_engine, monkeypatch
):
    """The CLI and a fresh worker have used no cache yet; the web server shares the rows."""
    await svc.set("counts", {"n": 1}, genes.METADATA_CACHE_NAMESPACE)
    monkeypatch.setattr(cache_module, "cache_service", None)
    with Session(test_engine) as db:
        safe_sql.refresh_score_views(db, views=())
    assert await _other_process().get("counts", genes.METADATA_CACHE_NAMESPACE) is None
