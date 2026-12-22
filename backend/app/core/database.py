"""
Database configuration and session management
OPTIMIZED: Includes robust connection management and pool monitoring
"""

import asyncio
import atexit
import logging
import threading
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.exc import TimeoutError as SQLTimeoutError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import Pool

from app.core.config import settings
from app.core.logging import get_database_logger, get_logger

logger = get_logger(__name__)
_pool_logger = logging.getLogger(__name__)

# Singleton thread pool for database operations
# CRITICAL: Prevents resource exhaustion by reusing single pool
_thread_pool_executor: ThreadPoolExecutor | None = None
_thread_pool_lock = threading.Lock()


def get_thread_pool_executor() -> ThreadPoolExecutor:
    """
    Get or create singleton thread pool for database operations.

    IMPORTANT: Prevents resource exhaustion by reusing single pool.
    Following best practices from issue #16 implementation.
    """
    global _thread_pool_executor

    if _thread_pool_executor is None:
        with _thread_pool_lock:
            if _thread_pool_executor is None:
                logger.sync_info("Creating singleton thread pool executor")
                _thread_pool_executor = ThreadPoolExecutor(
                    max_workers=10,
                    thread_name_prefix="db-executor-",
                )

    return _thread_pool_executor


# Register cleanup on shutdown
def _cleanup_executor() -> None:
    if _thread_pool_executor:
        _thread_pool_executor.shutdown(wait=True)


atexit.register(_cleanup_executor)

# Create database engine with robust connection management
_database_url = settings.DATABASE_URL.get_secret_value()

engine = create_engine(
    _database_url,
    echo=settings.DATABASE_ECHO,
    # Connection pooling with robustness settings
    pool_size=15,
    max_overflow=20,
    pool_timeout=10,  # Intentionally low: fail fast with clear error instead of
    # silently hanging for 30s (default). Under pool exhaustion, a fast failure
    # surfaces the real issue (connection leak / missing close) immediately.
    pool_recycle=3600,  # Recycle connections after 1 hour
    pool_pre_ping=True,  # Test connections before use
    pool_use_lifo=True,  # Use LIFO for better connection reuse
    pool_reset_on_return="rollback",  # Always rollback on return
    # Connection-level timeouts and settings
    connect_args={
        # 30 second timeout. JIT off: compiling cost far more than it saved (18 of the 20 s
        # of a gene_scores refresh).
        "options": "-c idle_in_transaction_session_timeout=30000 -c jit=off",
        "connect_timeout": 10,
    }
    if "postgresql" in _database_url
    else {},
    # Enable pool logging for debugging
    echo_pool=settings.DATABASE_ECHO,
)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
get_database_logger().session_factory = SessionLocal


def get_db() -> Generator[Session, None, None]:
    """
    Dependency to get database session
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def get_db_context() -> Generator[Session, None, None]:
    """
    Context manager for database sessions with guaranteed cleanup.
    ROBUST: Ensures proper rollback and connection closure even on exceptions.
    """
    db = None
    try:
        db = SessionLocal()
        yield db
        # Commit if we get here without exception
        db.commit()
    except (DisconnectionError, SQLTimeoutError, asyncio.TimeoutError) as e:
        # Critical errors that may corrupt session state
        if db:
            try:
                db.invalidate()  # Don't return connection to pool
            except Exception:
                pass
        logger.sync_error("Database connection error - session invalidated", error=e)
        raise
    except Exception as e:
        if db:
            try:
                db.rollback()
            except Exception as rollback_err:
                # If rollback fails, invalidate the session
                try:
                    db.invalidate()
                except Exception:
                    pass
                logger.sync_warning(
                    "Rollback failed, session invalidated", rollback_error=str(rollback_err)
                )
        logger.sync_error(
            "Database error in context",
            error=e,
            error_type=type(e).__name__,
            has_active_transaction=db.in_transaction() if db else None,
        )
        raise
    finally:
        if db:
            try:
                db.close()
            except Exception as e:
                logger.sync_error("Error closing database session", error=e)


# Connection pool monitoring for debugging and optimization
connection_stats = {
    "connections_created": 0,
    "connections_closed": 0,
    "connections_overflow": 0,
    "connections_invalidated": 0,
    "connections_checked_out": 0,
    "connections_checked_in": 0,
}


@event.listens_for(Pool, "connect")
def increment_connect(dbapi_conn: Any, connection_record: Any) -> None:
    """Track new connections created"""
    connection_stats["connections_created"] += 1
    # Console only: the unified logger writes to the DB, which opens a connection, which
    # fires this hook again (an endless chain under NullPool).
    _pool_logger.debug(
        "New database connection created (total %d)", connection_stats["connections_created"]
    )


@event.listens_for(Pool, "close")
def increment_close(dbapi_conn: Any, connection_record: Any) -> None:
    """Track connections closed"""
    connection_stats["connections_closed"] += 1


@event.listens_for(Pool, "checkout")
def increment_checkout(dbapi_conn: Any, connection_record: Any, connection_proxy: Any) -> None:
    """Track connections checked out from pool"""
    connection_stats["connections_checked_out"] += 1


@event.listens_for(Pool, "checkin")
def increment_checkin(dbapi_conn: Any, connection_record: Any) -> None:
    """Track connections returned to pool"""
    connection_stats["connections_checked_in"] += 1


@event.listens_for(Pool, "invalidate")
def increment_invalidate(
    dbapi_conn: Any, connection_record: Any, exception: BaseException | None
) -> None:
    """Track invalidated connections"""
    connection_stats["connections_invalidated"] += 1
    if exception:
        _pool_logger.warning("Connection invalidated: %s", exception)


def get_pool_status() -> dict:
    """
    Get current database connection pool status.
    Useful for monitoring and debugging connection leaks.
    """
    pool = engine.pool
    return {
        "size": pool.size(),
        "checked_out": pool.checkedout(),
        "overflow": pool.overflow(),
        "total": pool.size() + pool.overflow(),
        "stats": connection_stats.copy(),
        "pool_timeout": getattr(pool, "_timeout", None),
        "pool_recycle": getattr(pool, "_recycle", None),
    }
