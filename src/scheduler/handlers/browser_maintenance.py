"""Browser tab maintenance recorder (Linux replacement for the PS1 loop).

The dashboard reads tmp/browser_tab_maintenance_status.json +
tmp/browser_tab_audit_result.json, previously written only by the
Windows PowerShell maintenance loop (scripts/browser-tab-maintenance*.ps1),
which never runs on this Linux host - so dashboard/analyzer saw
browser_maintenance_state=None forever. This handler performs the same
record from live CDP evidence on the scheduler cadence: fetch the tab
inventory from Chrome CDP, write the audit result, then write terminal
status (ok / cdp_unavailable / error). Fail-soft like other handlers.
"""
from __future__ import annotations

import json
import logging
import os
import time as _time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src.scheduler.handlers.base import SchedulerContext

logger = logging.getLogger(__name__)

_PLATFORM_BY_HOST = {
    "instagram.com": "instagram",
    "facebook.com": "facebook",
    "x.com": "x",
    "twitter.com": "x",
    "tiktok.com": "tiktok",
    "youtube.com": "youtube",
    "strava.com": "strava",
    "threads.net": "threads",
    "lemon8-app.com": "lemon8",
    "snapchat.com": "snapchat",
    "pinterest.com": "pinterest",
    "airbnb.com": "airbnb",
    "airbnb.com.sg": "airbnb",
    "bsky.app": "bluesky",
}


def _status_path() -> Path:
    return Path(os.getenv(
        "BROWSER_TAB_MAINTENANCE_STATUS_PATH",
        "/app/tmp/browser_tab_maintenance_status.json",
    ))


def _audit_path() -> Path:
    return Path(os.getenv(
        "BROWSER_TAB_AUDIT_RESULT_PATH",
        "/app/tmp/browser_tab_audit_result.json",
    ))


def _cdp_url() -> str:
    return (
        os.getenv("UC_CHROME_CDP_URL")
        or os.getenv("CHROME_CDP_URL")
        or "http://host.docker.internal:9223"
    ).rstrip("/")


async def _fetch_tabs(cdp_url: str) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(f"{cdp_url}/json/list")
        resp.raise_for_status()
        data = resp.json()
    return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]


def _platform_counts(tabs: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for tab in tabs:
        host = (urlparse(str(tab.get("url") or "")).hostname or "").lower()
        platform = next(
            (name for domain, name in _PLATFORM_BY_HOST.items()
             if host == domain or host.endswith("." + domain)),
            None,
        )
        if platform:
            counts[platform] = counts.get(platform, 0) + 1
    return counts


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


class BrowserMaintenanceHandler:
    """Record browser tab maintenance terminal state from live CDP."""

    name = "browser_maintenance"

    def __init__(self) -> None:
        self._last_run = 0.0
        self._interval_seconds: int | None = None

    async def should_run(self, ctx: SchedulerContext) -> bool:
        if ctx.get_env_int("BROWSER_TAB_MAINTENANCE_ENABLED", 1, min_value=0) <= 0:
            return False
        if self._interval_seconds is None:
            self._interval_seconds = ctx.get_env_int(
                "BROWSER_TAB_MAINTENANCE_INTERVAL_SECONDS", 900, min_value=60,
            )
        return _time.monotonic() - self._last_run >= self._interval_seconds

    async def run(self, ctx: SchedulerContext) -> None:
        self._last_run = _time.monotonic()
        cdp_url = _cdp_url()
        checked_at = datetime.now(timezone.utc).isoformat()
        audit_path = _audit_path()
        max_per_platform = ctx.get_env_int("UC_TAB_AUDIT_MAX_PER_PLATFORM", 12, min_value=1)
        state = "ok"
        detail = ""
        try:
            tabs = await _fetch_tabs(cdp_url)
        except Exception as exc:  # noqa: BLE001 - record terminal state, never crash scheduler
            state = "cdp_unavailable"
            detail = f"{type(exc).__name__}: {exc}"[:500]
            logger.warning("browser_maintenance CDP unavailable: %s", detail)
        else:
            counts = _platform_counts(tabs)
            over = {p: n for p, n in counts.items() if n > max_per_platform}
            budget_ok = bool(tabs) and not over
            _atomic_write_json(audit_path, {
                "tab_budget": {
                    "ok": budget_ok,
                    "counts": {"per_platform": counts, "total_pages": len(tabs)},
                },
                "checked_at": checked_at,
                "cdp_url": cdp_url,
            })
            if not budget_ok:
                state = "error"
                detail = f"tab budget exceeded: {over}" if over else "no page tabs"
        _atomic_write_json(_status_path(), {
            "state": state,
            "last_terminal_state": state,
            "checked_at": checked_at,
            "detail": detail,
            "cdp_url": cdp_url,
            "audit_result": str(audit_path),
            "pid": os.getpid(),
        })


__all__ = ["BrowserMaintenanceHandler"]
