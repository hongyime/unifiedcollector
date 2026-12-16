"""T03: pure health-sample uptime/coverage/restart math on canned sequences."""

import pytest

from src.watchdog.health_samples import (
    HEALTHY,
    UNHEALTHY,
    UNKNOWN,
    HealthSample,
    state_from_docker,
    uptime,
)


def _s(ts, state=HEALTHY, restarts=0, service="svc"):
    return HealthSample(service=service, state=state, ts=float(ts), restarts=restarts)


def test_all_healthy_full_coverage():
    result = uptime([_s(0), _s(50)], 0, 100)
    assert result["uptime_ratio"] == 1.0
    assert result["coverage_ratio"] == 1.0
    assert result["healthy_seconds"] == 100
    assert result["restarts"] == 0
    assert result["samples"] == 2


def test_mixed_states_exact_ratio():
    samples = [_s(0), _s(30, UNHEALTHY), _s(60), _s(90)]
    result = uptime(samples, 0, 100)
    assert result["healthy_seconds"] == 70
    assert result["known_seconds"] == 100
    assert result["uptime_ratio"] == 0.7
    assert result["coverage_ratio"] == 1.0


def test_unknown_segment_is_neither_healthy_nor_known():
    samples = [_s(0), _s(40, UNKNOWN), _s(80)]
    result = uptime(samples, 0, 100)
    assert result["known_seconds"] == 60
    assert result["healthy_seconds"] == 60
    assert result["uptime_ratio"] == 1.0
    assert result["coverage_ratio"] == 0.6


def test_missing_coverage_before_first_and_after_last():
    result = uptime([_s(20), _s(40)], 0, 100)
    # Known: 20->40 (20s) + 40->100 (60s, last sample extends to window end).
    assert result["known_seconds"] == 80
    assert result["coverage_ratio"] == 0.8


def test_no_samples_is_zero_coverage_not_perfect_uptime():
    result = uptime([], 0, 100)
    assert result["uptime_ratio"] is None
    assert result["coverage_ratio"] == 0.0
    assert result["samples"] == 0


def test_samples_clipped_to_window():
    result = uptime([_s(-50), _s(10, UNHEALTHY)], 0, 100)
    # -50 healthy segment clipped to [0,10); unhealthy [10,100).
    assert result["healthy_seconds"] == 10
    assert result["known_seconds"] == 100
    assert result["uptime_ratio"] == 0.1
    assert result["samples"] == 1  # only the ts=10 sample is inside the window


def test_restart_events_are_positive_counter_deltas():
    samples = [_s(0, restarts=0), _s(10, restarts=0), _s(20, restarts=1), _s(30, restarts=3)]
    result = uptime(samples, 0, 40)
    assert result["restarts"] == 3


def test_counter_reset_by_recreation_counts_new_counter_only():
    samples = [_s(0, restarts=5), _s(10, restarts=0), _s(20, restarts=2)]
    result = uptime(samples, 0, 30)
    # 5->0 is a recreation (counts the new 0), then 0->2 counts 2.
    assert result["restarts"] == 2


def test_first_sample_restarts_are_baseline_not_events():
    result = uptime([_s(0, restarts=7), _s(10, restarts=7)], 0, 20)
    assert result["restarts"] == 0


def test_duplicate_ts_keeps_last_sample():
    result = uptime([_s(0), _s(0, UNHEALTHY)], 0, 100)
    assert result["uptime_ratio"] == 0.0
    assert result["samples"] == 1


def test_invalid_state_rejected():
    with pytest.raises(ValueError):
        HealthSample(service="svc", state="fine", ts=0.0)


def test_dict_roundtrip():
    sample = _s(12, UNHEALTHY, restarts=3)
    assert HealthSample.from_dict(sample.to_dict()) == sample


@pytest.mark.parametrize(
    ("state", "health", "expected"),
    [
        ("running", None, "healthy"),
        ("running", "healthy", "healthy"),
        ("running", "starting", "healthy"),
        ("running", "unhealthy", "unhealthy"),
        ("paused", None, "unhealthy"),
        ("restarting", None, "unhealthy"),
        ("exited", None, "unhealthy"),
        ("dead", None, "unhealthy"),
        ("created", None, "unhealthy"),
        ("removing", None, "unhealthy"),
        ("", None, "unknown"),
        ("mystery", None, "unknown"),
    ],
)
def test_state_from_docker(state, health, expected):
    assert state_from_docker(state, health) == expected
