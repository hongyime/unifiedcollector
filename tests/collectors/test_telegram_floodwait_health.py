"""T10: FloodWait classified retry state — pool gate + source_health mirror."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.collectors.telegram.collector import TelegramCollector
from src.collectors.telegram.helpers import _is_flood_wait
from src.core.account_pool import AccountPool


class _CapturingConn:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))


class _StubPool:
    def __init__(self):
        self.conn = _CapturingConn()

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def _collector(pool: AccountPool, db_pool) -> TelegramCollector:
    collector = object.__new__(TelegramCollector)
    collector.account_pool = pool
    collector.pool = db_pool
    collector._history_scheduler = SimpleNamespace(flood_wait=lambda *a, **k: None)
    collector._record_history_throughput = AsyncMock()
    collector._flush_account_pool_state = AsyncMock()
    return collector


class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__(f"FloodWait {seconds}")
        self.seconds = seconds


@pytest.mark.asyncio
async def test_flood_wait_pins_account_and_records_next_retry_in_source_health():
    pool = AccountPool()
    pool.add_account("acct1", {"name": "acct1"})
    assert pool.is_available("acct1") is True

    db_pool = _StubPool()
    collector = _collector(pool, db_pool)
    worker = SimpleNamespace(worker_id=1, account=SimpleNamespace(name="acct1"), state=None)

    before = datetime.now(timezone.utc)
    with patch(
        "src.collectors.telegram.collector.record_rate_limit_event",
        new=AsyncMock(),
    ):
        await collector._handle_flood_wait(worker, FloodWaitError(120), sleep=False)
    after = datetime.now(timezone.utc)

    # Real pool gate: no reuse before the server-provided wait elapses.
    assert pool.is_available("acct1") is False
    acct = pool._accounts[0]
    assert acct.cooldown_reason == "flood-wait"
    remaining = acct.locked_until - __import__("time").monotonic()
    assert 0 < remaining <= 120

    # source_health mirror: class detail + next-retry (blocker) ≈ now+120s.
    (sql, (detail, blocker)), = db_pool.conn.calls
    assert "INSERT INTO source_health" in sql
    assert detail == "FloodWaitError 120s account=acct1"
    assert blocker.startswith("flood_wait until ")
    until = datetime.fromisoformat(blocker.removeprefix("flood_wait until "))
    assert before + timedelta(seconds=119) <= until <= after + timedelta(seconds=121)


def test_is_flood_wait_classification():
    assert _is_flood_wait(FloodWaitError(30)) is True

    class AuthKeyUnboundError(Exception):
        pass

    assert _is_flood_wait(AuthKeyUnboundError("auth")) is False
    assert _is_flood_wait(RuntimeError("boom")) is False


@pytest.mark.asyncio
async def test_flood_wait_health_record_is_best_effort_without_pool():
    pool = AccountPool()
    pool.add_account("acct1", {"name": "acct1"})
    collector = _collector(pool, None)
    worker = SimpleNamespace(worker_id=1, account=SimpleNamespace(name="acct1"), state=None)
    with patch(
        "src.collectors.telegram.collector.record_rate_limit_event",
        new=AsyncMock(),
    ):
        # Must not raise with no DB pool configured.
        await collector._handle_flood_wait(worker, FloodWaitError(60), sleep=False)
    assert pool.is_available("acct1") is False
