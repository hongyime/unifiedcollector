"""WaPairingAlertHandler — alert when a WhatsApp bridge sits in QR pairing.

Complements BridgeUnpairedAlertHandler, which keys off decrypt-deferral
rate_limit_events: a bridge can wait for a QR scan indefinitely without a
single decrypt deferral firing (no encrypted backlog on that slot), so the
outage was invisible until someone eyeballed bridge logs (2026-12-16 triage:
bridge-2 in awaiting_scan, QR looping on 408 expiry). This handler probes
bridge /health directly, tracks how long each bridge has continuously needed
pairing, and alerts once per episode after the threshold.

Cadence: probe at most every ``WA_PAIRING_ALERT_PROBE_INTERVAL_SECONDS``
(default 60, min 10). Threshold: ``WA_PAIRING_ALERT_AFTER_SECONDS`` (default
1800 = 30 min, min 0). Re-pairing stays operator-only; this handler never
restarts or re-pairs anything.
"""
from __future__ import annotations

import logging
import time as _time
from typing import Any

from src.scheduler.handlers.base import SchedulerContext

logger = logging.getLogger(__name__)

_QR_WAITING_STATUSES = {
    "awaiting_scan",
    "connecting_unpaired",
    "pairing",
    "qr",
    "qr_expired",
    "refreshing_qr",
    "waiting_for_fresh_qr",
    "needs_scan",
    "scan_required",
    "unpaired",
}


def _bridge_ready(state: dict[str, Any]) -> bool:
    return (
        state.get("whatsapp_ready") is True
        or state.get("ready") is True
        or state.get("connected") is True
    ) and state.get("rabbitmq_deliverable") is not False


def _bridge_needs_pairing(state: dict[str, Any]) -> bool:
    if not state.get("ok") or _bridge_ready(state):
        return False
    return bool(
        state.get("needs_scan") is True
        or state.get("qr_available") is True
        or str(state.get("status") or "").lower() in _QR_WAITING_STATUSES
    )


class WaPairingAlertHandler:
    """Alert once per episode when a bridge slot waits for QR pairing too long."""

    name = "wa_pairing_alert"

    def __init__(self) -> None:
        self._first_seen: dict[str, float] = {}
        self._alerted: set[str] = set()
        self._last_probe: float = float("-inf")
        self._now = _time.monotonic

    async def should_run(self, ctx: SchedulerContext) -> bool:
        interval = ctx.get_env_int(
            "WA_PAIRING_ALERT_PROBE_INTERVAL_SECONDS", 60, min_value=10,
        )
        return self._now() - self._last_probe >= interval

    async def run(self, ctx: SchedulerContext) -> None:
        self._last_probe = self._now()
        threshold = ctx.get_env_int(
            "WA_PAIRING_ALERT_AFTER_SECONDS", 1800, min_value=0,
        )
        timeout = ctx.get_env_int(
            "WA_PAIRING_ALERT_TIMEOUT_SECONDS", 4, min_value=1,
        )
        try:
            from src.core.whatsapp_bridge_health import fetch_whatsapp_bridge_health

            states = await fetch_whatsapp_bridge_health(timeout=timeout)
        except Exception:
            logger.debug("wa_pairing probe failed", exc_info=True)
            return

        now = self._now()
        waiting: list[str] = []
        for index, state in enumerate(states):
            bridge = str(state.get("bridge") or state.get("session_name") or index + 1)
            if _bridge_needs_pairing(state):
                first_seen = self._first_seen.setdefault(bridge, now)
                if now - first_seen >= threshold and bridge not in self._alerted:
                    waiting.append(bridge)
            else:
                self._first_seen.pop(bridge, None)
                self._alerted.discard(bridge)

        if not waiting:
            return
        try:
            from src.notifications import telegram as tg

            await tg.send(
                "⚠️ <b>WhatsApp bridge waiting for QR pairing</b>\n"
                f"Bridge slot(s) {', '.join(sorted(waiting))} have needed a scan "
                f"for over {threshold // 60} min.\n"
                "That WhatsApp account is not collecting. Scan the QR from the "
                "dashboard link page to re-pair it."
            )
        except Exception:
            logger.warning("wa_pairing alert send failed", exc_info=True)
            return
        # Only mark alerted after a successful send so a failed send retries
        # on the next probe instead of swallowing the episode.
        self._alerted.update(waiting)
        logger.info("wa_pairing alert sent (bridges=%s)", ",".join(sorted(waiting)))


__all__ = ["WaPairingAlertHandler"]
