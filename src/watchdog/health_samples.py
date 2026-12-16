"""Health-sample record and pure uptime/coverage/restart math (T03).

A sample is one container's observed state at a point in time. ``restarts``
is the cumulative RestartCount observed at that moment (Docker inspect), so
restart *events* are derived as positive deltas between consecutive samples;
a counter decrease means the container was recreated and only the new
counter's value counts from there.

Missing intervals are unknown, never healthy: time before the first sample,
after the last sample, or in an ``unknown``-state segment contributes to
neither healthy nor known seconds.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

HEALTHY = "healthy"
UNHEALTHY = "unhealthy"
UNKNOWN = "unknown"
STATES = frozenset({HEALTHY, UNHEALTHY, UNKNOWN})


@dataclass(frozen=True)
class HealthSample:
    service: str
    state: str
    ts: float
    restarts: int = 0

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"invalid health state: {self.state!r}")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "HealthSample":
        return cls(
            service=str(data["service"]),
            state=str(data["state"]),
            ts=float(data["ts"]),
            restarts=int(data.get("restarts", 0)),
        )


def state_from_docker(state: str, health_status: str | None = None) -> str:
    """Map Docker container state (+ healthcheck status) to a sample state.

    A paused container is unhealthy, not skipped: it is running nothing.
    Unknown/transitional states stay unknown rather than guessing healthy.
    """
    normalized = (state or "").strip().lower()
    if normalized == "running":
        if (health_status or "").strip().lower() == "unhealthy":
            return UNHEALTHY
        return HEALTHY
    if normalized in {"paused", "restarting", "exited", "dead", "created", "removing"}:
        return UNHEALTHY
    return UNKNOWN


def uptime(
    samples: list[HealthSample],
    window_start: float,
    window_end: float,
) -> dict:
    """Compute uptime/coverage/restarts for one service over a window."""
    window = window_end - window_start
    result = {
        "uptime_ratio": None,
        "coverage_ratio": 0.0,
        "healthy_seconds": 0.0,
        "known_seconds": 0.0,
        "restarts": 0,
        "samples": 0,
    }
    if window <= 0:
        return result

    # Sort by ts; on duplicate ts keep the last sample seen for that instant.
    by_ts: dict[float, HealthSample] = {}
    for sample in samples:
        by_ts[sample.ts] = sample
    ordered = [by_ts[ts] for ts in sorted(by_ts)]

    healthy_seconds = 0.0
    known_seconds = 0.0
    restarts = 0
    previous: HealthSample | None = None
    in_window = 0
    for index, sample in enumerate(ordered):
        if window_start <= sample.ts < window_end:
            in_window += 1
            if previous is not None:
                delta = sample.restarts - previous.restarts
                if delta > 0:
                    restarts += delta
                elif delta < 0:
                    # Counter decrease = container recreated; count only what
                    # the new counter has accumulated since recreation.
                    restarts += sample.restarts
        seg_start = max(sample.ts, window_start)
        next_ts = ordered[index + 1].ts if index + 1 < len(ordered) else window_end
        seg_end = min(next_ts, window_end)
        if seg_end > seg_start and sample.state in (HEALTHY, UNHEALTHY):
            duration = seg_end - seg_start
            known_seconds += duration
            if sample.state == HEALTHY:
                healthy_seconds += duration
        previous = sample

    result["healthy_seconds"] = healthy_seconds
    result["known_seconds"] = known_seconds
    result["coverage_ratio"] = known_seconds / window
    result["uptime_ratio"] = healthy_seconds / known_seconds if known_seconds > 0 else None
    result["restarts"] = restarts
    result["samples"] = in_window
    return result
