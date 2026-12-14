"""Periodic auto-seed of collection_targets from collected social_users."""
from __future__ import annotations

import logging
import time as _time

from src.core.auto_target_seed import run_auto_seed
from src.scheduler.handlers.base import SchedulerContext

logger = logging.getLogger(__name__)


class AutoTargetSeedHandler:
    name = "auto_target_seed"

    def __init__(self) -> None:
        self._last_run = 0.0
        self._interval_seconds: int | None = None

    async def should_run(self, ctx: SchedulerContext) -> bool:
        if ctx.get_env_int("AUTO_SEED_ENABLED", 1, min_value=0) <= 0:
            return False
        if self._interval_seconds is None:
            self._interval_seconds = ctx.get_env_int(
                "AUTO_SEED_INTERVAL_SECONDS", 1800, min_value=300,
            )
        return _time.monotonic() - self._last_run >= self._interval_seconds

    async def run(self, ctx: SchedulerContext) -> None:
        self._last_run = _time.monotonic()
        limit = min(1000, ctx.get_env_int("AUTO_SEED_PER_SOURCE", 200, min_value=1))
        try:
            counts = await run_auto_seed(ctx.pool, per_source_limit=limit)
            if any(counts.values()):
                logger.info("auto_target_seed seeded=%s", counts)
        except Exception:
            logger.warning("auto_target_seed failed", exc_info=True)


__all__ = ["AutoTargetSeedHandler"]
