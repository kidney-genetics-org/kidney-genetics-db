"""The database log queue is bounded, batched, and keeps ERROR entries over INFO."""

import asyncio
import json
import logging
import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.database import SessionLocal
from app.core.logging import UnifiedLogger, bind_context, clear_context
from app.core.logging import database_logger as module
from app.core.logging.database_logger import DatabaseLogger
from app.models.user import User


class FakeSession:
    """Collects committed rows; ``gate`` blocks and ``failures`` fail the inserts."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self.batches: list[list[dict]] = []
        self.failures: list[Exception] = []

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, _statement, rows):
        self.entered.set()
        self.gate.wait(10)
        if self.failures:
            raise self.failures.pop(0)
        self.batches.append(list(rows))

    def commit(self):
        pass

    def rollback(self):
        pass

    @property
    def rows(self):
        return [row for batch in self.batches for row in batch]


@pytest.fixture
def session(monkeypatch):
    fake = FakeSession()
    monkeypatch.setattr("app.core.database.SessionLocal", fake)
    yield fake
    fake.gate.set()


async def test_blocked_database_bounds_the_queue_and_keeps_errors(session, caplog):
    log = DatabaseLogger(max_queued=100)
    session.gate.clear()
    log.enqueue("INFO", "first", "test")
    assert await asyncio.to_thread(session.entered.wait, 5)  # the writer is stuck in its insert

    with caplog.at_level(logging.WARNING, logger="database_logger"):
        for i in range(1000):
            await log.log("INFO", f"info {i}", "test")
        for i in range(10):
            await log.log("ERROR", f"error {i}", "test")

    assert log.queued == 100
    assert len(asyncio.all_tasks()) == 1  # no task per log line
    assert log.dropped_total == 910
    assert len([r for r in caplog.records if "dropped" in r.message]) == 1  # rate-limited

    session.gate.set()
    assert await asyncio.to_thread(log.flush, 5)
    messages = [row["message"] for row in session.rows]
    assert [m for m in messages if m.startswith("error")] == [f"error {i}" for i in range(10)]
    assert messages[1] == "error 0"  # written before the waiting INFO rows
    assert len(session.batches) < 5
    # The gap is on record in the table itself
    (gap,) = [row for row in session.rows if row["message"].endswith("were dropped")]
    assert json.loads(gap["context"]) == {"dropped": 910}


async def test_batch_survives_a_database_outage(session, monkeypatch):
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    session.failures = [OperationalError("INSERT", {}, Exception("server closed"))] * 3
    log = DatabaseLogger()
    await log.log("ERROR", "kept", "test")
    assert log.flush(5)
    assert [row["message"] for row in session.rows] == ["kept"]
    assert log.dropped_total == 0


async def test_flush_gives_up_after_its_timeout(session):
    session.gate.clear()
    log = DatabaseLogger()
    log.enqueue("INFO", "stuck", "test")
    assert log.flush(0.05) is False


@pytest.fixture
def log_marker(test_engine):
    """Marker for rows committed by the test, removed afterwards."""
    marker = f"log-queue-{uuid.uuid4()}"
    yield marker
    with test_engine.begin() as conn:
        conn.execute(text("DELETE FROM system_logs WHERE logger = :m"), {"m": marker})


def _stored(engine, marker):
    with engine.connect() as conn:
        return (
            conn.execute(
                text("SELECT * FROM system_logs WHERE logger = :m ORDER BY id"), {"m": marker}
            )
            .mappings()
            .all()
        )


async def test_request_columns_are_filled_from_the_bound_context(test_engine, log_marker):
    user = User(
        username=log_marker, email=f"{log_marker}@example.org", hashed_password="x", role="viewer"
    )
    with SessionLocal() as db:
        db.add(user)
        db.commit()
        user_id = user.id
    try:
        log = UnifiedLogger(log_marker)
        log._console_logger.setLevel(logging.INFO)
        log._database_logger = DatabaseLogger()
        bind_context(request_id="r1", ip_address="192.0.2.7", user_agent="UA/1", user_id=user_id)
        await log.info("async")
        log.sync_info("sync")
        clear_context()
        await log.info("outside a request")
        assert log._database_logger.flush(5)

        rows = _stored(test_engine, log_marker)
        columns = ("request_id", "ip_address", "user_agent", "user_id")
        assert [tuple(row[c] for c in columns) for row in rows] == [
            ("r1", "192.0.2.7", "UA/1", user_id),
            ("r1", "192.0.2.7", "UA/1", user_id),
            (None, None, None, None),
        ]
    finally:
        clear_context()
        with test_engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": user_id})


async def test_unstorable_rows_do_not_take_the_batch_with_them(test_engine, log_marker):
    log = DatabaseLogger()
    with log._cond:  # hold the writer back so that all rows form one batch
        log.enqueue("INFO", "good 1", log_marker)
        log.enqueue("INFO", "nul \x00 in message", log_marker)
        log.enqueue("INFO", "deleted user", log_marker, extra_data={"user_id": 2**40})
        log.enqueue("INFO", "nul in context", log_marker, extra_data={"q": "\x00"})
        log.enqueue("INFO", "good 2", log_marker, extra_data={"q": "kept"})
    assert log.flush(5)

    rows = _stored(test_engine, log_marker)
    assert [row["message"] for row in rows] == [
        "good 1",
        "nul  in message",
        "deleted user",
        "nul in context",
        "good 2",
    ]
    assert rows[-1]["context"] == {"q": "kept"}
    assert log.dropped_total == 0


async def test_oversized_text_is_clipped_before_it_is_queued(session):
    log = DatabaseLogger()
    huge = "x" * 100_000
    try:
        raise ValueError(huge)
    except ValueError as e:
        error = e
    fields = {
        "headers": {"cookie": huge},
        "user_agent": huge,
        "endpoint": huge,
        "status_code": 500,
        "path": "/api/genes",
    }
    log.enqueue("ERROR", huge, "test", extra_data=fields, error=error)
    log.enqueue("INFO", "many keys", "test", extra_data={f"key {i}": i for i in range(50_000)})
    log.enqueue("INFO", "short", "test", extra_data={"a": [1, {"b": None}]})
    assert log.flush(5)

    big, many, short = session.rows
    assert sum(len(v) for v in big.values() if isinstance(v, str)) < 50_000
    assert len(many["context"]) < 20_000
    context = json.loads(big["context"])  # still valid JSON with its short values intact
    assert context["status_code"] == 500
    assert context["path"] == "/api/genes"
    assert context["context_truncated"] is True
    assert context["headers"].startswith('{"cookie": "xxx')
    assert json.loads(short["context"]) == {"a": [1, {"b": None}]}


async def test_clipped_stack_trace_keeps_the_failing_line(session):
    def recurse(depth):
        if depth == 0:
            raise ValueError("the cause")
        try:
            recurse(depth - 1)
        except ValueError as e:
            raise ValueError("w" * 1000) from e if depth > 1 else ValueError("the last one")

    log = DatabaseLogger()
    try:
        recurse(40)
    except ValueError as e:
        log.enqueue("ERROR", "failed", "test", error=e)
    assert log.flush(5)
    trace = session.rows[0]["stack_trace"]
    assert len(trace) < 10_000
    assert trace.endswith("w" * 100 + "\n")
