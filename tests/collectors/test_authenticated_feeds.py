from __future__ import annotations

import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.collectors import pinterest, snapchat
from src.collectors.snapchat import _PublicPageHttpError


@pytest.mark.asyncio
async def test_pinterest_feed_failure_does_not_block_existing_native_targets(monkeypatch):
    collector = pinterest.PinterestCollector()
    collector.pool = MagicMock()
    collector._refresh_own_following_edges = AsyncMock(return_value=0)
    collector._collect_authenticated_feed = AsyncMock(side_effect=RuntimeError("feed_auth_required"))
    monkeypatch.setattr(pinterest, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(pinterest, "claim_native_target", AsyncMock(return_value=None))

    summary = await collector.run_native_cycle()

    assert summary["following_feed_error"] == "runtimeerror"
    assert summary["for_you_feed_error"] == "runtimeerror"


@pytest.mark.asyncio
async def test_snapchat_feed_failure_does_not_block_existing_native_targets(monkeypatch):
    collector = snapchat.SnapchatCollector()
    collector.pool = MagicMock()
    collector._collect_authenticated_feeds = AsyncMock(side_effect=RuntimeError("feed_auth_required"))
    monkeypatch.setattr(snapchat, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(snapchat, "claim_native_target", AsyncMock(return_value=None))

    summary = await collector.run_native_cycle()

    assert summary["feed_error"] == "runtimeerror"


def _snap_pool_with_conn():
    conn = MagicMock()
    conn.execute = AsyncMock(return_value="INSERT 0 1")

    @asynccontextmanager
    async def _transaction():
        yield conn

    conn.transaction = MagicMock(side_effect=lambda: _transaction())

    @asynccontextmanager
    async def _acquire():
        yield conn

    pool = MagicMock()
    pool.acquire = _acquire
    pool._conn = conn
    return pool


def _snap_target(i):
    return {
        "id": i,
        "target_url": f"https://www.snapchat.com/@user{i}",
        "username": f"user{i}",
        "claim_token": f"token-{i}",
        "attempts": 1,
    }


def _snap_collector(monkeypatch):
    monkeypatch.setenv("SNAPCHAT_NATIVE_PROFILES_PER_CYCLE", "3")
    monkeypatch.setenv("SNAPCHAT_NATIVE_PROFILE_DELAY_MIN", "0")
    monkeypatch.setenv("SNAPCHAT_NATIVE_PROFILE_DELAY_MAX", "0")
    collector = snapchat.SnapchatCollector()
    collector.pool = _snap_pool_with_conn()
    collector._download_pending_snap_media = AsyncMock(return_value=0)
    collector._collect_authenticated_feeds = AsyncMock(return_value=0)
    collector._scrape_public_items = AsyncMock(return_value=("https://www.snapchat.com/@user1", []))
    return collector


@pytest.mark.asyncio
async def test_snapchat_native_cycle_claims_and_finishes_sequentially_up_to_limit(monkeypatch):
    collector = _snap_collector(monkeypatch)
    events = []
    claims = iter([_snap_target(1), _snap_target(2), _snap_target(3), None])

    async def claim(pool, source):
        events.append("claim")
        return next(claims)

    async def finish(pool, source, target_id, **kwargs):
        events.append(f"finish:{target_id}:{kwargs.get('success')}")
        return True

    monkeypatch.setattr(snapchat, "claim_native_target", AsyncMock(side_effect=claim))
    monkeypatch.setattr(snapchat, "finish_native_target", AsyncMock(side_effect=finish))
    monkeypatch.setattr(snapchat, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(snapchat, "get_dynamic_cooldown", AsyncMock(return_value=None))

    summary = await collector.run_native_cycle()

    assert summary["processed"] == 3
    assert events == [
        "claim", "finish:1:True",
        "claim", "finish:2:True",
        "claim", "finish:3:True",
    ]


@pytest.mark.asyncio
async def test_snapchat_native_cycle_stops_after_three_consecutive_timeouts(monkeypatch):
    collector = _snap_collector(monkeypatch)
    collector._scrape_public_items = AsyncMock(side_effect=RuntimeError("public_request_timeout"))
    claims = iter([_snap_target(1), _snap_target(2), _snap_target(3), _snap_target(4)])
    monkeypatch.setattr(snapchat, "claim_native_target", AsyncMock(side_effect=lambda *a, **kw: next(claims)))
    monkeypatch.setattr(snapchat, "finish_native_target", AsyncMock(return_value=True))
    monkeypatch.setattr(snapchat, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(snapchat, "get_dynamic_cooldown", AsyncMock(return_value=None))

    summary = await collector.run_native_cycle()

    assert summary["processed"] == 3
    assert snapchat.claim_native_target.await_count == 3
    assert summary["timeout_streak"] == 3


@pytest.mark.asyncio
async def test_snapchat_native_cycle_429_stops_and_records_global_cooldown(monkeypatch):
    collector = _snap_collector(monkeypatch)
    collector._scrape_public_items = AsyncMock(side_effect=_PublicPageHttpError(429, 900))
    monkeypatch.setattr(snapchat, "claim_native_target", AsyncMock(return_value=_snap_target(1)))
    monkeypatch.setattr(snapchat, "finish_native_target", AsyncMock(return_value=True))
    monkeypatch.setattr(snapchat, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(snapchat, "get_dynamic_cooldown", AsyncMock(return_value=None))
    record_cooldown = AsyncMock(return_value=MagicMock(seconds_remaining=900, streak=1))
    monkeypatch.setattr(snapchat, "record_dynamic_cooldown", record_cooldown)

    summary = await collector.run_native_cycle()

    assert summary["processed"] == 1
    assert summary["error"] == "public_http_429"
    record_cooldown.assert_awaited_once()
    kwargs = record_cooldown.await_args.kwargs
    assert kwargs["source"] == "snapchat"
    assert kwargs["scope"] == "snapchat_public"


@pytest.mark.asyncio
async def test_snapchat_native_cycle_skips_scraping_while_global_cooldown_active(monkeypatch):
    collector = _snap_collector(monkeypatch)
    monkeypatch.setattr(snapchat, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(snapchat, "claim_native_target", AsyncMock(return_value=_snap_target(1)))
    monkeypatch.setattr(snapchat, "get_dynamic_cooldown", AsyncMock(return_value=MagicMock(active=True, seconds_remaining=60)))

    summary = await collector.run_native_cycle()

    assert summary["skipped"] == "snapchat_public_cooldown"
    assert summary["processed"] == 0
    snapchat.claim_native_target.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapchat_seed_native_targets_is_throttled_to_15_minutes(monkeypatch):
    collector = _snap_collector(monkeypatch)
    collector._last_seed_at = time.monotonic() - 60
    monkeypatch.setattr(snapchat, "seed_native_targets", AsyncMock())
    monkeypatch.setattr(snapchat, "claim_native_target", AsyncMock(return_value=None))
    monkeypatch.setattr(snapchat, "get_dynamic_cooldown", AsyncMock(return_value=None))

    await collector.run_native_cycle()
    snapchat.seed_native_targets.assert_not_awaited()

    collector._last_seed_at = time.monotonic() - 901
    await collector.run_native_cycle()
    snapchat.seed_native_targets.assert_awaited_once()
