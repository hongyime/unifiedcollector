"""Tests for WaPairingAlertHandler — persistent QR-pairing alert (T12).

Scenarios (simulated clock):
  S1: bridge waiting below threshold -> no alert; past threshold -> one alert.
  S2: same episode does not re-alert; recovery clears the episode.
  S3: all bridges ready -> never alerts, no episode state retained.
  S4: should_run throttles probes to the configured interval.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _make_ctx(*, threshold: int = 1800, probe_interval: int = 60):
    from src.scheduler.handlers.base import SchedulerContext

    def _get_env_int(name: str, default: int, *, min_value: int = 0) -> int:
        mapping = {
            "WA_PAIRING_ALERT_AFTER_SECONDS": threshold,
            "WA_PAIRING_ALERT_PROBE_INTERVAL_SECONDS": probe_interval,
            "WA_PAIRING_ALERT_TIMEOUT_SECONDS": 4,
        }
        return max(min_value, mapping.get(name, default))

    ctx = MagicMock(spec=SchedulerContext)
    ctx.get_env_int = _get_env_int
    ctx.pool = None
    return ctx


def _ready(bridge: str) -> dict:
    return {"bridge": bridge, "ok": True, "whatsapp_ready": True,
            "connected": True, "rabbitmq_deliverable": True, "status": "ready"}


def _awaiting(bridge: str) -> dict:
    return {"bridge": bridge, "ok": True, "whatsapp_ready": False,
            "connected": False, "rabbitmq_deliverable": True,
            "status": "awaiting_scan", "needs_scan": True, "qr_available": True}


def _handler(clock: list[float]):
    from src.scheduler.handlers.wa_pairing_alert import WaPairingAlertHandler

    handler = WaPairingAlertHandler()
    handler._now = lambda: clock[0]
    return handler


async def _run(handler, ctx, states):
    with patch(
        "src.core.whatsapp_bridge_health.fetch_whatsapp_bridge_health",
        new=AsyncMock(return_value=states),
    ), patch("src.notifications.telegram.send", new=AsyncMock()) as send:
        await handler.run(ctx)
    return send


@pytest.mark.asyncio
async def test_alerts_once_after_threshold_not_before():
    clock = [1000.0]
    handler = _handler(clock)
    ctx = _make_ctx(threshold=1800)
    states = [_ready("1"), _awaiting("2")]

    send = await _run(handler, ctx, states)
    send.assert_not_awaited()

    clock[0] = 2799.0  # 1799s waiting — still below threshold
    send = await _run(handler, ctx, states)
    send.assert_not_awaited()

    clock[0] = 2800.0  # exactly 1800s — threshold reached
    send = await _run(handler, ctx, states)
    send.assert_awaited_once()
    text = send.await_args.args[0]
    assert "bridge waiting for QR pairing" in text
    assert "2" in text


@pytest.mark.asyncio
async def test_same_episode_does_not_realert_and_recovery_resets():
    clock = [0.0]
    handler = _handler(clock)
    ctx = _make_ctx(threshold=60)
    waiting = [_ready("1"), _awaiting("2")]

    await _run(handler, ctx, waiting)
    clock[0] = 120.0
    send = await _run(handler, ctx, waiting)
    send.assert_awaited_once()

    clock[0] = 240.0  # same episode — no second alert
    send = await _run(handler, ctx, waiting)
    send.assert_not_awaited()

    clock[0] = 300.0  # bridge paired again — episode cleared
    await _run(handler, ctx, [_ready("1"), _ready("2")])
    assert handler._first_seen == {}
    assert handler._alerted == set()

    clock[0] = 360.0  # new episode starts fresh: below threshold, no alert
    send = await _run(handler, ctx, waiting)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_ready_never_alerts():
    clock = [5000.0]
    handler = _handler(clock)
    ctx = _make_ctx(threshold=0)
    send = await _run(handler, ctx, [_ready("1"), _ready("2")])
    send.assert_not_awaited()
    assert handler._first_seen == {}


@pytest.mark.asyncio
async def test_bridge1_waiting_alerts_just_like_bridge2():
    clock = [0.0]
    handler = _handler(clock)
    ctx = _make_ctx(threshold=1800)
    states = [_awaiting("1"), _ready("2")]

    send = await _run(handler, ctx, states)
    send.assert_not_awaited()

    clock[0] = 1800.0
    send = await _run(handler, ctx, states)
    send.assert_awaited_once()
    assert "slot(s) 1 have needed a scan" in send.await_args.args[0]


@pytest.mark.asyncio
async def test_both_bridges_waiting_alert_names_both():
    clock = [0.0]
    handler = _handler(clock)
    ctx = _make_ctx(threshold=0)
    send = await _run(handler, ctx, [_awaiting("1"), _awaiting("2")])
    send.assert_awaited_once()
    assert "slot(s) 1, 2 have needed a scan" in send.await_args.args[0]


@pytest.mark.asyncio
async def test_unreachable_bridge_is_not_a_pairing_episode():
    clock = [0.0]
    handler = _handler(clock)
    ctx = _make_ctx(threshold=0)
    down = {"bridge": "2", "ok": False, "status": "unreachable"}
    send = await _run(handler, ctx, [_ready("1"), down])
    send.assert_not_awaited()
    assert handler._first_seen == {}


@pytest.mark.asyncio
async def test_should_run_throttles_probes():
    clock = [100.0]
    handler = _handler(clock)
    ctx = _make_ctx(probe_interval=60)
    assert await handler.should_run(ctx) is True
    await _run(handler, ctx, [_ready("1"), _ready("2")])
    assert await handler.should_run(ctx) is False
    clock[0] += 60
    assert await handler.should_run(ctx) is True
