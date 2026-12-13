"""T01: inventory DB pool maxima per compose service + sample live connection counts.

Scope: services on the src.db.connection.get_pool() contract (DB_POOL_MIN_SIZE /
DB_POOL_MAX_SIZE env, defaults 1/5 at src/db/connection.py), plus services with
explicit pool env or a `python -m src.` command. collector_profiles opens its
pool directly in profile_only_runner.py (max_size=4 in all-source mode).
Services matching neither rule are listed under "uncovered".

Usage:
  python scripts/pool_inventory.py --inventory-only [--compose PATH]
  DATABASE_URL=... python scripts/pool_inventory.py --samples 60 --interval 60 [--out rows.jsonl]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_MIN = 1  # src/db/connection.py DB_POOL_MIN_SIZE default
DEFAULT_MAX = 5  # src/db/connection.py DB_POOL_MAX_SIZE default
SKIP_SERVICES = {"postgres", "redis", "rabbitmq", "wa-bridge-1", "wa-bridge-2", "schema_init", "recon_egress_guard"}
OWN_POOL_MAX = {"collector_profiles": 4}  # profile_only_runner.py all-mode create_pool max_size
BUDGET_LIMIT = 160  # sigma + reserve target vs max_connections=200 (T02 enforces)

_SERVICE_RE = re.compile(r"^  ([a-z0-9_-]+):\s*$")
_POOL_RE = re.compile(r'^\s+(DB_POOL_(?:MIN|MAX)_SIZE):\s*"?([^"\n]+?)"?\s*$')
_VAR_DEFAULT_RE = re.compile(r"^\$\{[^}]*:-(\d+)\}$")
_PYTHON_CMD_RE = re.compile(r"python\s+-m\s+src\.")


def parse_pool_value(raw: str | None, default: int) -> tuple[int, str]:
    if raw is None:
        return default, "default"
    raw = raw.strip()
    if raw.isdigit():
        return int(raw), "explicit"
    m = _VAR_DEFAULT_RE.match(raw)
    if m:
        return int(m.group(1)), "var-default"
    return default, "unresolved-var"


def _record_service_line(services: dict, current: str, line: str) -> None:
    if _PYTHON_CMD_RE.search(line) or ("<<:" in line and ("collector-common" in line or "profile-probe" in line)):
        services[current]["python"] = True
    pm = _POOL_RE.match(line)
    if pm:
        services[current]["pool"][pm.group(1)] = pm.group(2)


def _parse_service_blocks(text: str) -> dict[str, dict]:
    services: dict[str, dict] = {}
    current: str | None = None
    in_services = False
    for line in text.splitlines():
        if line.startswith("services:"):
            in_services = True
            continue
        if not in_services:
            continue
        if line and not line[0].isspace() and not line.startswith("#"):
            break  # next top-level key (volumes:, networks:) ends the services map
        m = _SERVICE_RE.match(line)
        if m:
            current = m.group(1)
            services[current] = {"pool": {}, "python": False}
        elif current is not None:
            _record_service_line(services, current, line)
    return services


def _entry_for(name: str, data: dict) -> dict | None:
    if name in SKIP_SERVICES:
        return None
    max_raw = data["pool"].get("DB_POOL_MAX_SIZE")
    if max_raw is None and not data["python"] and name not in OWN_POOL_MAX:
        return None
    if name in OWN_POOL_MAX and max_raw is None:
        effective_max, source = OWN_POOL_MAX[name], "runner-code"
    else:
        effective_max, source = parse_pool_value(max_raw, DEFAULT_MAX)
    effective_min, _ = parse_pool_value(data["pool"].get("DB_POOL_MIN_SIZE"), DEFAULT_MIN)
    return {"service": name, "min": effective_min, "max": effective_max, "max_source": source}


def inventory_from_compose(text: str) -> dict:
    services = _parse_service_blocks(text)
    entries = []
    uncovered = []
    for name, data in services.items():
        entry = _entry_for(name, data)
        if entry is not None:
            entries.append(entry)
        elif name not in SKIP_SERVICES:
            uncovered.append(name)
    entries.sort(key=lambda e: e["service"])
    return {
        "entries": entries,
        "sigma_max": sum(e["max"] for e in entries),
        "uncovered": sorted(uncovered),
        "all_services": sorted(services),
    }


def summarize_samples(rows: list[dict]) -> dict:
    peak = 0
    peak_by_app: dict[str, int] = {}
    peak_by_state: dict[str, int] = {}
    for row in rows:
        peak = max(peak, int(row.get("total", 0)))
        for app, count in (row.get("by_application") or {}).items():
            peak_by_app[app] = max(peak_by_app.get(app, 0), int(count))
        for state, count in (row.get("by_state") or {}).items():
            peak_by_state[state] = max(peak_by_state.get(state, 0), int(count))
    return {
        "samples": len(rows),
        "peak_total": peak,
        "peak_by_application": peak_by_app,
        "peak_by_state": peak_by_state,
    }


def budget_status(sigma_max: int, reserve: int = 30, limit: int = BUDGET_LIMIT) -> dict:
    return {
        "sigma_max": sigma_max,
        "reserve": reserve,
        "sigma_plus_reserve": sigma_max + reserve,
        "limit": limit,
        "within_budget": sigma_max + reserve <= limit,
    }


async def _sample_once(conn) -> dict:
    rows = await conn.fetch(
        "SELECT application_name, state, count(*)::int AS n "
        "FROM pg_stat_activity GROUP BY 1, 2"
    )
    by_app: dict[str, int] = {}
    by_state: dict[str, int] = {}
    for r in rows:
        by_app[r["application_name"] or ""] = by_app.get(r["application_name"] or "", 0) + int(r["n"])
        by_state[r["state"] or ""] = by_state.get(r["state"] or "", 0) + int(r["n"])
    return {
        "ts": time.time(),
        "total": sum(by_state.values()),
        "by_application": by_app,
        "by_state": by_state,
    }


async def _run_sampler(dsn: str, samples: int, interval: float, out_path: str | None) -> list[dict]:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    rows: list[dict] = []
    try:
        for i in range(samples):
            row = await _sample_once(conn)
            rows.append(row)
            if out_path:
                with open(out_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
            if i + 1 < samples:
                await asyncio.sleep(interval)
    finally:
        await conn.close()
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--compose", default=str(Path(__file__).resolve().parent.parent / "docker" / "docker-compose.yml"))
    ap.add_argument("--inventory-only", action="store_true")
    ap.add_argument("--samples", type=int, default=1)
    ap.add_argument("--interval", type=float, default=60.0)
    ap.add_argument("--reserve", type=int, default=30)
    ap.add_argument("--out", default=None, help="append sample rows as JSONL")
    args = ap.parse_args(argv)

    inventory = inventory_from_compose(Path(args.compose).read_text())
    report: dict = {"inventory": inventory, "budget": budget_status(inventory["sigma_max"], args.reserve)}
    if not args.inventory_only:
        dsn = os.getenv("DATABASE_URL")
        if not dsn:
            print("DATABASE_URL not set; use --inventory-only or export DATABASE_URL", file=sys.stderr)
            return 2
        rows = asyncio.run(_run_sampler(dsn, args.samples, args.interval, args.out))
        report["samples_summary"] = summarize_samples(rows)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
