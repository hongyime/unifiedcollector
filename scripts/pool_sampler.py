#!/usr/bin/env python3
"""Sample Postgres connection usage over a window.

Prints one line per sample plus a peak/avg summary. DSN comes from
DATABASE_URL, else docker/env/common.env (values never printed).
Usage: python scripts/pool_sampler.py [--seconds 3600] [--interval 30]
"""
import argparse
import asyncio
import os
import time
from pathlib import Path

import asyncpg


def _dsn() -> str:
    dsn = os.getenv("DATABASE_URL", "").strip()
    if dsn:
        return dsn
    env_file = Path(__file__).resolve().parent.parent / "docker" / "env" / "common.env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("DATABASE_URL="):
                return line.partition("=")[2].strip()
    return "postgresql://collector:collector@localhost:5433/unifiedcollector"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=3600)
    ap.add_argument("--interval", type=int, default=30)
    args = ap.parse_args()
    conn = await asyncpg.connect(_dsn())
    samples: list[int] = []
    deadline = time.monotonic() + args.seconds
    try:
        while True:
            row = await conn.fetchrow(
                "SELECT count(*) AS n, current_setting('max_connections')::int AS mx"
                " FROM pg_stat_activity"
            )
            samples.append(int(row["n"]))
            print(f"{time.strftime('%H:%M:%S')} conns={row['n']}/{row['mx']}", flush=True)
            if time.monotonic() + args.interval >= deadline:
                break
            await asyncio.sleep(args.interval)
    finally:
        await conn.close()
    if samples:
        print(
            f"SUMMARY samples={len(samples)} peak={max(samples)} "
            f"avg={sum(samples) / len(samples):.1f} window={args.seconds}s"
        )


if __name__ == "__main__":
    asyncio.run(main())
