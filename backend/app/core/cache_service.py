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
import json
import threading
import time
from collections.abc import Awaitable, Callable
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

_MISS = object()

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

    def is_expired(self) -> bool:
        """Check if the cache entry has expired."""
        if self.expires_at is None:
            return False
        return datetime.now(timezone.utc) > self.expires_at

    def touch(self) -> None:
        """Update access statistics."""
        self.last_accessed = datetime.now(timezone.utc)
        self.access_count += 1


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
        self.total_size = 0
        self.memory_entries = 0
        self.db_entries = 0
        self.operations_since_persist = 0
        self._last_persist_time = time.monotonic()
        self._lock = threading.Lock()

    def record_hit(self) -> None:
        with self._lock:
            self.hits += 1
            self.operations_since_persist += 1

    def record_miss(self) -> None:
        with self._lock:
            self.misses += 1
            self.operations_since_persist += 1

    def record_set(self) -> None:
        with self._lock:
            self.sets += 1
            self.operations_since_persist += 1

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
            "total_size": self.total_size,
            "memory_entries": self.memory_entries,
            "db_entries": self.db_entries,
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
        self.memory_cache: cachetools.LRUCache = cachetools.LRUCache(
            maxsize=settings.CACHE_MAX_MEMORY_SIZE
        )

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

    async def get(self, key: Any, namespace: str = "default", default: Any = None) -> Any:
        """
        Get a value from cache.

        Checks L1 (memory) first, then L2 (database).
        """
        if not self.enabled:
            return default

        cache_key = self._generate_cache_key(key, namespace)

        try:
            # L1 Cache: Check memory first
            with self._memory_lock:
                if cache_key in self.memory_cache:
                    entry = self.memory_cache[cache_key]
                    if not entry.is_expired():
                        entry.touch()
                        self.stats.record_hit()
                        if settings.LOG_LEVEL == "DEBUG":
                            logger.sync_debug(
                                "Cache hit (memory)", namespace=namespace, key=str(key)
                            )
                        return entry.value
                    else:
                        # Remove expired entry
                        del self.memory_cache[cache_key]

            # L2 Cache: Check database (no lock held during I/O)
            if self.db_session:
                db_entry, expires_at = await self._get_from_db(cache_key)
                if db_entry is not _MISS:
                    # Store in memory cache, keeping the DB expiry (not a fresh namespace TTL)
                    memory_entry = CacheEntry(key, db_entry, namespace)
                    memory_entry.expires_at = expires_at
                    with self._memory_lock:
                        self.memory_cache[cache_key] = memory_entry

                    self.stats.record_hit()
                    if settings.LOG_LEVEL == "DEBUG":
                        logger.sync_debug("Cache hit (database)", namespace=namespace, key=str(key))
                    return db_entry

            # Cache miss
            self.stats.record_miss()
            logger.sync_debug("Cache miss", namespace=namespace, key=str(key))
            return default

        except Exception as e:
            self.stats.record_error()
            logger.sync_error(
                "Error getting cache entry", namespace=namespace, key=str(key), error=str(e)
            )
            return default

    async def set(
        self, key: Any, value: Any, namespace: str = "default", ttl: int | None = None
    ) -> bool:
        """
        Set a value in cache.

        Stores in both L1 (memory) and L2 (database).
        """
        if not self.enabled:
            return False

        cache_key = self._generate_cache_key(key, namespace)

        if ttl is None:
            ttl = self._get_ttl_for_namespace(namespace)

        try:
            # Create cache entry
            entry = CacheEntry(key, value, namespace, ttl)

            # L1 Cache: Store in memory
            with self._memory_lock:
                self.memory_cache[cache_key] = entry

            # L2 Cache: Store in database (no lock held during I/O)
            if self.db_session:
                await self._set_in_db(cache_key, entry)

            self.stats.record_set()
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
                traceback=str(e.__traceback__) if hasattr(e, "__traceback__") else "N/A",
            )
            return False

    async def delete(self, key: Any, namespace: str = "default") -> bool:
        """Delete a value from cache."""
        if not self.enabled:
            return False

        cache_key = self._generate_cache_key(key, namespace)

        try:
            # L1 Cache: Remove from memory
            with self._memory_lock:
                if cache_key in self.memory_cache:
                    del self.memory_cache[cache_key]

            # L2 Cache: Remove from database (no lock held during I/O)
            if self.db_session:
                await self._delete_from_db(cache_key)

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
        Get value from cache or fetch and cache it.

        This implements the cache-aside pattern.
        """
        # Try to get from cache first
        cached_value = await self.get(key, namespace)
        if cached_value is not None:
            return cached_value

        # Fetch the value
        try:
            if asyncio.iscoroutinefunction(fetch_func):
                value = await fetch_func()
            else:
                value = fetch_func()

            # Cache the fetched value
            await self.set(key, value, namespace, ttl)
            return value

        except Exception as e:
            logger.sync_error(
                "Error in fetch function", namespace=namespace, key=str(key), error=str(e)
            )
            raise

    async def clear_namespace(self, namespace: str) -> int:
        """Clear all cache entries in a namespace."""
        if not self.enabled:
            return 0

        try:
            count = 0

            # L1 Cache: Clear memory entries
            with self._memory_lock:
                keys_to_remove = [
                    k for k, v in self.memory_cache.items() if v.namespace == namespace
                ]
                for key in keys_to_remove:
                    del self.memory_cache[key]
                    count += 1

            # L2 Cache: Clear database entries (no lock held during I/O)
            if self.db_session:
                db_count = await self._clear_namespace_from_db(namespace)
                count += db_count

            logger.sync_info("Cleared entries from namespace", namespace=namespace, count=count)
            return count

        except Exception as e:
            self.stats.record_error()
            logger.sync_error("Error clearing namespace", namespace=namespace, error=str(e))
            return 0

    def clear_namespace_sync(self, namespace: str) -> int:
        """Synchronous version of clear_namespace for thread pool execution."""
        if not self.enabled:
            return 0

        try:
            count = 0

            # L1 Cache: Clear memory entries (fast)
            with self._memory_lock:
                keys_to_remove = [
                    k for k, v in self.memory_cache.items() if v.namespace == namespace
                ]
                for key in keys_to_remove:
                    del self.memory_cache[key]
                    count += 1

            # L2 Cache: Clear database entries in chunks
            if self.db_session:
                # Use chunked deletion to prevent long locks
                chunk_size = 1000
                while True:
                    # Delete in small chunks
                    query = text("""
                        DELETE FROM cache_entries
                        WHERE namespace = :namespace
                        AND id IN (
                            SELECT id FROM cache_entries
                            WHERE namespace = :namespace
                            LIMIT :chunk_size
                        )
                    """)

                    deleted = self._execute(
                        query, {"namespace": namespace, "chunk_size": chunk_size}
                    )
                    if deleted == 0:
                        break

                    count += deleted

                    # Small delay between chunks
                    time.sleep(0.01)

            logger.sync_info("Cleared namespace", namespace=namespace, count=count)
            return count

        except Exception as e:
            self.stats.record_error()
            logger.sync_error("Error clearing namespace", namespace=namespace, error=str(e))
            return 0

    async def cleanup_expired(self) -> int:
        """Remove expired entries from cache."""
        if not self.enabled:
            return 0

        try:
            count = 0

            # L1 Cache: Clean expired memory entries
            with self._memory_lock:
                expired_keys = [k for k, v in self.memory_cache.items() if v.is_expired()]
                for key in expired_keys:
                    del self.memory_cache[key]
                    count += 1

            # L2 Cache: Clean expired database entries (no lock held during I/O)
            if self.db_session:
                db_count = await self._cleanup_expired_from_db()
                count += db_count

            if count > 0:
                logger.sync_info("Cleaned up expired cache entries", count=count)
            return count

        except Exception as e:
            self.stats.record_error()
            logger.sync_error("Error cleaning up expired entries", error=str(e))
            return 0

    async def get_stats(self, namespace: str | None = None) -> dict[str, Any]:
        """Get cache statistics."""
        try:
            # Update current stats
            with self._memory_lock:
                self.stats.memory_entries = len(self.memory_cache)

            if self.db_session:
                self.stats.db_entries = await self._get_db_entry_count(namespace)

            stats = self.stats.to_dict()

            # Add namespace-specific stats if requested
            if namespace and self.db_session:
                namespace_stats = await self._get_namespace_stats(namespace)
                stats["namespace"] = namespace_stats

            return stats

        except Exception as e:
            logger.sync_error("Error getting cache stats", error=str(e))
            return {"error": str(e)}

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

    async def _get_from_db(self, cache_key: str) -> tuple[Any, datetime | None]:
        """Get (value, absolute expires_at) from database cache; (_MISS, None) on miss."""
        if not self.db_session:
            return _MISS, None

        try:
            # One statement reads the entry and records the access
            rows = await self._run(
                text(
                    """
                UPDATE cache_entries
                SET last_accessed = NOW(), access_count = access_count + 1
                WHERE cache_key = :cache_key
                AND (expires_at IS NULL OR expires_at > NOW())
                RETURNING data, expires_at
            """
                ),
                {"cache_key": cache_key},
            )
            row = rows[0] if rows else None

            if row:
                # PostgreSQL JSONB already decodes primitives (including str like "" or "foo")
                # into Python values. Still run dict/bytes values through _deserialize_value
                # so tagged payloads (e.g. DataFrames) are reconstructed.
                if isinstance(row.data, str):
                    return row.data, row.expires_at
                if row.data is None:
                    return None, row.expires_at
                deserialized = self._deserialize_value(row.data)
                if deserialized is None:
                    # Remove corrupted entry from database
                    logger.sync_warning("Removing corrupted cache entry", cache_key=cache_key)
                    await self._delete_from_db(cache_key)
                    return _MISS, None
                return deserialized, row.expires_at
            return _MISS, None

        except Exception as e:
            logger.sync_error("Database cache get error", error=str(e))
            return _MISS, None

    async def _set_in_db(self, cache_key: str, entry: CacheEntry) -> bool:
        """Set entry in database cache."""
        if not self.db_session:
            return False

        try:
            # For JSONB column, we can store the value directly as dict/list
            # Handle pandas DataFrame
            try:
                import pandas as pd

                if isinstance(entry.value, pd.DataFrame):
                    # Serialize DataFrame using _serialize_value
                    serialized_json = self._serialize_value(entry.value)
                else:
                    raise ImportError  # Skip to normal handling
            except ImportError:
                # pandas not available or not a DataFrame - use normal handling
                # Handle Pydantic BaseModel (v2)
                if hasattr(entry.value, "model_dump"):
                    data_value = entry.value.model_dump(mode="json")
                # Handle Pydantic BaseModel (v1)
                elif hasattr(entry.value, "dict"):
                    data_value = entry.value.dict()
                # Handle dict/list directly
                elif isinstance(entry.value, dict | list):
                    data_value = entry.value
                # For other types, serialize using _serialize_value
                else:
                    serialized_data = self._serialize_value(entry.value)
                    data_value = json.loads(serialized_data)

                serialized_json = json.dumps(data_value, default=str)

            data_size = len(serialized_json.encode("utf-8"))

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
                    "data_size": data_size,
                    "metadata": json.dumps(entry.metadata, default=str),
                },
            )
            return True

        except Exception as e:
            # Safely calculate data size for logging
            try:
                calc_data_size = len(json.dumps(entry.value, default=str).encode("utf-8"))
            except Exception:
                calc_data_size = -1  # Indicates serialization failed

            logger.sync_error(
                "Database cache set error",
                error=str(e),
                error_type=type(e).__name__,
                cache_key=cache_key,
                namespace=entry.namespace,
                value_type=type(entry.value).__name__,
                data_size=calc_data_size,
            )
            return False

    async def _delete_from_db(self, cache_key: str) -> bool:
        """Delete entry from database cache."""
        if not self.db_session:
            return False

        try:
            await self._run(
                text("DELETE FROM cache_entries WHERE cache_key = :cache_key"),
                {"cache_key": cache_key},
            )
            return True

        except Exception as e:
            logger.sync_error("Database cache delete error", error=str(e))
            return False

    async def _clear_namespace_from_db(self, namespace: str) -> int:
        """Clear all entries from a namespace in database."""
        if not self.db_session:
            return 0

        try:
            return cast(
                int,
                await self._run(
                    text("DELETE FROM cache_entries WHERE namespace = :namespace"),
                    {"namespace": namespace},
                ),
            )

        except Exception as e:
            logger.sync_error("Database namespace clear error", error=str(e))
            return 0

    async def _cleanup_expired_from_db(self) -> int:
        """Remove expired entries from database."""
        if not self.db_session:
            return 0

        try:
            return cast(
                int,
                await self._run(
                    text(
                        """
                DELETE FROM cache_entries
                WHERE expires_at IS NOT NULL AND expires_at <= NOW()
            """
                    )
                ),
            )

        except Exception as e:
            logger.sync_error("Database cleanup error", error=str(e))
            return 0

    async def _get_db_entry_count(self, namespace: str | None = None) -> int:
        """Get count of entries in database."""
        if not self.db_session:
            return 0

        try:
            if namespace:
                rows = await self._run(
                    text("SELECT COUNT(*) FROM cache_entries WHERE namespace = :namespace"),
                    {"namespace": namespace},
                )
            else:
                rows = await self._run(text("SELECT COUNT(*) FROM cache_entries"))

            return cast(int, rows[0][0] or 0)

        except Exception as e:
            logger.sync_error("Database entry count error", error=str(e))
            return 0

    async def _get_namespace_stats(self, namespace: str) -> dict[str, Any]:
        """Get statistics for a specific namespace."""
        if not self.db_session:
            return {}

        try:
            rows = await self._run(
                text("SELECT * FROM cache_stats WHERE namespace = :namespace"),
                {"namespace": namespace},
            )
            return dict(rows[0]._mapping) if rows else {}

        except Exception as e:
            logger.sync_error("Database namespace stats error", error=str(e))
            return {}

    async def get_distinct_namespaces(self) -> list[str]:
        """Get all distinct cache namespaces from database."""
        if not self.db_session:
            logger.sync_debug("No database session available for namespaces query")
            return []

        try:
            rows = await self._run(
                text("SELECT DISTINCT namespace FROM cache_entries ORDER BY namespace")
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


def get_stats_sync(
    namespace: str | None = None, db_session: Session | AsyncSession | None = None
) -> dict[str, Any]:
    """Get cache statistics (sync version for compatibility)."""
    cache = get_cache_service(db_session)
    # Create async task to get stats
    import asyncio

    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    return loop.run_until_complete(cache.get_stats(namespace))
