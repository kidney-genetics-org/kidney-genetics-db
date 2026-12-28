"""Endpoints that run in a worker thread must reach system_logs like the event loop does."""

from unittest.mock import MagicMock

import pytest
from fastapi.concurrency import run_in_threadpool

from app.core.logging.context import bind_context, clear_context
from app.core.logging.unified_logger import UnifiedLogger


@pytest.fixture
def log():
    logger = UnifiedLogger("app.test_worker_threads")
    logger._database_logger = MagicMock()
    return logger


async def test_a_worker_thread_queues_its_messages_with_the_request_id(log):
    bind_context(request_id="req-1")
    try:
        await run_in_threadpool(log.sync_warning, "from a def endpoint", gene_id=7)
    finally:
        clear_context()
    entry = log._database_logger.enqueue.call_args.kwargs
    assert entry["message"] == "from a def endpoint"
    assert entry["request_id"] == "req-1"
    assert entry["extra_data"]["gene_id"] == 7


def test_a_plain_script_logs_only_to_the_console(log):
    log.sync_warning("from a script")
    log._database_logger.enqueue.assert_not_called()
