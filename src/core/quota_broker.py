"""Cross-collector quota broker (T17): in-process per-platform token buckets.

A bucket must be explicitly configured (``configure``) before it gates
anything: unconfigured keys pass through allowed, so adopting the broker
at a call site changes no behavior until an operator sets a bucket.
Rate-limit signals are fed back via ``record_rate_limit`` which pins the
bucket until the server-provided retry instant — acquires during the pin
are deferred with reason ``rate_limited``, never silently retried.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass(frozen=True)
class AcquireResult:
    allowed: bool
    reason: str  # ok | quota_exhausted | rate_limited | unconfigured
    retry_after_seconds: float | None = None


@dataclass
class _Bucket:
    capacity: float
    refill_per_second: float
    tokens: float
    last_refill: float
    pinned_until: float = 0.0


@dataclass
class QuotaBroker:
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    _buckets: dict[str, _Bucket] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def configure(self, key: str, capacity: float, refill_per_second: float) -> None:
        if capacity < 0 or refill_per_second < 0:
            raise ValueError("capacity and refill_per_second must be >= 0")
        with self._lock:
            now = self._clock()
            self._buckets[key] = _Bucket(
                capacity=float(capacity),
                refill_per_second=float(refill_per_second),
                tokens=float(capacity),
                last_refill=now,
            )

    def _refill(self, bucket: _Bucket, now: float) -> None:
        elapsed = max(0.0, now - bucket.last_refill)
        if elapsed and bucket.refill_per_second > 0:
            bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.refill_per_second)
        bucket.last_refill = now

    def try_acquire(self, key: str, cost: float = 1.0) -> AcquireResult:
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return AcquireResult(True, "unconfigured")
            now = self._clock()
            self._refill(bucket, now)
            if now < bucket.pinned_until:
                return AcquireResult(False, "rate_limited", bucket.pinned_until - now)
            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return AcquireResult(True, "ok")
            retry_after = None
            if bucket.refill_per_second > 0:
                retry_after = (cost - bucket.tokens) / bucket.refill_per_second
            return AcquireResult(False, "quota_exhausted", retry_after)

    def record_rate_limit(self, key: str, retry_after_seconds: float) -> None:
        """Pin the bucket for the server-provided wait (429 classified by caller)."""
        if retry_after_seconds <= 0:
            return
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return
            now = self._clock()
            self._refill(bucket, now)
            bucket.pinned_until = max(bucket.pinned_until, now + retry_after_seconds)

    def snapshot(self, key: str) -> dict | None:
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return None
            self._refill(bucket, self._clock())
            return {
                "capacity": bucket.capacity,
                "tokens": bucket.tokens,
                "refill_per_second": bucket.refill_per_second,
                "pinned_until": bucket.pinned_until or None,
            }


_default_broker: QuotaBroker | None = None
_default_lock = threading.Lock()


def get_default_broker() -> QuotaBroker:
    global _default_broker
    if _default_broker is None:
        with _default_lock:
            if _default_broker is None:
                _default_broker = QuotaBroker()
    return _default_broker
