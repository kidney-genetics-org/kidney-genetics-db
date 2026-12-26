"""
Cache management API endpoints.

Provides administrative endpoints for:
- Cache statistics and monitoring
- Cache clearing and management
- Cache preloading
- Health checks and diagnostics
"""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.cache_service import get_cache_service
from app.core.cached_http_client import get_cached_http_client
from app.core.config import settings
from app.core.database import engine, get_pool_status
from app.core.datasource_config import get_source_cache_ttl
from app.core.dependencies import require_admin
from app.core.exceptions import CacheError
from app.core.logging import get_logger
from app.core.monitoring import get_monitoring_service
from app.models.user import User
from app.services.network_analysis_service import network_service

logger = get_logger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])

# Pydantic models for API responses


class CacheStatsResponse(BaseModel):
    """Cache statistics response model."""

    namespace: str | None = None
    total_entries: int = Field(ge=0, description="Total number of cache entries")
    memory_entries: int = Field(ge=0, description="Number of entries in memory cache")
    db_entries: int = Field(ge=0, description="Number of entries in database cache")
    hits: int = Field(ge=0, description="Cache hits")
    misses: int = Field(ge=0, description="Cache misses")
    hit_rate: float = Field(ge=0.0, le=1.0, description="Cache hit rate")
    total_size_bytes: int = Field(ge=0, description="Total cache size in bytes")
    total_size_mb: float = Field(ge=0.0, description="Total cache size in MB")


class NamespaceStatsResponse(BaseModel):
    """Namespace-specific cache statistics."""

    namespace: str
    total_entries: int = Field(ge=0)
    active_entries: int = Field(ge=0, description="Non-expired entries")
    expired_entries: int = Field(ge=0, description="Expired entries")
    total_accesses: int = Field(ge=0)
    avg_accesses: float = Field(ge=0.0)
    total_size_bytes: int = Field(ge=0)
    last_access_time: datetime | None = None
    oldest_entry: datetime | None = None
    newest_entry: datetime | None = None


class CacheHealthResponse(BaseModel):
    """Cache system health response."""

    status: str = Field(description="Overall health status")
    cache_enabled: bool
    memory_cache_size: int = Field(ge=0)
    database_connected: bool
    http_cache_size_mb: float = Field(ge=0.0)
    namespaces: list[str]
    issues: list[str] = Field(default_factory=list)
    last_cleanup: datetime | None = None


class CacheKeyListResponse(BaseModel):
    """Cache key listing response."""

    namespace: str
    keys: list[str]
    total_keys: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    has_more: bool


class CacheClearResponse(BaseModel):
    """Cache clear operation response."""

    success: bool
    entries_cleared: int = Field(ge=0)
    namespace: str | None = None
    message: str


# API endpoints


@router.get("/stats", response_model=CacheStatsResponse)
async def get_cache_stats(
    namespace: str | None = Query(None, description="Specific namespace to get stats for"),
    db: AsyncSession = Depends(get_db),
) -> CacheStatsResponse:
    """
    Get cache statistics.

    Returns overall cache performance metrics including hit rates,
    memory usage, and entry counts.
    """
    try:
        cache_service = get_cache_service(db)
        stats = await cache_service.get_stats(namespace)

        # Convert to response model
        total_size_mb = stats.get("total_size", 0) / (1024 * 1024)

        return CacheStatsResponse(
            namespace=namespace,
            total_entries=stats.get("memory_entries", 0) + stats.get("db_entries", 0),
            memory_entries=stats.get("memory_entries", 0),
            db_entries=stats.get("db_entries", 0),
            hits=stats.get("hits", 0),
            misses=stats.get("misses", 0),
            hit_rate=stats.get("hit_rate", 0.0),
            total_size_bytes=stats.get("total_size", 0),
            total_size_mb=total_size_mb,
        )

    except Exception as e:
        await logger.error("Error getting cache stats", error=e, namespace=namespace)
        raise CacheError("get_stats", detail=str(e)) from e


@router.get("/stats/{namespace}", response_model=NamespaceStatsResponse)
async def get_namespace_stats(
    namespace: str, db: AsyncSession = Depends(get_db)
) -> NamespaceStatsResponse:
    """
    Get detailed statistics for a specific cache namespace.

    Returns zero statistics if namespace has no cache entries yet.
    """
    try:
        cache_service = get_cache_service(db)
        stats = await cache_service._get_namespace_stats(namespace)

        # Return zeros for empty namespaces instead of error
        # This is a valid state - namespace exists but has no entries
        if not stats:
            return NamespaceStatsResponse(
                namespace=namespace,
                total_entries=0,
                active_entries=0,
                expired_entries=0,
                total_accesses=0,
                avg_accesses=0.0,
                total_size_bytes=0,
                last_access_time=None,
                oldest_entry=None,
                newest_entry=None,
            )

        return NamespaceStatsResponse(
            namespace=namespace,
            total_entries=stats.get("total_entries", 0),
            active_entries=stats.get("active_entries", 0),
            expired_entries=stats.get("expired_entries", 0),
            total_accesses=stats.get("total_accesses", 0),
            avg_accesses=stats.get("avg_accesses", 0.0),
            total_size_bytes=stats.get("total_size_bytes", 0),
            last_access_time=stats.get("last_access_time"),
            oldest_entry=stats.get("oldest_entry"),
            newest_entry=stats.get("newest_entry"),
        )

    except CacheError:
        raise
    except Exception as e:
        await logger.error("Error getting namespace stats", error=e, namespace=namespace)
        raise CacheError("get_namespace_stats", detail=str(e)) from e


@router.get("/health", response_model=CacheHealthResponse)
async def get_cache_health(db: AsyncSession = Depends(get_db)) -> CacheHealthResponse:
    """
    Get cache system health status.

    Performs health checks on all cache components and returns
    overall system status.
    """
    try:
        cache_service = get_cache_service(db)
        http_client = get_cached_http_client()

        issues: list[str] = []

        # Check if cache is enabled
        if not settings.CACHE_ENABLED:
            issues.append("Cache system is disabled in configuration")

        # Statistics count the database entries, so they also test its connection
        database_connected = True
        try:
            stats = await cache_service.get_stats()
        except Exception as e:
            database_connected = False
            issues.append(f"Database connection error: {e!s}")
            stats = cache_service.stats.to_dict() | {
                "memory_entries": len(cache_service.memory_cache)
            }
        http_stats = await http_client.get_cache_stats()

        # Check for potential issues
        hit_rate = stats["hit_rate"]
        if stats["hits"] + stats["misses"] > 0 and hit_rate < 0.5:  # Less than 50% hit rate
            issues.append(f"Low cache hit rate: {hit_rate:.1%}")

        memory_entries = stats["memory_entries"]
        if (
            memory_entries >= settings.CACHE_MAX_MEMORY_SIZE * 0.9  # 90% full
            or stats.get("memory_size", 0) >= settings.CACHE_MAX_MEMORY_MB * 1024 * 1024 * 0.9
        ):
            issues.append("Memory cache near capacity")

        # Determine overall status
        if not database_connected or not settings.CACHE_ENABLED:
            status = "critical"
        elif issues:
            status = "warning"
        else:
            status = "healthy"

        namespaces = await cache_service.get_distinct_namespaces()

        return CacheHealthResponse(
            status=status,
            cache_enabled=settings.CACHE_ENABLED,
            memory_cache_size=memory_entries,
            database_connected=database_connected,
            http_cache_size_mb=http_stats.get("http_cache", {}).get("total_size_mb", 0.0),
            namespaces=namespaces,
            issues=issues,
            last_cleanup=cache_service.last_cleanup,
        )

    except Exception as e:
        await logger.error("Error getting cache health", error=e)
        raise CacheError("get_health", detail=str(e)) from e


@router.get("/keys/{namespace}", response_model=CacheKeyListResponse)
async def list_cache_keys(
    namespace: str,
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=1000, description="Items per page"),
    db: AsyncSession = Depends(get_db),
) -> CacheKeyListResponse:
    """
    List cache keys in a namespace with pagination.
    """
    try:
        # This would require implementing pagination in the cache service
        # For now, return a placeholder implementation
        get_cache_service(db)

        # TODO: Implement actual key listing with pagination
        # This is a complex operation that would require database queries

        return CacheKeyListResponse(
            namespace=namespace,
            keys=[],  # Placeholder
            total_keys=0,
            page=page,
            page_size=page_size,
            has_more=False,
        )

    except Exception as e:
        await logger.error("Error listing cache keys", error=e, namespace=namespace)
        raise CacheError("list_keys", detail=str(e)) from e


@router.delete("", response_model=CacheClearResponse)
async def clear_cache(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> CacheClearResponse:
    """
    Clear every namespace in memory and database.
    """
    try:
        network_service.clear_cache()
        cleared = await get_cache_service(db).clear()
        return _clear_response(cleared, None, "all namespaces")

    except Exception as e:
        await logger.error("Error clearing cache", error=e)
        raise CacheError("clear_all", detail=str(e)) from e


def _clear_response(
    cleared: dict[str, int], namespace: str | None, what: str
) -> CacheClearResponse:
    # Nearly every memory entry is a copy of a database entry, so the sum would count twice
    count = max(cleared.values())
    return CacheClearResponse(
        success=True,
        entries_cleared=count,
        namespace=namespace,
        message=(
            f"Cleared {what}: {cleared['db_entries']} database and "
            f"{cleared['memory_entries']} memory entries"
        ),
    )


@router.delete("/{namespace}", response_model=CacheClearResponse)
async def clear_namespace(
    namespace: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> CacheClearResponse:
    """
    Clear all cache entries in a specific namespace.
    """
    try:
        if namespace == "network_analysis":
            # Or the responses would be built from the same in-process graphs again
            network_service.clear_cache()
        cleared = await get_cache_service(db).clear(namespace)
        return _clear_response(cleared, namespace, f"namespace '{namespace}'")

    except Exception as e:
        await logger.error("Error clearing namespace", error=e, namespace=namespace)
        raise CacheError("clear_namespace", detail=str(e)) from e


@router.delete("/{namespace}/{key}", response_model=CacheClearResponse)
async def delete_cache_key(
    namespace: str,
    key: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> CacheClearResponse:
    """
    Delete a specific cache key.
    """
    try:
        cache_service = get_cache_service(db)
        success = await cache_service.remove(key, namespace)

        return CacheClearResponse(
            success=success,
            entries_cleared=1 if success else 0,
            namespace=namespace,
            message=f"Cache key '{key}' {'deleted' if success else 'not found'} in namespace '{namespace}'",
        )

    except Exception as e:
        await logger.error("Error deleting cache key", error=e, namespace=namespace, key=key)
        raise CacheError("cache_operation", detail=f"Error deleting cache key: {e!s}") from e


@router.post("/cleanup")
async def cleanup_expired_entries(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> CacheClearResponse:
    """
    Manually trigger cleanup of expired cache entries.
    """
    try:
        cache_service = get_cache_service(db)
        entries_cleared = await cache_service.remove_expired()

        return CacheClearResponse(
            success=True,
            entries_cleared=entries_cleared,
            namespace=None,
            message=f"Successfully cleaned up {entries_cleared} expired cache entries",
        )

    except Exception as e:
        await logger.error("Error during cache cleanup", error=e)
        raise CacheError("cache_operation", detail=f"Error during cache cleanup: {e!s}") from e


@router.get("/config")
async def get_cache_config() -> dict[str, Any]:
    """
    Get current cache configuration settings.
    """
    return {
        "enabled": settings.CACHE_ENABLED,
        "default_ttl": settings.CACHE_DEFAULT_TTL,
        "max_memory_size": settings.CACHE_MAX_MEMORY_SIZE,
        "max_memory_mb": settings.CACHE_MAX_MEMORY_MB,
        "cleanup_interval": settings.CACHE_CLEANUP_INTERVAL,
        "namespace_ttls": {
            "hgnc": get_source_cache_ttl("HGNC"),
            "pubtator": get_source_cache_ttl("PubTator"),
            "gencc": get_source_cache_ttl("GenCC"),
            "panelapp": get_source_cache_ttl("PanelApp"),
            "hpo": get_source_cache_ttl("HPO"),
            "clingen": get_source_cache_ttl("ClinGen"),
        },
        "http_cache": {
            "enabled": settings.HTTP_CACHE_ENABLED,
            "directory": settings.HTTP_CACHE_DIR,
            "max_size_mb": settings.HTTP_CACHE_MAX_SIZE_MB,
            "default_ttl": settings.HTTP_CACHE_TTL_DEFAULT,
        },
    }


@router.get("/metrics/prometheus")
async def get_prometheus_metrics(db: AsyncSession = Depends(get_db)) -> Response:
    """
    Get cache metrics in Prometheus format for monitoring.
    """
    try:
        cache_service = get_cache_service(db)
        stats = await cache_service.get_stats()

        # Generate Prometheus metrics format
        metrics = []
        metrics.append("# HELP cache_hits_total Total number of cache hits")
        metrics.append("# TYPE cache_hits_total counter")
        metrics.append(f"cache_hits_total {stats.get('hits', 0)}")

        metrics.append("# HELP cache_misses_total Total number of cache misses")
        metrics.append("# TYPE cache_misses_total counter")
        metrics.append(f"cache_misses_total {stats.get('misses', 0)}")

        metrics.append("# HELP cache_hit_rate Current cache hit rate")
        metrics.append("# TYPE cache_hit_rate gauge")
        metrics.append(f"cache_hit_rate {stats.get('hit_rate', 0.0)}")

        metrics.append("# HELP cache_memory_entries Current number of entries in memory cache")
        metrics.append("# TYPE cache_memory_entries gauge")
        metrics.append(f"cache_memory_entries {stats.get('memory_entries', 0)}")

        metrics.append("# HELP cache_db_entries Current number of entries in database cache")
        metrics.append("# TYPE cache_db_entries gauge")
        metrics.append(f"cache_db_entries {stats.get('db_entries', 0)}")

        metrics_text = "\n".join(metrics)

        return Response(content=metrics_text, media_type="text/plain; charset=utf-8")

    except Exception as e:
        await logger.error("Error generating Prometheus metrics", error=e)
        raise CacheError("cache_operation", detail=f"Error generating metrics: {e!s}") from e


@router.get("/monitoring/dashboard")
async def get_monitoring_dashboard(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """
    Get comprehensive monitoring dashboard data.

    Provides detailed statistics, performance metrics, and health status
    across all cache components and data sources.
    """
    try:
        monitoring_service = get_monitoring_service(db)
        dashboard_data = await monitoring_service.get_comprehensive_stats()

        return dashboard_data

    except Exception as e:
        await logger.error("Error getting monitoring dashboard", error=e)
        raise CacheError("cache_operation", detail=f"Error getting dashboard data: {e!s}") from e


@router.get("/monitoring/performance")
async def get_performance_metrics(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """
    Get detailed performance metrics for cache optimization.
    """
    try:
        monitoring_service = get_monitoring_service(db)
        stats = await monitoring_service.get_comprehensive_stats()

        return {
            "performance": stats.get("performance", {}),
            "namespaces": stats.get("namespaces", {}),
            "recommendations": stats.get("health", {}).get("recommendations", []),
        }

    except Exception as e:
        await logger.error("Error getting performance metrics", error=e)
        raise CacheError("get_performance_metrics", detail=str(e)) from e


@router.post("/monitoring/warm-all")
async def warm_all_caches(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Warm all data source caches in parallel.

    This endpoint triggers cache warming for all supported data sources
    to improve performance during peak usage.
    """
    try:
        monitoring_service = get_monitoring_service(db)
        results = await monitoring_service.warm_all_caches()

        return {
            "success": True,
            "message": f"Cache warming completed: {results['total_entries_cached']} entries cached",
            "results": results,
        }

    except Exception as e:
        await logger.error("Error warming all caches", error=e)
        raise CacheError("cache_operation", detail=f"Error warming caches: {e!s}") from e


@router.post("/monitoring/clear-all")
async def clear_all_caches(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Clear every cache namespace.

    Use with caution as this will impact performance until caches are rebuilt.
    """
    try:
        network_service.clear_cache()
        monitoring_service = get_monitoring_service(db)
        results = await monitoring_service.clear_all_caches()

        return {
            "success": True,
            "message": f"Cache clearing completed: {results['total_entries_cleared']} entries cleared",
            "results": results,
        }

    except Exception as e:
        await logger.error("Error clearing all caches", error=e)
        raise CacheError("cache_operation", detail=f"Error clearing caches: {e!s}") from e


@router.get("/monitoring/health")
async def get_cache_system_health(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """
    Get comprehensive health status of the cache system.

    Provides health checks for all cache components including
    circuit breakers, data sources, and performance indicators.
    """
    try:
        monitoring_service = get_monitoring_service(db)
        stats = await monitoring_service.get_comprehensive_stats()

        health_data = stats.get("health", {})

        # Add summary information
        summary = {
            "overall_status": health_data.get("overall_status", "unknown"),
            "components_healthy": len(
                [
                    c
                    for c in health_data.get("components", {}).values()
                    if c.get("status") == "healthy"
                ]
            ),
            "total_components": len(health_data.get("components", {})),
            "issues_count": len(health_data.get("issues", [])),
            "recommendations_count": len(health_data.get("recommendations", [])),
        }

        return {"summary": summary, "health": health_data, "timestamp": stats.get("timestamp")}

    except Exception as e:
        await logger.error("Error getting cache system health", error=e)
        raise CacheError("cache_operation", detail=f"Error getting health status: {e!s}") from e


@router.get("/database/pool-health")
async def get_database_pool_health() -> dict[str, Any]:
    """
    Get database connection pool health metrics.

    MONITORING: Tracks connection pool usage to detect leaks and optimize performance.
    Returns pool size, connections in use, overflow status, and historical statistics.
    """
    try:
        pool_status = get_pool_status()

        # Calculate health indicators
        checked_out = pool_status["checked_out"]
        # "total" counts connections opened so far; the pool opens more up to its capacity
        capacity = pool_status["size"] + max(getattr(engine.pool, "_max_overflow", 0), 0)

        # Determine health status
        if checked_out > capacity * 0.9:  # >90% connections in use
            health_status = "critical"
            health_message = "Connection pool near exhaustion"
        elif checked_out > capacity * 0.7:  # >70% connections in use
            health_status = "warning"
            health_message = "High connection pool usage"
        else:
            health_status = "healthy"
            health_message = "Connection pool operating normally"

        # Checked out but neither returned nor held by the pool. Busy connections are no leak.
        stats = pool_status["stats"]
        outstanding = stats["connections_checked_out"] - stats["connections_checked_in"]
        potential_leak = outstanding > checked_out + 10
        if potential_leak and health_status == "healthy":
            health_status = "warning"
            health_message = "Potential connection leak detected"

        return {
            "status": health_status,
            "message": health_message,
            "pool": {
                "size": pool_status["size"],
                "checked_out": checked_out,
                "overflow": pool_status["overflow"],
                "total": pool_status["total"],
                "capacity": capacity,
            },
            "statistics": stats,
            "potential_leak": potential_leak,
        }

    except Exception as e:
        await logger.error("Error getting database pool health", error=e)
        raise CacheError("cache_operation", detail=f"Error getting pool health: {e!s}") from e
