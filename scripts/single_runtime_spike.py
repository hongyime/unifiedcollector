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
import asyncio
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


# ── 7-day daemon mode ──────────────────────────────────────────────────────
# Supervisor spawns one DB-heartbeating child per spike source, respawns
# dead children, proves isolation with one deliberate kill, and records
# per-minute metrics (children RSS, prod DB connections, spike heartbeat
# freshness). Baseline RSS is sampled hourly via docker stats. Verdict
# mode compares spike heartbeat coverage against prod watchdog uptime
# (T04 samples) using the ticket thresholds.

_SPIKE_WORKER_CODE = """
import asyncio, os, sys
import asyncpg
async def main():
    name = sys.argv[1]
    conn = await asyncpg.connect(os.environ["SPIKE_DATABASE_URL"])
    while True:
        await conn.execute("INSERT INTO spike_heartbeats(source) VALUES($1)", name)
        await asyncio.sleep(30)
asyncio.run(main())
"""


def _common_env_values() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = Path(__file__).resolve().parent.parent / "docker/env/common.env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("POSTGRES_") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


def _dsn_for(db: str) -> str:
    env = _common_env_values()
    user = env.get("POSTGRES_USER", "collector")
    password = env.get("POSTGRES_PASSWORD", "")
    port = env.get("POSTGRES_HOST_PORT", "5500")
    return f"postgresql://{user}:{password}@127.0.0.1:{port}/{db}"


def compute_verdict(metrics: list[dict], prod_uptime_ratio: float | None, isolation_events: int) -> dict:
    """Pure verdict math over daemon metrics rows (ticket thresholds)."""
    ages = [m["spike_max_heartbeat_age_s"] for m in metrics
            if m.get("spike_max_heartbeat_age_s") is not None]
    coverage = (sum(1 for a in ages if a <= 120) / len(ages)) if ages else 0.0
    peak_conns = max((int(m.get("prod_db_conns") or 0) for m in metrics), default=0)
    freshness_ok = None
    if prod_uptime_ratio is not None:
        freshness_ok = coverage >= prod_uptime_ratio * 0.9
    return {
        "minutes_sampled": len(metrics),
        "spike_heartbeat_coverage": round(coverage, 4),
        "peak_prod_db_conns": peak_conns,
        "peak_conns_lt_100": peak_conns < 100,
        "isolation_events": isolation_events,
        "isolation_ok": isolation_events >= 1,
        "prod_uptime_ratio": prod_uptime_ratio,
        "freshness_within_10pct": freshness_ok,
        "verdict": (
            "GO"
            if (freshness_ok is True and peak_conns < 100 and isolation_events >= 1)
            else "NO-GO"
        ),
    }


def _prod_uptime_from_samples(samples_path: Path, window_start: float, window_end: float) -> float | None:
    from src.watchdog.health_samples import HealthSample, uptime as _uptime

    if not samples_path.is_file():
        return None
    grouped: dict[str, list] = {}
    for line in samples_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            sample = HealthSample.from_dict(json.loads(line))
        except Exception:
            continue
        grouped.setdefault(sample.service, []).append(sample)
    ratios = []
    for service in ("collector_profiles", "collector_website", "collector_search"):
        if service in grouped:
            ratio = _uptime(grouped[service], window_start, window_end)["uptime_ratio"]
            if ratio is not None:
                ratios.append(ratio)
    return round(sum(ratios) / len(ratios), 4) if ratios else None


async def _daemon(args) -> int:
    import signal

    import asyncpg

    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    metrics_path = log_dir / "metrics.jsonl"
    events_path = log_dir / "events.jsonl"
    spike_dsn = _dsn_for("unifiedcollector_spike")

    conn = await asyncpg.connect(spike_dsn)
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS spike_heartbeats "
        "(id BIGSERIAL PRIMARY KEY, source TEXT NOT NULL, ts TIMESTAMPTZ NOT NULL DEFAULT NOW())"
    )
    await conn.close()

    def spawn(name: str) -> subprocess.Popen:
        env = {**os.environ, "SPIKE_DATABASE_URL": spike_dsn}
        return subprocess.Popen(
            [sys.executable, "-c", _SPIKE_WORKER_CODE, name],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def log_event(obj: dict) -> None:
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**obj, "ts": time.time()}, sort_keys=True) + "\n")

    children = {name: spawn(name) for name in SPIKE_SOURCES}
    started = time.time()
    if metrics_path.is_file() and metrics_path.stat().st_size:
        first = json.loads(metrics_path.read_text(encoding="utf-8").splitlines()[0])
        started = float(first["ts"])
    duration = args.duration_days * 86400
    stop = False

    def _handle(sig, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    log_event({"event": "daemon_start", "sources": list(SPIKE_SOURCES), "resumed_from": started})

    prod_conn = await asyncpg.connect(_dsn_for("unifiedcollector"))
    killed = False
    isolation_pending = False
    tick = 0
    try:
        while not stop and time.time() - started < duration:
            tick += 1
            for name, proc in list(children.items()):
                if proc.poll() is not None:
                    log_event({"event": "child_respawned", "source": name, "exit": proc.returncode})
                    children[name] = spawn(name)

            if not killed and time.time() - started > 600:
                victim = SPIKE_SOURCES[0]
                children[victim].terminate()
                try:
                    children[victim].wait(timeout=10)
                except Exception:
                    children[victim].kill()
                log_event({"event": "isolation_kill", "victim": victim})
                children[victim] = spawn(victim)
                killed = True
                isolation_pending = True

            spike_conn = await asyncpg.connect(spike_dsn)
            ages: dict[str, float | None] = {}
            for name in SPIKE_SOURCES:
                latest = await spike_conn.fetchval(
                    "SELECT max(ts) FROM spike_heartbeats WHERE source=$1", name
                )
                ages[name] = (time.time() - latest.timestamp()) if latest else None
            await spike_conn.close()

            try:
                prod_conns = await prod_conn.fetchval("SELECT count(*) FROM pg_stat_activity")
            except Exception:
                prod_conn = await asyncpg.connect(_dsn_for("unifiedcollector"))
                prod_conns = await prod_conn.fetchval("SELECT count(*) FROM pg_stat_activity")

            known_ages = [a for a in ages.values() if a is not None]
            row = {
                "ts": time.time(),
                "children_rss_mb": round(sum(_rss_mb(p.pid) for p in children.values()), 1),
                "prod_db_conns": int(prod_conns or 0),
                "spike_max_heartbeat_age_s": round(max(known_ages), 1) if known_ages else None,
                "baseline_mem_mb": (
                    measure_baseline()["total_mem_mb"] if tick % 60 == 1 else None
                ),
            }
            if isolation_pending and all(
                ages[n] is not None and ages[n] <= 180
                for n in SPIKE_SOURCES[1:]
            ):
                row["isolation_event"] = True
                isolation_pending = False
                log_event({"event": "isolation_confirmed"})
            with metrics_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")

            for _ in range(60):
                if stop or time.time() - started >= duration:
                    break
                time.sleep(1)
    finally:
        for proc in children.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in children.values():
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        await prod_conn.close()
        log_event({"event": "daemon_stop", "elapsed_s": round(time.time() - started, 1)})

    if time.time() - started >= duration:
        return _verdict(args)
    return 0


def _verdict(args) -> int:
    log_dir = Path(args.log_dir)
    metrics_path = log_dir / "metrics.jsonl"
    events_path = log_dir / "events.jsonl"
    metrics = []
    if metrics_path.is_file():
        for line in metrics_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                metrics.append(json.loads(line))
    isolation_events = 0
    if events_path.is_file():
        for line in events_path.read_text(encoding="utf-8").splitlines():
            if '"isolation_confirmed"' in line:
                isolation_events += 1
    prod_uptime = None
    if metrics:
        prod_uptime = _prod_uptime_from_samples(
            Path(args.watchdog_samples), float(metrics[0]["ts"]), float(metrics[-1]["ts"])
        )
    verdict = compute_verdict(metrics, prod_uptime, isolation_events)
    print(json.dumps(verdict, indent=2, sort_keys=True))
    if args.write_report:
        Path(args.write_report).write_text(
            "# T19 spike verdict\n\n```json\n"
            + json.dumps(verdict, indent=2, sort_keys=True)
            + "\n```\n",
            encoding="utf-8",
        )
    return 0 if verdict["verdict"] == "GO" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single-runtime spike harness (T19)")
    parser.add_argument("--write-report", default="")
    parser.add_argument("--daemon", action="store_true", help="run the supervised 7-day measurement loop")
    parser.add_argument("--verdict", action="store_true", help="compute verdict from recorded daemon metrics")
    parser.add_argument("--log-dir", default="/tmp/opencode/t19-spike")
    parser.add_argument("--duration-days", type=float, default=7.0)
    parser.add_argument("--watchdog-samples", default="tmp/watchdog_health_samples.jsonl")
    args = parser.parse_args(argv)

    if args.verdict:
        return _verdict(args)
    if args.daemon:
        return asyncio.run(_daemon(args))

    baseline = measure_baseline()
    probe = probe_isolation()
    report = build_report(baseline, probe)
    if args.write_report:
        Path(args.write_report).write_text(report, encoding="utf-8")
    print(report)
    return 0 if probe.get("isolation_ok") else 1


if __name__ == "__main__":
    sys.exit(main())
