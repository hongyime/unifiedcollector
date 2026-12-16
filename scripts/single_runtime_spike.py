"""Single-runtime consolidation spike harness (T19, gate report, no cutover).

Measures the current split-runtime baseline (container RSS via
docker stats) and probes the supervised model — one supervisor process
with per-source child-process isolation — for stall isolation: kill one
child mid-run and verify siblings keep heartbeating. The full ticket
acceptance is a 7-day parallel run against fixture/staging targets with
freshness-vs-baseline and DB-connection thresholds; that run is
time-gated beyond a single session, so this harness emits the baseline,
the short-probe isolation result, and an explicit NO-GO-until-7-day-run
verdict rather than pretending the long run happened.

Usage: python scripts/single_runtime_spike.py [--write-report PATH]
Production compose is never modified by this spike.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASELINE_CONTAINERS = (
    "unifiedcollector_collector_profiles",
    "unifiedcollector_collector_website",
    "unifiedcollector_collector_search",
)
SPIKE_SOURCES = ("profiles-fixture", "website-fixture", "search-fixture")

_WORKER_CODE = """
import sys, time
name, heartbeat = sys.argv[1], sys.argv[2]
from pathlib import Path
while True:
    Path(heartbeat).write_text(f"{name} {time.time():.3f}")
    time.sleep(0.2)
"""


def parse_docker_stats_line(line: str) -> dict | None:
    """Parse one `docker stats --format json` line -> {name, mem_mb}."""
    try:
        row = json.loads(line)
    except Exception:
        return None
    mem = str(row.get("MemUsage") or "")
    current = mem.split("/")[0].strip()
    try:
        if current.endswith("GiB"):
            mb = float(current[:-3]) * 1024
        elif current.endswith("MiB"):
            mb = float(current[:-3])
        elif current.endswith("KiB"):
            mb = float(current[:-3]) / 1024
        else:
            mb = float(current.rstrip("B")) / (1024 * 1024)
    except ValueError:
        return None
    return {"name": row.get("Name", ""), "mem_mb": round(mb, 1)}


def measure_baseline(containers=BASELINE_CONTAINERS) -> dict:
    proc = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", *containers],
        capture_output=True, text=True, timeout=60,
    )
    rows = [parse_docker_stats_line(line) for line in proc.stdout.splitlines()]
    rows = [r for r in rows if r]
    return {
        "containers": rows,
        "total_mem_mb": round(sum(r["mem_mb"] for r in rows), 1),
        "measured": bool(rows),
    }


def _rss_mb(pid: int) -> float:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except Exception:
        return 0.0
    return 0.0


def probe_isolation(sources=SPIKE_SOURCES, *, warmup: float = 1.5, observe: float = 2.0) -> dict:
    """Spawn one child per source under this supervisor; kill one; siblings must continue."""
    tmp = Path(tempfile.mkdtemp(prefix="uc-spike-"))
    procs: dict[str, subprocess.Popen] = {}
    heartbeats: dict[str, Path] = {}
    try:
        for name in sources:
            hb = tmp / f"{name}.heartbeat"
            heartbeats[name] = hb
            procs[name] = subprocess.Popen(
                [sys.executable, "-c", _WORKER_CODE, name, str(hb)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        time.sleep(warmup)
        baseline_rss = round(sum(_rss_mb(p.pid) for p in procs.values()), 1)
        ticks_before = {n: hb.read_text() if hb.exists() else "" for n, hb in heartbeats.items()}

        victim = sources[0]
        procs[victim].terminate()
        procs[victim].wait(timeout=10)
        time.sleep(observe)

        survivors = [n for n in sources if n != victim]
        continued = {
            n: (heartbeats[n].exists() and heartbeats[n].read_text() != ticks_before[n])
            for n in survivors
        }
        victim_stopped = procs[victim].poll() is not None
        return {
            "spike_rss_mb_children": baseline_rss,
            "victim": victim,
            "victim_stopped": victim_stopped,
            "survivors_continued": continued,
            "isolation_ok": victim_stopped and all(continued.values()),
        }
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in procs.values():
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()


def evaluate_thresholds(baseline: dict, probe: dict) -> dict:
    """Ticket thresholds: freshness within 10% (needs 7-day run), conns <100, isolation."""
    return {
        "freshness_within_10pct": {
            "status": "not_measured",
            "detail": "requires the 7-day parallel run; short probe cannot measure freshness",
        },
        "peak_conns_lt_100": {
            "status": "not_measured",
            "detail": "requires the 7-day parallel run under real targets",
        },
        "stall_isolation": {
            "status": "pass" if probe.get("isolation_ok") else "fail",
            "detail": f"victim={probe.get('victim')} continued={probe.get('survivors_continued')}",
        },
        "baseline_mem_mb": baseline.get("total_mem_mb"),
        "spike_children_mem_mb": probe.get("spike_rss_mb_children"),
    }


def build_report(baseline: dict, probe: dict) -> str:
    thresholds = evaluate_thresholds(baseline, probe)
    lines = [
        "# Single-runtime consolidation spike — gate report (T19)",
        "",
        "Production compose unchanged by this spike. Short-probe harness only:",
        "the ticket's 7-day parallel run (freshness within 10% of baseline,",
        "peak conns < 100) is time-gated beyond one session and is NOT claimed.",
        "",
        f"Baseline (current split, docker stats): {baseline.get('total_mem_mb')} MiB "
        f"across {len(baseline.get('containers') or [])} containers",
        "",
        "| container | mem MiB |",
        "|---|---|",
    ]
    for row in baseline.get("containers") or []:
        lines.append(f"| {row['name']} | {row['mem_mb']} |")
    lines += [
        "",
        f"Spike probe: children RSS {probe.get('spike_rss_mb_children')} MiB; "
        f"victim `{probe.get('victim')}` stopped={probe.get('victim_stopped')}; "
        f"survivors continued={probe.get('survivors_continued')}",
        "",
        "## Thresholds",
        "",
        "| threshold | status | detail |",
        "|---|---|---|",
    ]
    for name, result in thresholds.items():
        if isinstance(result, dict):
            lines.append(f"| {name} | {result['status']} | {result['detail']} |")
    lines += [
        "",
        "## Verdict",
        "",
        "**NO-GO for cutover yet** — stall isolation holds in the short probe, but",
        "freshness and connection-count thresholds require the 7-day parallel run",
        "with fixture/staging targets. Re-run this harness under the 7-day protocol",
        "before any consolidation decision; a GO would still need its own spec.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single-runtime spike harness (T19)")
    parser.add_argument("--write-report", default="")
    args = parser.parse_args(argv)

    baseline = measure_baseline()
    probe = probe_isolation()
    report = build_report(baseline, probe)
    if args.write_report:
        Path(args.write_report).write_text(report, encoding="utf-8")
    print(report)
    return 0 if probe.get("isolation_ok") else 1


if __name__ == "__main__":
    sys.exit(main())
