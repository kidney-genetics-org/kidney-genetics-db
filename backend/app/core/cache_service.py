"""
Modern cache service for the kidney genetics database.

This module provides a unified caching interface that combines:
- L1 (Memory): Fast in-memory LRU cache for hot data
- L2 (Database): PostgreSQL-backed persistent cache for sharing across instances
- Intelligent TTL management per data source
- Cache statistics and monitoring
"""

import asyncio
import hashlib
import inspect
import json
import threading
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar, cast

import cachetools  # type: ignore[import-untyped]
from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.datasource_config import get_source_cache_ttl
from app.core.logging import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

MISS: Any = object()
"""Pass as ``default`` to ``CacheService.get`` to tell a cached None from a miss."""

# Python objects parsed from JSON take three to five times the JSON's size (measured on Cytoscape
# graph and annotation shaped payloads); a plain string takes its own size.
_MEMORY_PER_JSON_BYTE = 5
_ENTRY_OVERHEAD_BYTES = 1024

# One row per cleared namespace. Its token changes on every clear, which tells other processes
# (ARQ worker, more web workers) to drop their memory copies.
VERSION_NAMESPACE = "_cache_versions"
_ALL_NAMESPACES = "*"
_VERSION_CHECK_SECONDS = 5.0

_NONE_MARKER = "cached_none"

_ANNOTATION_SOURCES = (
    "hgnc",
    "gnomad",
    "gtex",
    "hpo",
    "clinvar",
    "string_ppi",
    "descartes",
    "ensembl",
    "uniprot",
    "mpo_mgi",
    "mondo",
)


def _metadata_for(value: Any) -> dict[str, Any]:
    return {_NONE_MARKER: True} if value is None else {}


async def _call(func: Callable[[], Any]) -> Any:
    """Call a sync or async function."""
    value = func()
    return await value if inspect.isawaitable(value) else value


class CacheEntry:
    """Represents a cache entry with metadata."""

    def __init__(
        self,
        key: str,
        value: Any,
        namespace: str = "default",
        ttl: int | None = None,
        metadata: dict[str, Any] | None = None,
    ):
        self.key = key
        self.value = value
        self.namespace = namespace
        self.created_at = datetime.now(timezone.utc)
        self.ttl = ttl
        self.expires_at = self.created_at + timedelta(seconds=ttl) if ttl is not None else None
        self.last_accessed = self.created_at
        self.access_count = 1
        self.metadata = metadata or {}
        self.size = _ENTRY_OVERHEAD_BYTES  # estimated bytes in memory, see set_size

    def set_size(self, json_bytes: int) -> None:
        """Estimate the memory footprint from the serialized size (cheap, already computed)."""
        factor = 1 if isinstance(self.value, str | bytes) else _MEMORY_PER_JSON_BYTE
        self.size = _ENTRY_OVERHEAD_BYTES + factor * json_bytes

    def is_expired(self) -> bool:
        """Check if the cache entry has expired."""
        if self.expires_at is None:
            return False
        return datetime.now(timezone.utc) > self.expires_at

    def touch(self) -> None:
        """Update access statistics."""
        self.last_accessed = datetime.now(timezone.utc)
        self.access_count += 1


class _Flight:
    """A read, write or computation in progress.

    ``stale`` is set when an invalidation overtakes it: its value may predate the change that
    caused the invalidation, so it must not (re)enter the cache.
    """

    __slots__ = ("cache_key", "namespace", "outcome", "reading", "stale", "started")

    def __init__(self, cache_key: str, namespace: str, reading: bool):
        self.cache_key = cache_key
        self.namespace = namespace
        self.reading = reading  # copying a row from L2 to L1, which a newer write also overtakes
        self.stale = False
        self.started = time.monotonic()
        # Set by get_or_set: (value, error) for the callers waiting on the same key, or None
        # when the caller doing the work was cancelled and one of them must take over
        self.outcome: asyncio.Future[tuple[Any, Exception | None] | None] | None = None


class CacheStats:
    """Cache statistics container with thread-safe batched persistence tracking."""

    PERSIST_THRESHOLD = 100
    PERSIST_INTERVAL_SECONDS = 60

    def __init__(self) -> None:
        self.hits = 0
        self.misses = 0
        self.sets = 0
        self.deletes = 0
        self.errors = 0
        self.operations_since_persist = 0
        self._last_persist_time = time.monotonic()
        self._lock = threading.Lock()
        self._by_namespace: dict[str, Counter[str]] = {}

    def _count(self, what: str, namespace: str | None) -> None:
        if namespace is not None:
            self._by_namespace.setdefault(namespace, Counter())[what] += 1

    def record_hit(self, namespace: str | None = None) -> None:
        with self._lock:
            self.hits += 1
            self.operations_since_persist += 1
            self._count("hits", namespace)

    def record_miss(self, namespace: str | None = None) -> None:
        with self._lock:
            self.misses += 1
            self.operations_since_persist += 1
            self._count("misses", namespace)

    def record_set(self, namespace: str | None = None) -> None:
        with self._lock:
            self.sets += 1
            self.operations_since_persist += 1
            self._count("sets", namespace)

    def for_namespace(self, namespace: str) -> dict[str, Any]:
        """Hits, misses, sets and hit rate of one namespace (since process start)."""
        with self._lock:
            counts = Counter(self._by_namespace.get(namespace, Counter()))
        lookups = counts["hits"] + counts["misses"]
        return {
            "hits": counts["hits"],
            "misses": counts["misses"],
            "sets": counts["sets"],
            "hit_rate": counts["hits"] / lookups if lookups else 0.0,
        }

    def record_delete(self) -> None:
        with self._lock:
            self.deletes += 1
            self.operations_since_persist += 1

    def record_error(self) -> None:
        with self._lock:
            self.errors += 1
            self.operations_since_persist += 1

    def should_persist(self) -> bool:
        with self._lock:
            if self.operations_since_persist >= self.PERSIST_THRESHOLD:
                return True
            if time.monotonic() - self._last_persist_time >= self.PERSIST_INTERVAL_SECONDS:
                return True
            return False

    def mark_persisted(self) -> None:
        with self._lock:
            self.operations_since_persist = 0
            self._last_persist_time = time.monotonic()

    @property
    def hit_rate(self) -> float:
        """Calculate cache hit rate."""
        total = self.hits + self.misses
        return self.hits / total if total > 0 else 0.0

    def to_dict(self) -> dict[str, Any]:
        """Convert stats to dictionary."""
        return {
            "hits": self.hits,
            "misses": self.misses,
            "sets": self.sets,
            "deletes": self.deletes,
            "errors": self.errors,
            "hit_rate": self.hit_rate,
        }


class CacheService:
    """
    Unified cache service with multi-layer caching strategy.

    Features:
    - L1 (Memory): Fast LRU cache for hot data
    - L2 (Database): Persistent PostgreSQL storage
    - Intelligent TTL management per namespace
    - Cache statistics and monitoring
    - Graceful error handling and fallback
    """

    def __init__(self, db_session: Session | AsyncSession | None = None):
        self.db_session = db_session
        self.enabled = settings.CACHE_ENABLED

        # L1 Cache: In-memory LRU cache with thread-safe access
        self._memory_lock = threading.Lock()
        self._max_memory_bytes = settings.CACHE_MAX_MEMORY_MB * 1024 * 1024
        self.memory_cache: cachetools.LRUCache = cachetools.LRUCache(
            maxsize=self._max_memory_bytes, getsizeof=lambda entry: getattr(entry, "size", 1)
        )
        # Work in progress, and per key the get_or_set call others wait for (both under the lock)
        self._flights: set[_Flight] = set()
        self._computing: dict[str, _Flight] = {}
        # Last seen token per cleared namespace, see VERSION_NAMESPACE
        self._versions: dict[str, str] = {}
        self._versions_checked = float("-inf")
        self.last_cleanup: datetime | None = None

        # Cache statistics
        self.stats = CacheStats()

        # TTL mapping per namespace from datasource config
        self.namespace_ttls = {
            "hgnc": get_source_cache_ttl("HGNC"),
            "pubtator": get_source_cache_ttl("PubTator"),
            "gencc": get_source_cache_ttl("GenCC"),
            "panelapp": get_source_cache_ttl("PanelApp"),
            "hpo": get_source_cache_ttl("HPO"),
            "clingen": get_source_cache_ttl("ClinGen"),
            "annotations": 3600,  # General annotations cache (1 hour)
            "network_analysis": 3600,  # Network analysis cache (1 hour)
            "default": settings.CACHE_DEFAULT_TTL,
        }

        logger.sync_info("CacheService initialized", enabled=self.enabled)

    def _generate_cache_key(self, key: Any, namespace: str = "default") -> str:
        """Generate a unique cache key with type normalization."""
        # Normalize key to string
        if isinstance(key, str):
            normalized_key = key
        elif isinstance(key, int | float):
            normalized_key = str(key)
        elif isinstance(key, list | dict | tuple):
            # Serialize complex types to JSON for consistent hashing
            normalized_key = json.dumps(key, sort_keys=True, default=str)
        else:
            normalized_key = str(key)

        # Create a hash of the key for consistent length and safety
        key_hash = hashlib.sha256(f"{namespace}:{normalized_key}".encode()).hexdigest()
        return f"{namespace}:{key_hash}"

    def _get_ttl_for_namespace(self, namespace: str) -> int:
        """Get TTL for a specific namespace."""
        return self.namespace_ttls.get(namespace, self.namespace_ttls["default"])

    def _serialize_value(self, value: Any) -> str:
        """Serialize a value for storage with pandas DataFrame support."""
        try:
            # Handle pandas DataFrames
            try:
                import pandas as pd

                if isinstance(value, pd.DataFrame):
                    # Convert DataFrame to JSON-serializable dict
                    return json.dumps(
                        {
                            "_type": "dataframe",
                            "data": value.to_dict(orient="records"),
                            "columns": list(value.columns),
                            "index": list(value.index),
                        },
                        default=str,
                        ensure_ascii=False,
                    )
            except ImportError:
                # pandas not available, continue with regular serialization
                pass

            return json.dumps(value, default=str, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            logger.sync_error(
                "Error serializing value",
                error=str(e),
                value_type=str(type(value)),
                value_repr=repr(value)[:200] if value else "None",
            )
            raise

    def _deserialize_value(self, serialized: Any) -> Any:
        """Deserialize a value from storage with type safety and DataFrame support."""
        try:
            # Handle None
            if serialized is None:
                return None

            # If it's already a dict/list/bool/number, check for DataFrame format
            if isinstance(serialized, dict):
                if serialized.get("_type") == "dataframe":
                    # Reconstruct DataFrame
                    try:
                        import pandas as pd

                        columns = serialized.get("columns")
                        if columns is not None:
                            return pd.DataFrame(serialized["data"], columns=columns)
                        return pd.DataFrame(serialized["data"])
                    except ImportError:
                        # pandas not available, return as dict
                        return serialized
                return serialized

            if isinstance(serialized, list | bool | int | float):
                return serialized

            # Handle string serialization
            if isinstance(serialized, str):
                if serialized == "":
                    return ""

                data = json.loads(serialized)
                # Check if it's a serialized DataFrame
                if isinstance(data, dict) and data.get("_type") == "dataframe":
                    try:
                        import pandas as pd

                        columns = data.get("columns")
                        if columns is not None:
                            return pd.DataFrame(data["data"], columns=columns)
                        return pd.DataFrame(data["data"])
                    except ImportError:
                        # pandas not available, return as dict
                        return data
                return data

            # Handle bytes
            if isinstance(serialized, bytes | memoryview):
                return json.loads(bytes(serialized))

            # Handle other types — return as-is rather than risking json.loads failure
            logger.sync_warning(
                "Unexpected type for cache value, returning as-is",
                value_type=str(type(serialized)),
                serialized_preview=str(serialized)[:100],
            )
            return serialized

        except (TypeError, ValueError) as e:
            logger.sync_error(
                "Error deserializing value",
                error=str(e),
                serialized_preview=str(serialized)[:100] if serialized else repr(serialized),
            )
            # Return None instead of raising to allow graceful recovery
            return None

    @contextmanager
    def _track(self, cache_key: str, namespace: str, reading: bool = False) -> Iterator[_Flight]:
        """Register work in progress so that an invalidation can mark it stale."""
        flight = _Flight(cache_key, namespace, reading)
        with self._memory_lock:
            self._flights.add(flight)
        try:
            yield flight
        finally:
            with self._memory_lock:
                self._flights.discard(flight)

    def _get_from_memory(self, cache_key: str) -> Any:
        """Value from L1, or MISS."""
        with self._memory_lock:
            entry = self.memory_cache.get(cache_key)
            if entry is None:
                return MISS
            if entry.is_expired():
                del self.memory_cache[cache_key]
                return MISS
            entry.touch()
            return entry.value

    def _store_in_memory(
        self, cache_key: str, entry: CacheEntry, flight: _Flight, in_memory: bool = True
    ) -> None:
        """Replace the L1 entry unless ``flight`` is stale; evict down to the entry limit.

        With ``in_memory=False``, or for a too large entry, the old L1 entry is only removed.
        """
        with self._memory_lock:
            if flight.stale:
                return
            for other in self._flights:
                if other.reading and other.cache_key == cache_key and other is not flight:
                    other.stale = True
            self.memory_cache.pop(cache_key, None)
            # One entry may not push out most of the others; it is still served from L2
            if not in_memory or entry.size > self._max_memory_bytes // 4:
                return
            self.memory_cache[cache_key] = entry
            while len(self.memory_cache) > settings.CACHE_MAX_MEMORY_SIZE:
                self.memory_cache.popitem()

    def _drop_from_memory(
        self,
        namespace: str | None = None,
        cache_key: str | None = None,
        seconds_ago: float = 0.0,
    ) -> int:
        """Remove a key, a namespace or everything from L1 and mark matching work stale.

        ``seconds_ago``: age of the invalidation. Work started after it is up to date. An age,
        not a time, because the clocks of the database and of this process may differ.
        """
        with self._memory_lock:
            invalidated_at = time.monotonic() - seconds_ago
            for flight in self._flights:
                if (
                    flight.started <= invalidated_at
                    and (namespace is None or flight.namespace == namespace)
                    and (cache_key is None or flight.cache_key == cache_key)
                ):
                    flight.stale = True
            if cache_key is not None:
                return 0 if self.memory_cache.pop(cache_key, None) is None else 1
            keys = [k for k, v in self.memory_cache.items() if namespace in (None, v.namespace)]
            for key in keys:
                del self.memory_cache[key]
            return len(keys)

    async def _check_versions(self, force: bool = False) -> None:
        """Drop L1 namespaces that another process cleared; every few seconds unless forced."""
        if not self.db_session:
            return
        now = time.monotonic()
        if not force and now - self._versions_checked < _VERSION_CHECK_SECONDS:
            return
        self._versions_checked = now
        try:
            rows = await self._run(
                text(
                    "SELECT cache_key, data, "
                    "EXTRACT(EPOCH FROM clock_timestamp() - last_accessed)::float "
                    "FROM cache_entries WHERE namespace = :namespace"
                ),
                {"namespace": VERSION_NAMESPACE},
            )
            for namespace, token, age in rows:
                if self._versions.get(namespace) != token:
                    # Drop first: a thread that finds the token recorded relies on the drop
                    self._drop_from_memory(
                        None if namespace == _ALL_NAMESPACES else namespace, seconds_ago=age
                    )
                    self._versions[namespace] = token
        except Exception as e:
            logger.sync_debug("Could not check cache versions", error=str(e))

    async def _lookup(self, cache_key: str, namespace: str) -> Any:
        """Value from L1 or L2, or MISS."""
        value = self._get_from_memory(cache_key)
        if value is not MISS or not self.db_session:
            return value

        # L2 Cache: Check database (no lock held during I/O)
        with self._track(cache_key, namespace, reading=True) as flight:
            entry = await self._get_from_db(cache_key, namespace)
            if entry is None:
                return MISS
            self._store_in_memory(cache_key, entry, flight)
            return entry.value

    async def get(self, key: Any, namespace: str = "default", default: Any = None) -> Any:
        """
        Get a value from cache.

        Checks L1 (memory) first, then L2 (database). A cached None is returned as None, not as
        ``default``: pass ``default=MISS`` to tell the two apart.
        """
        if not self.enabled:
            return default

        cache_key = self._generate_cache_key(key, namespace)

        try:
            if cache_key in self.memory_cache:
                await self._check_versions()
            value = await self._lookup(cache_key, namespace)
            if value is not MISS:
                self.stats.record_hit(namespace)
                return value

            self.stats.record_miss(namespace)
            logger.sync_debug("Cache miss", namespace=namespace, key=str(key))
            return default

        except Exception as e:
            self.stats.record_error()
            logger.sync_error(
                "Error getting cache entry", namespace=namespace, key=str(key), error=str(e)
            )
            return default

    async def set(
        self,
        key: Any,
        value: Any,
        namespace: str = "default",
        ttl: int | None = None,
        in_memory: bool = True,
    ) -> bool:
        """
        Set a value in cache.

        Stores in both L1 (memory) and L2 (database); ``in_memory=False`` stores in L2 only.
        Returns False if the value was not cached, also because the key was invalidated meanwhile.
        """
        if not self.enabled:
            return False

        cache_key = self._generate_cache_key(key, namespace)
        with self._track(cache_key, namespace) as flight:
            return await self._store(flight, key, value, ttl, in_memory)

    async def _store(
        self, flight: _Flight, key: Any, value: Any, ttl: int | None, in_memory: bool = True
    ) -> bool:
        """Write a value to L2, then L1, unless an invalidation overtook ``flight``."""
        cache_key, namespace = flight.cache_key, flight.namespace
        if ttl is None:
            ttl = self._get_ttl_for_namespace(namespace)

        try:
            entry = CacheEntry(key, value, namespace, ttl, metadata=_metadata_for(value))
            # Large graphs take long to serialize: off the event loop
            serialized = await asyncio.to_thread(self._to_json, value)
            entry.set_size(len(serialized))

            if flight.stale:
                return False
            if self.db_session:
                await self._set_in_db(cache_key, entry, serialized)
                # Another process may have cleared the namespace since this value was computed
                await self._check_versions(force=True)
                if flight.stale:
                    # The row may have been written after the invalidation deleted the old one
                    await self._remove(cache_key)
                    return False
            self._store_in_memory(cache_key, entry, flight, in_memory or not self.db_session)

            self.stats.record_set(namespace)
            logger.sync_debug("Cache set", namespace=namespace, key=str(key), ttl=ttl)
            return True

        except Exception as e:
            self.stats.record_error()
            logger.sync_error(
                "Error setting cache entry",
                namespace=namespace,
                key=str(key),
                error=str(e),
                error_type=type(e).__name__,
                value_type=type(value).__name__,
            )
            return False

    async def _remove(self, cache_key: str) -> bool:
        """Delete one entry from both layers; True if it existed. Raises if L2 fails."""
        # Before and after the L2 delete: a read in between may copy the old row back into L1
        in_memory = self._drop_from_memory(cache_key=cache_key)
        try:
            in_db = await self._delete_from_db(cache_key) if self.db_session else 0
        finally:
            self._drop_from_memory(cache_key=cache_key)
        return bool(in_memory or in_db)

    async def remove(self, key: Any, namespace: str = "default") -> bool:
        """Delete a value; True if it was cached. Unlike ``delete``, raises if L2 fails."""
        existed = await self._remove(self._generate_cache_key(key, namespace))
        if existed:
            self.stats.record_delete()
        return existed

    async def delete(self, key: Any, namespace: str = "default") -> bool:
        """Delete a value from cache. True unless it failed, also when nothing was cached."""
        if not self.enabled:
            return False

        try:
            await self._remove(self._generate_cache_key(key, namespace))
            self.stats.record_delete()
            logger.sync_debug("Cache delete", namespace=namespace, key=str(key))
            return True

        except Exception as e:
            self.stats.record_error()
            logger.sync_error(
                "Error deleting cache entry", namespace=namespace, key=str(key), error=str(e)
            )
            return False

    async def get_or_set(
        self,
        key: Any,
        fetch_func: Callable[[], Any],
        namespace: str = "default",
        ttl: int | None = None,
    ) -> Any:
        """
        Get value from cache or fetch and cache it (cache-aside).

        Concurrent calls for one key share a single fetch: its result, or its exception. If the
        fetching caller is cancelled, a waiting caller fetches instead. None is cached like any
        other value; exceptions are not. A value fetched while its key was being invalidated is
        returned but not cached.
        """
        if not self.enabled:
            return await _call(fetch_func)

        cache_key = self._generate_cache_key(key, namespace)
        loop = asyncio.get_running_loop()

        while True:
            if cache_key in self.memory_cache:
                await self._check_versions()
            # No await from here until this call is registered as the one doing the work
            value = self._get_from_memory(cache_key)
            if value is not MISS:
                self.stats.record_hit(namespace)
                return value

            with self._memory_lock:
                running = self._computing.get(cache_key)
            if (
                running is None
                or running.stale  # started before an invalidation: fetch afresh
                or running.outcome is None
                or running.outcome.get_loop() is not loop  # futures do not cross event loops
            ):
                return await self._compute(cache_key, key, fetch_func, namespace, ttl)

            # shield: cancelling one waiting caller must not cancel the shared future
            outcome = await asyncio.shield(running.outcome)
            if outcome is None:
                continue
            value, error = outcome
            if error is not None:
                raise error
            self.stats.record_hit(namespace)
            return value

    async def _compute(
        self,
        cache_key: str,
        key: Any,
        fetch_func: Callable[[], Any],
        namespace: str,
        ttl: int | None,
    ) -> Any:
        """Look in L2, else fetch and store, while other callers wait for the outcome."""
        with self._track(cache_key, namespace) as flight:
            flight.outcome = asyncio.get_running_loop().create_future()
            with self._memory_lock:
                self._computing[cache_key] = flight
            try:
                value = await self.get(key, namespace, default=MISS)
                fetched = value is MISS
                if fetched:
                    value = await _call(fetch_func)
                flight.outcome.set_result((value, None))
                if fetched:
                    await self._store(flight, key, value, ttl)
                return value
            except Exception as e:
                flight.outcome.set_result((None, e))
                raise
            finally:
                with self._memory_lock:
                    if self._computing.get(cache_key) is flight:
                        del self._computing[cache_key]
                if not flight.outcome.done():  # cancelled
                    flight.outcome.set_result(None)

    async def clear(self, namespace: str | None = None) -> dict[str, int]:
        """Clear a namespace, or every namespace, in both layers. Raises if L2 fails.

        Returns the entries removed per layer; most entries are in both.
        """
        return await asyncio.to_thread(self._clear, namespace)

    def _clear(self, namespace: str | None) -> dict[str, int]:
        # Before and after the L2 delete: a read in between may copy old rows back into L1
        in_memory = self._drop_from_memory(namespace)
        try:
            in_db = self._clear_from_db(namespace) if self.db_session else 0
        finally:
            in_memory += self._drop_from_memory(namespace)
        return {"memory_entries": in_memory, "db_entries": in_db}

    async def clear_namespace(self, namespace: str) -> int:
        """Clear all cache entries in a namespace; logs and returns 0 on failure."""
        return await asyncio.to_thread(self.clear_namespace_sync, namespace)

    def clear_namespace_sync(self, namespace: str) -> int:
        """Synchronous version of clear_namespace for thread pool execution."""
        if not self.enabled:
            return 0

        try:
            count = sum(self._clear(namespace).values())
            logger.sync_info("Cleared namespace", namespace=namespace, count=count)
            return count

        except Exception as e:
            self.stats.record_error()
            logger.sync_error("Error clearing namespace", namespace=namespace, error=str(e))
            return 0

    async def cleanup_expired(self) -> int:
        """Remove expired entries from both layers; logs and returns 0 on failure."""
        try:
            return await self.remove_expired()
        except Exception as e:
            self.stats.record_error()
            logger.sync_error("Error cleaning up expired entries", error=str(e))
            return 0

    async def remove_expired(self) -> int:
        """``cleanup_expired`` that raises if L2 fails. Cheap: expires_at is indexed."""
        with self._memory_lock:
            expired_keys = [k for k, v in self.memory_cache.items() if v.is_expired()]
            for key in expired_keys:
                del self.memory_cache[key]
        count = len(expired_keys)

        if self.db_session:
            count += await self._run(
                text(
                    "DELETE FROM cache_entries WHERE expires_at IS NOT NULL AND expires_at <= NOW()"
                )
            )

        self.last_cleanup = datetime.now(timezone.utc)
        if count > 0:
            logger.sync_info("Cleaned up expired cache entries", count=count)
        return count

    async def get_stats(self, namespace: str | None = None) -> dict[str, Any]:
        """Statistics for the whole cache, or for one namespace.

        Sizes are bytes: ``memory_size`` is estimated, ``db_size`` is the serialized size.
        """
        with self._memory_lock:
            entries = [v for v in self.memory_cache.values() if namespace in (None, v.namespace)]
            stats = self.stats.to_dict()
        stats["memory_entries"] = len(entries)
        stats["memory_size"] = sum(e.size for e in entries)
        if namespace:
            stats.update(self.stats.for_namespace(namespace))
            stats["namespace"] = await self._get_namespace_stats(namespace)

        stats["db_entries"], stats["db_size"] = await self._get_db_totals(namespace)
        stats["total_size"] = stats["memory_size"] + stats["db_size"]
        return stats

    # Database operations
    #
    # Persistent I/O always runs on a short-lived session owned by the cache, never on
    # the caller's session (#293): the singleton is shared across requests, tasks and
    # threads, so using a caller session could commit/roll back another operation's
    # transaction. ``self.db_session`` only marks that the L2 layer is enabled.

    def _execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        """Run one statement in its own committed transaction; rows for SELECT, else rowcount."""
        from app.core.database import SessionLocal

        with SessionLocal() as session:
            result = cast(CursorResult[Any], session.execute(query, params or {}))
            out = result.fetchall() if result.returns_rows else result.rowcount
            session.commit()
            return out

    async def _run(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        """``_execute`` in a worker thread so the event loop never blocks on the DB."""
        return await asyncio.to_thread(self._execute, query, params)

    async def _get_from_db(self, cache_key: str, namespace: str) -> CacheEntry | None:
        """Entry from database cache with its absolute expiry, or None on a miss."""
        try:
            # One statement reads the entry and records the access
            rows = await self._run(
                text(
                    """
                UPDATE cache_entries
                SET last_accessed = NOW(), access_count = access_count + 1
                WHERE cache_key = :cache_key
                AND (expires_at IS NULL OR expires_at > NOW())
                RETURNING data, expires_at, data_size, metadata
            """
                ),
                {"cache_key": cache_key},
            )
            if not rows:
                return None
            row = rows[0]

            if row.data is None:
                # Rows without the marker were written when a failed lookup also cached None
                if not (getattr(row, "metadata", None) or {}).get(_NONE_MARKER):
                    return None
                value = None
            elif isinstance(row.data, str):
                # PostgreSQL JSONB already decodes primitives (including str like "" or "foo")
                # into Python values. Still run dict/bytes values through _deserialize_value
                # so tagged payloads (e.g. DataFrames) are reconstructed.
                value = row.data
            else:
                value = self._deserialize_value(row.data)
                if value is None:
                    # Remove corrupted entry from database
                    logger.sync_warning("Removing corrupted cache entry", cache_key=cache_key)
                    await self._delete_from_db(cache_key)
                    return None

            # Keep the DB expiry (not a fresh namespace TTL)
            entry = CacheEntry(cache_key, value, namespace, metadata=_metadata_for(value))
            entry.expires_at = row.expires_at
            size = getattr(row, "data_size", None)
            entry.set_size(len(self._to_json(value)) if size is None else size)
            return entry

        except Exception as e:
            logger.sync_error("Database cache get error", error=str(e))
            return None

    def _to_json(self, value: Any) -> str:
        """Serialize a value for the JSONB column."""
        if hasattr(value, "to_dict") and hasattr(value, "columns"):  # pandas DataFrame
            return self._serialize_value(value)
        if hasattr(value, "model_dump"):  # Pydantic v2
            value = value.model_dump(mode="json")
        elif hasattr(value, "dict"):  # Pydantic v1
            value = value.dict()
        return json.dumps(value, default=str)

    async def _set_in_db(
        self, cache_key: str, entry: CacheEntry, serialized_json: str | None = None
    ) -> bool:
        """Set entry in database cache."""
        if not self.db_session:
            return False

        try:
            if serialized_json is None:
                serialized_json = self._to_json(entry.value)

            query = text(
                """
                INSERT INTO cache_entries
                (cache_key, namespace, data, expires_at, data_size, metadata)
                VALUES (:cache_key, :namespace, CAST(:data AS jsonb), :expires_at, :data_size, CAST(:metadata AS jsonb))
                ON CONFLICT (cache_key)
                DO UPDATE SET
                    data = EXCLUDED.data,
                    expires_at = EXCLUDED.expires_at,
                    last_accessed = NOW(),
                    access_count = cache_entries.access_count + 1,
                    data_size = EXCLUDED.data_size,
                    metadata = EXCLUDED.metadata
            """
            )

            await self._run(
                query,
                {
                    "cache_key": cache_key,
                    "namespace": entry.namespace,
                    "data": serialized_json,  # Pass as JSON string for JSONB casting
                    "expires_at": entry.expires_at,
                    "data_size": len(serialized_json),  # ASCII, so characters are bytes
                    "metadata": json.dumps(entry.metadata, default=str),
                },
            )
            return True

        except Exception as e:
            logger.sync_error(
                "Database cache set error",
                error=str(e),
                error_type=type(e).__name__,
                cache_key=cache_key,
                namespace=entry.namespace,
                value_type=type(entry.value).__name__,
                data_size=len(serialized_json) if serialized_json is not None else -1,
            )
            return False

    async def _delete_from_db(self, cache_key: str) -> int:
        """Delete entry from database cache; returns the number of rows."""
        return cast(
            int,
            await self._run(
                text("DELETE FROM cache_entries WHERE cache_key = :cache_key"),
                {"cache_key": cache_key},
            ),
        )

    def _clear_from_db(self, namespace: str | None) -> int:
        """Delete a namespace (or all) from database cache; returns the number of rows."""
        # Before the delete: a process writing an outdated row either sees this and removes the
        # row itself, or wrote it early enough to be deleted here
        self._announce_clear(namespace)
        count = 0
        chunk_size = 1000
        # Delete in small chunks to prevent long locks
        query = text(
            """
            DELETE FROM cache_entries
            WHERE id IN (
                SELECT id FROM cache_entries
                WHERE namespace <> :versions
                AND (CAST(:namespace AS text) IS NULL OR namespace = :namespace)
                LIMIT :chunk_size
            )
        """
        )
        params = {
            "versions": VERSION_NAMESPACE,
            "namespace": namespace,
            "chunk_size": chunk_size,
        }
        while deleted := self._execute(query, params):
            count += deleted
            if deleted < chunk_size:
                break
            # Small delay between chunks
            time.sleep(0.01)

        # Again: another process may have copied an old row to its memory before the delete
        self._announce_clear(namespace)
        return count

    def announce_clear(self) -> None:
        """Have the other processes forget everything, after the database was replaced."""
        try:
            self._announce_clear(None)
        except Exception as e:
            logger.sync_error("Could not tell other processes to clear their cache", error=str(e))

    def _announce_clear(self, namespace: str | None) -> None:
        """Tell the other processes; this one drops its memory copies itself."""
        version_key, token = namespace or _ALL_NAMESPACES, uuid.uuid4().hex
        self._execute(
            text(
                """
                INSERT INTO cache_entries (cache_key, namespace, data, data_size)
                VALUES (:key, :versions, CAST(:token AS jsonb), 0)
                ON CONFLICT (cache_key) DO UPDATE SET data = EXCLUDED.data, last_accessed = NOW()
            """
            ),
            {"key": version_key, "versions": VERSION_NAMESPACE, "token": json.dumps(token)},
        )
        self._versions[version_key] = token

    async def _get_db_totals(self, namespace: str | None = None) -> tuple[int, int]:
        """Number of entries and their serialized bytes in the database. Raises if L2 fails."""
        if not self.db_session:
            return 0, 0
        rows = await self._run(
            text(
                """
                SELECT COUNT(*), COALESCE(SUM(data_size), 0) FROM cache_entries
                WHERE namespace <> :versions
                AND (CAST(:namespace AS text) IS NULL OR namespace = :namespace)
            """
            ),
            {"versions": VERSION_NAMESPACE, "namespace": namespace},
        )
        return int(rows[0][0]), int(rows[0][1])

    async def _get_namespace_stats(self, namespace: str) -> dict[str, Any]:
        """Database statistics of one namespace. Raises if L2 fails."""
        if not self.db_session:
            return {}
        rows = await self._run(
            text("SELECT * FROM cache_stats WHERE namespace = :namespace"),
            {"namespace": namespace},
        )
        return dict(rows[0]._mapping) if rows else {}

    async def get_distinct_namespaces(self) -> list[str]:
        """Get all distinct cache namespaces from database."""
        if not self.db_session:
            logger.sync_debug("No database session available for namespaces query")
            return []

        try:
            rows = await self._run(
                text(
                    "SELECT DISTINCT namespace FROM cache_entries "
                    "WHERE namespace <> :versions ORDER BY namespace"
                ),
                {"versions": VERSION_NAMESPACE},
            )
            namespaces = [row[0] for row in rows]
            logger.sync_debug(
                "Found distinct namespaces", count=len(namespaces), namespaces=namespaces
            )
            return namespaces

        except Exception as e:
            logger.sync_error("Error fetching distinct namespaces", error=str(e))
            return []


# Global cache service instance
cache_service: CacheService | None = None


def get_cache_service(db_session: Session | AsyncSession | None = None) -> CacheService:
    """Get or create the global cache service instance."""
    global cache_service

    if cache_service is None:
        cache_service = CacheService(db_session)

    # Update db_session if provided and different
    if db_session and cache_service.db_session != db_session:
        cache_service.db_session = db_session

    return cache_service


# Convenience functions


async def cached(
    key: str,
    fetch_func: Callable[[], T] | Callable[[], Awaitable[T]],
    namespace: str = "default",
    ttl: int | None = None,
    db_session: Session | AsyncSession | None = None,
) -> T:
    """
    Decorator-style function for caching.

    Usage:
        result = await cached("my_key", lambda: expensive_operation(), "my_namespace")
    """
    cache = get_cache_service(db_session)
    return cast(T, await cache.get_or_set(key, fetch_func, namespace, ttl))


async def cache_get(
    key: str,
    namespace: str = "default",
    default: Any = None,
    db_session: Session | AsyncSession | None = None,
) -> Any:
    """Get a value from cache."""
    cache = get_cache_service(db_session)
    return await cache.get(key, namespace, default)


async def cache_set(
    key: str,
    value: Any,
    namespace: str = "default",
    ttl: int | None = None,
    db_session: Session | AsyncSession | None = None,
) -> bool:
    """Set a value in cache."""
    cache = get_cache_service(db_session)
    return await cache.set(key, value, namespace, ttl)


async def cache_delete(
    key: str, namespace: str = "default", db_session: Session | AsyncSession | None = None
) -> bool:
    """Delete a value from cache."""
    cache = get_cache_service(db_session)
    return await cache.delete(key, namespace)


# Annotation-specific helper methods for compatibility
async def get_annotation(
    gene_id: int, source: str | None = None, db_session: Session | AsyncSession | None = None
) -> dict[str, Any] | None:
    """Get cached annotation for a gene (compatibility method)."""
    cache = get_cache_service(db_session)
    key = f"{gene_id}:{source or 'all'}"
    result = await cache.get(key, namespace="annotations")
    if result is None:
        return None
    return cast(dict[str, Any], result)


async def set_annotation(
    gene_id: int,
    data: dict[str, Any],
    source: str | None = None,
    ttl: int = 3600,
    db_session: Session | AsyncSession | None = None,
) -> bool:
    """Cache annotation data for a gene (compatibility method)."""
    cache = get_cache_service(db_session)
    key = f"{gene_id}:{source or 'all'}"
    return await cache.set(key, data, namespace="annotations", ttl=ttl)


async def invalidate_gene(gene_id: int, db_session: Session | AsyncSession | None = None) -> int:
    """Invalidate all cached data for a specific gene."""
    cache = get_cache_service(db_session)
    count = 0

    keys_to_delete: list[tuple[str, str]] = [
        (f"{gene_id}:all", "annotations"),
        (f"summary:{gene_id}", "annotations"),
    ]
    for src in _ANNOTATION_SOURCES:
        keys_to_delete.append((f"{gene_id}:{src}", "annotations"))
        keys_to_delete.append((f"{gene_id}:{src}", src))

    for key, namespace in keys_to_delete:
        if await cache.delete(key, namespace):
            count += 1

    return count


async def get_summary(
    gene_id: int, db_session: Session | AsyncSession | None = None
) -> dict[str, Any] | None:
    """Get cached annotation summary."""
    cache = get_cache_service(db_session)
    result = await cache.get(f"summary:{gene_id}", namespace="annotations")
    if result is None:
        return None
    return cast(dict[str, Any], result)


async def set_summary(
    gene_id: int,
    data: dict[str, Any],
    ttl: int = 7200,
    db_session: Session | AsyncSession | None = None,
) -> bool:
    """Cache annotation summary."""
    cache = get_cache_service(db_session)
    return await cache.set(f"summary:{gene_id}", data, namespace="annotations", ttl=ttl)


async def clear_all_annotations(db_session: Session | AsyncSession | None = None) -> int:
    """Clear all annotation cache entries."""
    cache = get_cache_service(db_session)
    return await cache.clear_namespace("annotations")
