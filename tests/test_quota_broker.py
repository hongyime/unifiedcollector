"""T17: quota broker token buckets + rate-limit pins (fake clock)."""

import pytest

from src.core.quota_broker import QuotaBroker


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _broker(clock):
    return QuotaBroker(_clock=clock)


def test_bucket_exhaustion_defers_third_call_with_reason():
    clock = _Clock()
    broker = _broker(clock)
    broker.configure("github", capacity=2, refill_per_second=0)

    assert broker.try_acquire("github").allowed is True
    assert broker.try_acquire("github").allowed is True
    third = broker.try_acquire("github")
    assert third.allowed is False
    assert third.reason == "quota_exhausted"
    assert third.retry_after_seconds is None  # zero refill: no automatic retry


def test_refill_reaccumulates_over_time():
    clock = _Clock()
    broker = _broker(clock)
    broker.configure("instagram", capacity=1, refill_per_second=1.0)

    assert broker.try_acquire("instagram").allowed is True
    denied = broker.try_acquire("instagram")
    assert denied.allowed is False
    assert denied.retry_after_seconds == pytest.approx(1.0)

    clock.advance(1.0)
    assert broker.try_acquire("instagram").allowed is True


def test_partial_tokens_are_not_consumed_on_deny():
    clock = _Clock()
    broker = _broker(clock)
    broker.configure("github", capacity=2, refill_per_second=0)
    broker.try_acquire("github", cost=2)

    denied = broker.try_acquire("github", cost=1)
    assert denied.allowed is False
    assert broker.snapshot("github")["tokens"] == 0


def test_rate_limit_pin_defers_even_with_tokens_until_wait_elapses():
    clock = _Clock()
    broker = _broker(clock)
    broker.configure("github", capacity=10, refill_per_second=1.0)

    broker.record_rate_limit("github", 60)
    denied = broker.try_acquire("github")
    assert denied.allowed is False
    assert denied.reason == "rate_limited"
    assert denied.retry_after_seconds == pytest.approx(60)

    clock.advance(59)
    assert broker.try_acquire("github").allowed is False
    clock.advance(1)
    assert broker.try_acquire("github").allowed is True


def test_unconfigured_key_passes_through():
    broker = _broker(_Clock())
    result = broker.try_acquire("never-configured")
    assert result.allowed is True
    assert result.reason == "unconfigured"
    assert broker.snapshot("never-configured") is None


def test_record_rate_limit_on_unconfigured_key_is_noop():
    broker = _broker(_Clock())
    broker.record_rate_limit("nope", 30)  # must not raise
    assert broker.snapshot("nope") is None


def test_configure_rejects_negative_values():
    broker = _broker(_Clock())
    with pytest.raises(ValueError):
        broker.configure("x", capacity=-1, refill_per_second=0)
