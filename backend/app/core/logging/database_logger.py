"""
Database logger for persistent log storage.

Log calls only build a row and put it on a bounded in-memory queue; one daemon thread
inserts queued rows into PostgreSQL in batches. The event loop never waits for the
database, and a slow or unreachable database costs dropped rows, not memory.
"""

import atexit
import json
import logging
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import column, insert, table
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from .context import get_context

# Console only: logging a database-logging problem to the database would loop
_console = logging.getLogger("database_logger")

MAX_QUEUED_ROWS = 5000
BATCH_SIZE = 200
MAX_RETRY_DELAY_SECONDS = 30.0
REPORT_INTERVAL_SECONDS = 60.0
FLUSH_TIMEOUT_SECONDS = 5.0

# A row holds text of any size (request headers alone can be 64 KB), times MAX_QUEUED_ROWS
MAX_TEXT_CHARS = 4_000
MAX_CONTEXT_CHARS = 8_000
MAX_CONTEXT_KEYS = 50
MAX_STACK_TRACE_CHARS = 8_000
_TRUNCATED = "... [truncated]"

_PRIORITY_LEVELS = frozenset({"ERROR", "CRITICAL"})
# SQLSTATE classes that say "try again later" rather than "this row is bad": connection,
# transaction rollback, insufficient resources, lock not available, operator intervention
_TRANSIENT_SQLSTATES = frozenset({"08", "40", "53", "55", "57"})

_COLUMNS = (
    "timestamp",
    "level",
    "message",
    "logger",
    "request_id",
    "path",
    "method",
    "status_code",
    "duration_ms",
    "user_id",
    "ip_address",
    "user_agent",
    "context",
    "error_type",
    "error_message",
    "stack_trace",
)
_INSERT = insert(table("system_logs", *(column(name) for name in _COLUMNS)))


def _is_transient(error: Exception) -> bool:
    """True when the same rows can succeed later (outage, restart, lock timeout)."""
    if isinstance(error, PoolTimeoutError):
        return True
    if not isinstance(error, (OperationalError, InterfaceError)):
        return False
    sqlstate = getattr(error.orig, "pgcode", None)
    return sqlstate is None or sqlstate[:2] in _TRANSIENT_SQLSTATES


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_TEXT_CHARS:
        return value[:MAX_TEXT_CHARS] + _TRUNCATED
    return value


def _context_json(extra: dict[str, Any]) -> str:
    """The context as JSON; an oversized one keeps its short values and clips the long ones."""
    text = json.dumps(extra, default=str)
    if len(text) <= MAX_CONTEXT_CHARS:
        return text
    kept = list(extra.items())[:MAX_CONTEXT_KEYS]
    share = MAX_CONTEXT_CHARS // len(kept)
    clipped: dict[str, Any] = {"context_truncated": True}
    for key, value in kept:
        value_text = value if isinstance(value, str) else json.dumps(value, default=str)
        clipped[str(key)[:100]] = (
            value if len(value_text) <= share else value_text[:share] + _TRUNCATED
        )
    return json.dumps(clipped, default=str)


def _error_summary(error: Exception) -> str:
    # str(DBAPIError) repeats the statement with every parameter of the batch
    return f"{type(error).__name__}: {error.orig if isinstance(error, DBAPIError) else error}"


class DatabaseLogger:
    """
    Structured log persistence through a bounded queue and one writer thread.

    When the queue is full, INFO-level rows make room for ERROR rows. Drops are counted,
    reported on the console at most once a minute, and recorded in system_logs once the
    writer has caught up.
    """

    def __init__(self, max_queued: int = MAX_QUEUED_ROWS) -> None:
        self.enabled = True
        # Set by app.core.database, which imports this package
        self.session_factory: Callable[[], Session] | None = None
        self.dropped_total = 0
        self._max_queued = max_queued
        self._cond = threading.Condition()
        self._errors: deque[dict[str, Any]] = deque()
        self._others: deque[dict[str, Any]] = deque()
        self._writing = False
        self._dropped_unrecorded = 0
        self._last_report = {"drop": float("-inf"), "write": float("-inf")}
        self._thread: threading.Thread | None = None

    async def log(self, level: str, message: str, source: str, **fields: Any) -> None:
        """Queue a log entry; see ``enqueue`` for the fields."""
        self.enqueue(level, message, source, **fields)

    def enqueue(
        self,
        level: str,
        message: str,
        source: str,
        request: Request | None = None,
        request_id: str | None = None,
        extra_data: dict[str, Any] | None = None,
        error: Exception | None = None,
        processing_time_ms: int | None = None,
        status_code: int | None = None,
    ) -> None:
        """
        Queue a log entry for the writer thread. Never blocks on the database, never raises.

        Args:
            level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
            message: Log message
            source: Source module/component
            request: FastAPI request object (optional)
            request_id: Request correlation ID
            extra_data: Additional structured data
            error: Exception object for error logs
            processing_time_ms: Request processing time
            status_code: HTTP status code
        """
        if not self.enabled:
            return

        priority = level.upper() in _PRIORITY_LEVELS
        try:
            if not priority and self.queued >= self._max_queued:
                self._count_dropped()  # skip building a row that has no place to go
                return
            row = self._build_row(
                level,
                message,
                source,
                request,
                request_id,
                extra_data,
                error,
                processing_time_ms,
                status_code,
            )
            with self._cond:
                full = self.queued >= self._max_queued
                if full and priority and self._others:
                    self._others.popleft()  # an ERROR row displaces the oldest lesser one
                if self.queued < self._max_queued:
                    (self._errors if priority else self._others).append(row)
                    if self._thread is None:
                        self._thread = threading.Thread(
                            target=self._run, name="db-log", daemon=True
                        )
                        self._thread.start()
                    self._cond.notify_all()
            if full:
                self._count_dropped()
        except Exception as e:
            _console.error("Failed to queue a log entry: %s", e)

    @property
    def queued(self) -> int:
        """Rows waiting to be written."""
        return len(self._errors) + len(self._others)

    def flush(self, timeout: float = FLUSH_TIMEOUT_SECONDS) -> bool:
        """Block until every queued row is written; False when ``timeout`` runs out first."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._writing and self.queued == 0, timeout)

    def _build_row(
        self,
        level: str,
        message: str,
        source: str,
        request: Request | None = None,
        request_id: str | None = None,
        extra_data: dict[str, Any] | None = None,
        error: Exception | None = None,
        processing_time_ms: int | None = None,
        status_code: int | None = None,
    ) -> dict[str, Any]:
        """Build the system_logs row while the caller's request context is still bound."""
        # UnifiedLogger passes no Request, only log kwargs; the middleware binds the rest.
        # Other loggers reuse status_code/path for upstream APIs and files, so only the
        # request middleware may fill status and duration.
        extra = extra_data or {}
        known = {**extra, **get_context()}
        endpoint = known.get("endpoint")
        method = known.get("method")
        ip_address = known.get("ip_address")
        user_agent = known.get("user_agent")
        user_id = known.get("user_id")

        if request:
            from app.core.rate_limit import get_client_ip

            endpoint = request.url.path
            # WebSocket connections don't have a method attribute
            method = getattr(request, "method", None) or method
            ip_address = get_client_ip(request)
            user_agent = request.headers.get("User-Agent")
            user_id = getattr(getattr(request.state, "current_user", None), "id", None) or user_id

        if source == "request_middleware":
            if status_code is None and isinstance(extra.get("status_code"), int):
                status_code = extra["status_code"]
            if processing_time_ms is None and isinstance(
                extra.get("processing_time_ms"), int | float
            ):
                processing_time_ms = extra["processing_time_ms"]

        stack_trace = (
            "".join(traceback.format_exception(type(error), error, error.__traceback__))
            if error
            else None
        )
        if stack_trace and len(stack_trace) > MAX_STACK_TRACE_CHARS:
            stack_trace = _TRUNCATED + stack_trace[-MAX_STACK_TRACE_CHARS:]  # the cause is last

        return {
            "timestamp": datetime.now(timezone.utc),
            "level": level,
            "message": _clip(message),
            "logger": source,
            "request_id": request_id,
            "path": _clip(endpoint),
            "method": method,
            "status_code": status_code,
            "duration_ms": processing_time_ms,
            "user_id": user_id if isinstance(user_id, int) else None,
            "ip_address": ip_address,
            "user_agent": _clip(user_agent),
            # Serialized here, not in the writer: the values may be live ORM objects
            "context": _context_json(extra),
            "error_type": type(error).__name__ if error else None,
            "error_message": _clip(str(error)) if error else None,
            "stack_trace": stack_trace,
        }

    def _report(self, kind: str, message: str, *args: Any) -> None:
        """Console warning, at most once per interval and kind."""
        now = time.monotonic()
        if now - self._last_report[kind] >= REPORT_INTERVAL_SECONDS:
            self._last_report[kind] = now
            _console.warning(message, *args)

    def _count_dropped(self, count: int = 1) -> None:
        with self._cond:
            self.dropped_total += count
            self._dropped_unrecorded += count
        self._report(
            "drop", "Database log entries dropped: %d since process start", self.dropped_total
        )

    def _take_batch(self) -> list[dict[str, Any]]:
        """Wait for rows and take up to one batch, ERROR rows first."""
        with self._cond:
            self._writing = False
            self._cond.notify_all()  # wake flush()
            self._cond.wait_for(lambda: self.queued > 0)
            self._writing = True
            batch: list[dict[str, Any]] = []
            for queue in (self._errors, self._others):
                while queue and len(batch) < BATCH_SIZE:
                    batch.append(queue.popleft())
            dropped = 0
            if self.queued == 0:
                dropped, self._dropped_unrecorded = self._dropped_unrecorded, 0
        if dropped:
            batch.append(
                self._build_row(
                    "WARNING",
                    "Database log entries were dropped",
                    __name__,
                    extra_data={"dropped": dropped},
                )
            )
        return batch

    def _run(self) -> None:
        """Writer thread: insert batches, and hold a batch back while the database is away."""
        while True:
            batch = self._take_batch()
            delay = 1.0
            while batch:
                try:
                    self._write(batch)
                except Exception as e:
                    if not _is_transient(e):
                        self._report("write", "Dropped log entries: %s", _error_summary(e))
                        self._count_dropped(len(batch))
                        break
                    self._report("write", "Cannot write logs, will retry: %s", _error_summary(e))
                    time.sleep(delay)
                    delay = min(delay * 2, MAX_RETRY_DELAY_SECONDS)

    def _write(self, rows: list[dict[str, Any]]) -> None:
        """Insert rows and remove them from the list; on a raise the list holds the rest."""
        factory = self.session_factory
        if factory is None:
            from app.core.database import SessionLocal

            factory = SessionLocal

        with factory() as db:

            def store(batch: list[dict[str, Any]]) -> Exception | None:
                try:
                    db.execute(_INSERT, batch)
                    db.commit()
                    return None
                except Exception as e:
                    db.rollback()
                    if _is_transient(e):
                        raise
                    return e

            if store(rows[:]) is None:
                rows.clear()
            while rows:  # some row is not storable: go one by one to keep the others
                if store(rows[:1]) is not None:
                    # Drop what PostgreSQL can reject: NUL characters, the ID of a user
                    # deleted meanwhile (foreign key), JSON with an escaped NUL
                    reduced = {
                        k: v.replace("\x00", "") if isinstance(v, str) else v
                        for k, v in rows[0].items()
                    } | {"user_id": None, "context": "{}"}
                    error = store([reduced])
                    if error is not None:
                        self._report("write", "Dropped a log entry: %s", _error_summary(error))
                        self._count_dropped()
                del rows[0]


# Global database logger instance
_db_logger: DatabaseLogger | None = None


def get_database_logger() -> DatabaseLogger:
    """Get the global database logger instance."""
    global _db_logger
    if _db_logger is None:
        _db_logger = DatabaseLogger()
        # The writer is a daemon thread; give it a moment to finish on a normal exit
        atexit.register(_db_logger.flush)
    return _db_logger
