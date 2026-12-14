"""Unit tests for auto_target_seed with a fake asyncpg pool."""
from src.core.auto_target_seed import SOURCE_PRIORITY, run_auto_seed


class _FakeTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def transaction(self):
        return _FakeTx()

    async def execute(self, query, *args):
        self.calls.append((query, args))
        return "OK"

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.results.get(args[0], 0)


class _FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _FakeAcquire(self.conn)


async def test_run_auto_seed_counts_from_fetchval():
    conn = _FakeConn({"instagram": 3, "tiktok": 2})
    counts = await run_auto_seed(_FakePool(conn), dry_run=True, per_source_limit=10)
    assert counts["instagram"] == 3
    assert counts["tiktok"] == 2
    assert counts["github"] == 0
    # Dry-run must not INSERT.
    assert all("INSERT INTO collection_targets" not in q for q, _ in conn.calls)


async def test_priority_order_matches_operator_ranking():
    assert SOURCE_PRIORITY["instagram"] > SOURCE_PRIORITY["strava"] > SOURCE_PRIORITY["tiktok"]
