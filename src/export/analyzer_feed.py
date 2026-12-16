"""Analyzer change-feed export seam (T18, proposal N2).

Versioned, read-only, append-only JSONL export for the downstream
unifiedanalyzer consumer: one line per row upsert (PK + updated_at +
row payload) and one tombstone per PK that disappeared since the last
export. Replayable/idempotent on the consumer side by PK. Deletes are
detected by diffing the current PK set against the state file from the
previous export — there is no delete log in the collector schema.

The consumer lives in the unifiedanalyzer repo (separate change); this
module is the collector-side contract + exporter only.

Usage: DATABASE_URL=... python -m src.export.analyzer_feed \
         --out feed.jsonl --state feed.state.json [--tables a,b]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

CONTRACT_VERSION = 1

# table -> (pk columns, updated-at column or None when the table has none;
# lag is then reported as null for that table's rows).
DEFAULT_TABLES: dict[str, tuple[tuple[str, ...], str | None]] = {
    "instagram_profiles": (("id",), "updated_at"),
    "social_users": (("platform", "uid"), None),
    "bluesky_posts": (("uri",), "collected_at"),
    "media_items": (("id",), "collected_at"),
}


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes_b64": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _pk_value(row: dict, pk_cols: tuple[str, ...]) -> Any:
    values = [_jsonable(row.get(col)) for col in pk_cols]
    return values[0] if len(values) == 1 else values


def _pk_key(pk_value: Any) -> str:
    return json.dumps(pk_value, sort_keys=True)


def rows_to_lines(
    table: str,
    pk_cols: tuple[str, ...],
    updated_col: str | None,
    previous_keys: set[str],
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Build upsert+tombstone lines and the current PK key set."""
    lines: list[dict[str, Any]] = []
    current_keys: set[str] = set()
    for row in sorted(rows, key=lambda r: _pk_key(_pk_value(r, pk_cols))):
        pk = _pk_value(row, pk_cols)
        current_keys.add(_pk_key(pk))
        lines.append({
            "v": CONTRACT_VERSION,
            "table": table,
            "op": "upsert",
            "pk": pk,
            "updated_at": _jsonable(row.get(updated_col)) if updated_col else None,
            "row": {key: _jsonable(value) for key, value in row.items()},
        })
    for key in sorted(previous_keys - current_keys):
        lines.append({
            "v": CONTRACT_VERSION,
            "table": table,
            "op": "delete",
            "pk": json.loads(key),
        })
    return lines, current_keys


def export_lag_seconds(updated_values: list[Any], now: datetime) -> float | None:
    instants = [v for v in updated_values if isinstance(v, datetime)]
    if not instants:
        return None
    return (now - max(instants)).total_seconds()


def load_state(path: Path) -> dict[str, set[str]]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {table: set(keys) for table, keys in raw.items()}


def save_state(path: Path, state: dict[str, set[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({t: sorted(keys) for t, keys in state.items()}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    tmp.replace(path)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def export(
    pool,
    out_path: Path,
    state_path: Path,
    tables: dict[str, tuple[tuple[str, ...], str | None]] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Export all configured tables; append JSONL, persist new PK state."""
    config = tables or DEFAULT_TABLES
    moment = now or datetime.now(timezone.utc)
    previous = load_state(state_path)
    new_state: dict[str, set[str]] = {}
    all_lines: list[dict[str, Any]] = []
    per_table: dict[str, Any] = {}
    lag_values: list[Any] = []

    async with pool.acquire() as conn:
        for table, (pk_cols, updated_col) in sorted(config.items()):
            records = await conn.fetch(
                f"SELECT * FROM {_quote_ident(table)} ORDER BY {_quote_ident(pk_cols[0])}"
            )
            rows = [dict(record) for record in records]
            lines, current_keys = rows_to_lines(
                table, pk_cols, updated_col, previous.get(table, set()), rows
            )
            all_lines.extend(lines)
            new_state[table] = current_keys
            if updated_col:
                lag_values.extend(row.get(updated_col) for row in rows)
            per_table[table] = {
                "rows": len(rows),
                "upserts": sum(1 for line in lines if line["op"] == "upsert"),
                "tombstones": sum(1 for line in lines if line["op"] == "delete"),
            }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as fh:
        for line in all_lines:
            fh.write(json.dumps(line, sort_keys=True) + "\n")
    save_state(state_path, new_state)

    return {
        "version": CONTRACT_VERSION,
        "lines_written": len(all_lines),
        "upserts": sum(t["upserts"] for t in per_table.values()),
        "tombstones": sum(t["tombstones"] for t in per_table.values()),
        "lag_seconds": export_lag_seconds(lag_values, moment),
        "tables": per_table,
    }


@asynccontextmanager
async def _pool_from_env():
    import asyncpg

    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=2)
    try:
        yield pool
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyzer change-feed export (T18)")
    parser.add_argument("--out", default="analyzer_feed.jsonl")
    parser.add_argument("--state", default="analyzer_feed.state.json")
    parser.add_argument("--tables", default="", help="comma list; default: all configured")
    args = parser.parse_args(argv)

    tables = DEFAULT_TABLES
    if args.tables:
        wanted = [t.strip() for t in args.tables.split(",") if t.strip()]
        unknown = [t for t in wanted if t not in DEFAULT_TABLES]
        if unknown:
            print(f"unknown tables: {unknown}", file=sys.stderr)
            return 2
        tables = {t: DEFAULT_TABLES[t] for t in wanted}

    async def _run() -> dict:
        async with _pool_from_env() as pool:
            return await export(pool, Path(args.out), Path(args.state), tables)

    summary = asyncio.run(_run())
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
