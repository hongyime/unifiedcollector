"""T18: analyzer change-feed export — upserts, tombstones, lag, dedupe state."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.export.analyzer_feed import (
    export,
    export_lag_seconds,
    load_state,
    rows_to_lines,
)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def test_rows_to_lines_upserts_sorted_plus_tombstone():
    previous = {'"b"', '"gone"'}
    rows = [
        {"id": "b", "updated_at": NOW, "name": "Bee"},
        {"id": "a", "updated_at": NOW - timedelta(minutes=5), "name": "Aye"},
    ]
    lines, current = rows_to_lines(
        "instagram_profiles", ("id",), "updated_at", previous, rows
    )
    assert [line["pk"] for line in lines] == ["a", "b", "gone"]
    assert [line["op"] for line in lines] == ["upsert", "upsert", "delete"]
    assert lines[0]["updated_at"] == (NOW - timedelta(minutes=5)).isoformat()
    assert lines[0]["row"]["name"] == "Aye"
    assert lines[0]["v"] == 1
    assert lines[2] == {"v": 1, "table": "instagram_profiles", "op": "delete", "pk": "gone"}
    assert current == {'"a"', '"b"'}


def test_composite_pk_for_social_users():
    rows = [{"platform": "instagram", "uid": "42", "username": "someone"}]
    lines, current = rows_to_lines("social_users", ("platform", "uid"), None, set(), rows)
    assert lines[0]["pk"] == ["instagram", "42"]
    assert lines[0]["updated_at"] is None
    assert current == {'["instagram", "42"]'}


def test_export_lag_seconds_uses_newest_updated():
    values = [NOW - timedelta(hours=2), NOW - timedelta(minutes=10), None, "junk"]
    lag = export_lag_seconds(values, NOW)
    assert lag == pytest.approx(600)
    assert lag < 3600
    assert export_lag_seconds([None], NOW) is None


class _FakeConn:
    def __init__(self, data):
        self._data = data

    async def fetch(self, sql):
        for table, rows in self._data.items():
            if f'"{table}"' in sql:
                return [dict(r) for r in rows]
        raise AssertionError(f"unexpected SQL: {sql}")


class _FakePool:
    def __init__(self, data):
        self._conn = _FakeConn(data)

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


@pytest.mark.asyncio
async def test_export_twice_tombstones_disappeared_and_state_dedupes(tmp_path):
    out = tmp_path / "feed.jsonl"
    state_path = tmp_path / "feed.state.json"
    tables = {"instagram_profiles": (("id",), "updated_at")}
    data = {"instagram_profiles": [
        {"id": "a", "updated_at": NOW - timedelta(minutes=1)},
        {"id": "b", "updated_at": NOW - timedelta(minutes=2)},
    ]}

    summary1 = await export(_FakePool(data), out, state_path, tables, now=NOW)
    assert summary1["upserts"] == 2 and summary1["tombstones"] == 0
    assert summary1["lag_seconds"] == pytest.approx(60)
    state1 = load_state(state_path)

    # Row b disappears; re-export must emit exactly one tombstone for it.
    data["instagram_profiles"] = data["instagram_profiles"][:1]
    summary2 = await export(_FakePool(data), out, state_path, tables, now=NOW)
    assert summary2["tombstones"] == 1
    state2 = load_state(state_path)
    assert set(state2["instagram_profiles"]) == {'"a"'}

    lines = [__import__("json").loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [line["op"] for line in lines] == ["upsert", "upsert", "upsert", "delete"]
    assert lines[-1]["pk"] == "b"
    # Re-export with unchanged data: PK set identical (dedupe by state).
    summary3 = await export(_FakePool(data), out, state_path, tables, now=NOW)
    assert summary3["tombstones"] == 0
    assert load_state(state_path) == state2
    _ = state1
