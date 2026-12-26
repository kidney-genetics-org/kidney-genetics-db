"""Redis dying, hanging or returning must not break requests or freeze the event loop."""

import socket
import threading
import time

import pytest
from fastapi.testclient import TestClient
from limits import parse
from limits.strategies import FixedWindowRateLimiter

from app.core import rate_limit
from app.core.rate_limit import RedisWithFallbackStorage, limiter

ITEM = parse("3/minute")


class _FakeRedis:
    """A TCP server that answers like Redis, or accepts and stays silent (a hung Redis)."""

    def __init__(self, port: int = 0) -> None:
        self.hang = False
        self.count = 0
        self._sock = socket.create_server(("127.0.0.1", port))
        self.port = self._sock.getsockname()[1]
        self._conns: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            while data := conn.recv(65536):
                if self.hang:
                    continue
                for command in (b"EVALSHA", b"GET", b"TTL", b"CLIENT"):
                    if command in data:
                        break
                if command == b"EVALSHA":
                    self.count += 1
                    conn.sendall(b":%d\r\n" % self.count)
                elif command == b"GET":
                    value = str(self.count).encode()
                    conn.sendall(b"$%d\r\n%s\r\n" % (len(value), value))
                elif command == b"TTL":
                    conn.sendall(b":30\r\n")
                else:  # CLIENT SETINFO ×2 are pipelined on connect
                    conn.sendall(b"+OK\r\n" * data.count(b"SETINFO"))
        except OSError:
            pass

    def close(self) -> None:
        self._sock.shutdown(socket.SHUT_RDWR)  # wakes accept(), which would serve one more client
        self._sock.close()
        for conn in self._conns:
            conn.close()
        self.port = 0


@pytest.fixture
def redis_server():
    server = _FakeRedis()
    yield server
    if server.port:
        server.close()


def _storage(port: int) -> RedisWithFallbackStorage:
    return RedisWithFallbackStorage(f"fallback+redis://127.0.0.1:{port}/0")


@pytest.fixture
def use_storage(monkeypatch, disable_rate_limits):
    """Put a storage behind the app's limiter and switch the limiter on."""

    def _use(storage):
        monkeypatch.setattr(limiter, "_storage", storage)
        monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
        monkeypatch.setattr(limiter, "enabled", True)

    return _use


def test_healthy_redis_is_used(redis_server):
    storage = _storage(redis_server.port)
    strategy = FixedWindowRateLimiter(storage)
    assert [strategy.hit(ITEM, "a") for _ in range(4)] == [True, True, True, False]
    assert redis_server.count == 4
    assert storage.redis_down is False


def test_hung_redis_costs_one_short_wait_then_counts_in_memory(redis_server):
    storage = _storage(redis_server.port)
    strategy = FixedWindowRateLimiter(storage)
    assert strategy.hit(ITEM, "a")
    redis_server.hang = True

    started = time.monotonic()
    results = [strategy.hit(ITEM, "a") for _ in range(50)]
    for _ in range(50):
        strategy.get_window_stats(ITEM, "a")
    assert time.monotonic() - started < 1.0  # one socket timeout, not one per request
    assert results == [True] * 3 + [False] * 47  # still limited


def test_redis_dying_between_the_hit_and_the_headers(redis_server):
    storage = _storage(redis_server.port)
    strategy = FixedWindowRateLimiter(storage)
    assert strategy.hit(ITEM, "a")
    redis_server.close()
    reset, remaining = strategy.get_window_stats(ITEM, "a")
    assert remaining == 3 and reset > 0


def test_recovers_without_a_restart(redis_server, monkeypatch):
    monkeypatch.setattr(rate_limit, "_REDIS_PROBE_SECONDS", 0.05)
    storage = _storage(redis_server.port)
    redis_server.hang = True
    assert FixedWindowRateLimiter(storage).hit(ITEM, "a")
    assert storage.redis_down is True

    redis_server.hang = False
    deadline = time.monotonic() + 5
    while storage.redis_down and time.monotonic() < deadline:
        time.sleep(0.02)
    assert storage.redis_down is False


def test_login_answers_while_redis_is_unreachable(use_storage):
    from app.main import app

    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    use_storage(_storage(port))
    client = TestClient(app)
    form = {"username": "nobody", "password": "wrong"}
    statuses = [client.post("/api/auth/login", data=form).status_code for _ in range(6)]
    assert statuses == [401] * 5 + [429]


def test_app_storage_keeps_redis_as_primary_even_if_it_was_down_at_import(monkeypatch):
    monkeypatch.setattr(rate_limit.settings, "REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(rate_limit.settings, "REDIS_RATE_LIMIT_DB", 7)
    assert rate_limit._get_storage_uri() == "redis://127.0.0.1:1/7"
