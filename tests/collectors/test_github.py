"""Tests for src/collectors/github.py — Wave 2 batch.

Pure unit. No network, no docker, no real DB. The httpx client is fully
mocked at the ``_make_client`` boundary; the asyncpg pool is replaced with
an AsyncMock chain.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

# ``GithubCollector.__init__`` constructs a ProfilePhotoTracker which only
# reaches into env, so no extra setup is needed at import time. We *do*
# need DRIVE_PATH to be writable for ``account_media_dir``; tests below
# either avoid touching it or monkeypatch the property on the instance.

from src.collectors import github as github_mod
from src.collectors.github import (
    GithubCollector,
    _parse_iso,
)
from src.core.spider_discover import EdgeFetchUnavailable, EdgeType


# ── helpers ───────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolate_drive(tmp_path, monkeypatch):
    """Redirect DRIVE_PATH so media_dir lands somewhere writable per-test."""
    monkeypatch.setenv("COLLECTOR_DRIVE_PATH", str(tmp_path))
    # media_dir reads the DRIVE_PATH constant bound at import time, so setenv
    # alone does not redirect it (it only "worked" before because the legacy
    # default resolved to a writable relative path; the fail-closed /nonexistent
    # default now makes that latent gap fatal). Patch the real constant and the
    # drive-present check so media_dir and drive-gated paths work per-test.
    monkeypatch.setattr("src.core.base_collector.DRIVE_PATH", str(tmp_path), raising=False)
    monkeypatch.setattr("src.core.base_collector.check_drive", lambda *a, **k: True, raising=False)
    # Disable Tor so _make_client returns a vanilla httpx (we never call it
    # for real anyway, but we don't want it to import the proxy plumbing).
    monkeypatch.setenv("GITHUB_USE_TOR", "0")
    monkeypatch.setenv("TOR_PROXY_ENABLED", "0")
    monkeypatch.setenv("GITHUB_ANONYMOUS_API_DELAY_SECONDS", "0")
    yield


def _make_pool() -> MagicMock:
    """Mock asyncpg pool whose ``acquire()`` is an async-context-manager
    yielding a connection with all the methods the collector calls.
    """
    conn = MagicMock()
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    conn.executemany = AsyncMock(return_value=None)
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=0)
    conn.fetchrow = AsyncMock(return_value=None)

    @asynccontextmanager
    async def _transaction():
        yield

    conn.transaction = MagicMock(side_effect=lambda: _transaction())

    @asynccontextmanager
    async def _acquire():
        yield conn

    pool = MagicMock()
    pool.acquire = _acquire
    pool._conn = conn  # test-side handle for assertions
    return pool


def _make_response(
    *, status: int = 200, json_body: Any = None, content: bytes = b"",
    headers: dict[str, str] | None = None,
):
    """Build a MagicMock that quacks like an httpx.Response."""
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {}
    r.json = MagicMock(return_value=json_body if json_body is not None else {})
    r.content = content
    r.raise_for_status = MagicMock()
    return r


def _patch_make_client(collector: GithubCollector, http_mock: MagicMock):
    """Replace ``_make_client`` so it returns ``http_mock`` as the
    async-context-manager body. The returned client exposes ``.get``."""

    @asynccontextmanager
    async def _cm():
        yield http_mock

    # _make_client is called as ``self._make_client()`` returning a
    # context manager — i.e. a non-async callable that yields a CM.
    collector._make_client = _cm  # type: ignore[assignment]


def _clear_github_env(monkeypatch):
    """Strip any GITHUB_*/PAT vars so constructor sees a clean env."""
    for key in (
        "GITHUB_TOKEN",
        "GITHUB_PAT",
        "GITHUB_PATS",
        "GITHUB_TOKENS",
    ):
        monkeypatch.delenv(key, raising=False)


def _new_collector(monkeypatch=None) -> GithubCollector:
    """Construct a collector with no PATs and a fake pool wired.

    Pass `monkeypatch` so the container's ambient GITHUB_TOKEN does not
    leak into the constructor; tests that pre-set their own env should
    still call `_clear_github_env(monkeypatch)` before populating.
    """
    if monkeypatch is not None:
        _clear_github_env(monkeypatch)
    else:
        # Last-resort fallback for callers that don't pass monkeypatch:
        # blow away the ambient env on the *real* os.environ. Pytest
        # fixtures aren't available, so this leaks across tests if abused.
        for key in ("GITHUB_TOKEN", "GITHUB_PAT", "GITHUB_PATS", "GITHUB_TOKENS"):
            os.environ.pop(key, None)
    coll = GithubCollector()
    coll.set_pool(_make_pool())
    return coll


@pytest.mark.asyncio
async def test_collect_repo_content_links_readme_to_resolved_repository_uuid():
    coll = _new_collector()
    repo_uuid = uuid4()
    coll.pool._conn.fetchrow.return_value = {"id": repo_uuid}
    coll._api_get = AsyncMock(return_value=_make_response(json_body={
        "content": "c2FtcGxl",
        "sha": "sha123",
        "size": 6,
    }))
    coll._paginate = AsyncMock(return_value=[])
    coll._collect_weak_repo_fanout = AsyncMock()

    await coll._collect_repo_content(
        object(), "owner/repo", "1", "owner", repo_pid=123,
    )

    coll.pool._conn.execute.assert_awaited_once()
    args = coll.pool._conn.execute.await_args.args
    assert "INSERT INTO github_readmes" in args[0]
    assert args[1:] == (repo_uuid, "sample", "sha123", 6)
    coll.pool._conn.fetchrow.assert_awaited_once()


# ── module-level helpers ──────────────────────────────────────────────────


def test_parse_iso_handles_z_suffix():
    out = _parse_iso("2024-01-02T03:04:05Z")
    assert out is not None
    assert out.year == 2024 and out.hour == 3


def test_parse_iso_returns_none_on_garbage():
    assert _parse_iso(None) is None
    assert _parse_iso("") is None
    assert _parse_iso("not-a-date") is None
    assert _parse_iso(12345) is None  # type: ignore[arg-type]


# ── construction / configuration ──────────────────────────────────────────


def test_constructor_defaults_no_pats():
    coll = _new_collector()
    assert coll.SOURCE_NAME == "github"
    assert coll._pats == []
    assert coll._current_pat() is None
    # No PAT → no Authorization header
    h = coll._headers()
    assert "Authorization" not in h
    assert "User-Agent" in h


def test_constructor_defaults_quota_pusher_and_http_timeout(monkeypatch):
    for key in (
        "GITHUB_HTTP_TIMEOUT_SECONDS",
        "GITHUB_QUOTA_PUSHER_ENABLED",
        "GITHUB_QUOTA_PUSHER_TARGET_RATIO",
        "GITHUB_QUOTA_PUSHER_MAX_CONCURRENT",
        "GITHUB_QUOTA_PUSHER_BATCH_SIZE",
        "GITHUB_API_TRANSPORT_RETRIES",
    ):
        monkeypatch.delenv(key, raising=False)

    coll = _new_collector(monkeypatch)

    assert coll._api_timeout_seconds == 20
    assert coll._api_transport_retries == 4
    assert coll._quota_pusher_enabled is True
    assert coll._quota_pusher_target_ratio == 0.80
    assert coll._quota_pusher_max_concurrent == 12
    assert coll._quota_pusher_batch_size == 250


@pytest.mark.asyncio
async def test_make_client_uses_configured_http_timeout(monkeypatch):
    monkeypatch.setenv("GITHUB_HTTP_TIMEOUT_SECONDS", "7")
    coll = _new_collector(monkeypatch)
    client = coll._make_client()
    try:
        assert client.timeout.connect == 7
        assert client.timeout.read == 7
    finally:
        await client.aclose()


def test_constructor_loads_pats_from_env(monkeypatch):
    monkeypatch.setenv(
        "GITHUB_TOKEN", "ghp_aaaaaaaaaaaaaaaaaaaaaaaaaa,ghp_bbbbbbbbbbbbbbbbbbbbbbb"
    )
    coll = GithubCollector()
    assert len(coll._pats) == 2
    assert coll._headers()["Authorization"].startswith("token ghp_")


def test_constructor_falls_back_to_github_pat_var(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_PAT", "ghp_xxxxxxxxxxxxxxxxxxxxxxxx")
    coll = GithubCollector()
    assert len(coll._pats) == 1


def test_pat_helpers_mask_and_validate():
    assert GithubCollector.get_pat_display("") == "****"
    assert GithubCollector.get_pat_display("short") == "****"
    masked = GithubCollector.get_pat_display("ghp_abcdefgh12345678zzzz")
    assert masked.startswith("ghp_") and "****" in masked

    assert GithubCollector.validate_pat_format("ghp_aaaaaaaaaaaaaaaaaaaaaaaaaa") is True
    assert GithubCollector.validate_pat_format("not_a_token") is False
    assert GithubCollector.validate_pat_format("") is False
    assert GithubCollector.validate_pat_format("xxx_abcdefghijklmnopqrstuvwx") is False


def test_rotate_pat_no_op_with_zero_or_one_token():
    coll = _new_collector()  # 0 pats
    assert coll._rotate_pat() is False
    coll._pats = ["only-one"]
    assert coll._rotate_pat() is False


def test_rotate_pat_advances_index_with_two_tokens():
    coll = _new_collector()
    coll._pats = ["a-token-aaaa", "b-token-bbbb"]
    assert coll._pat_idx == 0
    assert coll._rotate_pat() is True
    assert coll._pat_idx == 1
    assert coll._rotate_pat() is True
    assert coll._pat_idx == 0  # wraps


def test_account_media_dir_isolated_per_pat(tmp_path):
    coll = _new_collector()
    p1 = coll.account_media_dir
    assert p1.exists()
    assert p1.name == "token_1"
    assert p1.parent.name == "github"


# ── _update_rate_limit ────────────────────────────────────────────────────


def test_update_rate_limit_extracts_headers():
    coll = _new_collector()
    coll._update_rate_limit({
        "X-RateLimit-Remaining": "42",
        "X-RateLimit-Reset": "1700000000",
        "X-RateLimit-Limit": "5000",
    })
    assert coll.rate_limit_remaining == 42
    assert coll.rate_limit_reset == 1700000000
    assert coll.rate_limit_limit == 5000

    # Bad input: silent
    coll._update_rate_limit({"X-RateLimit-Remaining": "not-a-number"})
    # remaining sticks at the previous good value
    assert coll.rate_limit_remaining == 42


def test_get_rate_limit_status_snapshot():
    coll = _new_collector()
    coll.rate_limit_remaining = 99
    coll.rate_limit_limit = 5000
    coll.rate_limit_reset = 1700000000
    coll.requests_made = 7
    snap = coll.get_rate_limit_status()
    assert snap["remaining"] == 99
    assert snap["limit"] == 5000
    assert snap["reset_time"]  # iso-rendered
    assert snap["requests_made"] == 7
    assert snap["pat_count"] == 0
    assert snap["used"] == 4901
    assert snap["target"] == 4250


# ── high-level GET wrappers ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_user_returns_json_on_200():
    coll = _new_collector()
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=200, json_body={"id": 1, "login": "octocat"}
    ))
    _patch_make_client(coll, http)

    out = await coll.get_user("octocat")
    assert out == {"id": 1, "login": "octocat"}
    http.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_user_returns_none_on_404():
    coll = _new_collector()
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(status=404))
    _patch_make_client(coll, http)
    out = await coll.get_user("ghost")
    assert out is None


@pytest.mark.asyncio
async def test_get_user_by_id_returns_json():
    coll = _new_collector()
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=200, json_body={"id": 5, "login": "u5"}
    ))
    _patch_make_client(coll, http)
    assert (await coll.get_user_by_id(5))["login"] == "u5"


@pytest.mark.asyncio
async def test_get_followers_paginates_and_terminates_short_page():
    coll = _new_collector()
    # First page returns 2 items (< PER_PAGE=100), so loop ends immediately.
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=200, json_body=[{"login": "a"}, {"login": "b"}]
    ))
    _patch_make_client(coll, http)
    out = await coll.get_followers("octocat")
    assert [u["login"] for u in out] == ["a", "b"]
    http.get.assert_awaited_once()


# ── _api_get error paths ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_api_get_returns_none_on_404():
    coll = _new_collector()
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(status=404))
    out = await coll._api_get(http, "https://api.github.com/users/nope")
    assert out is None


@pytest.mark.asyncio
async def test_api_get_returns_none_on_401():
    coll = _new_collector()
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(status=401))
    out = await coll._api_get(http, "https://api.github.com/users/x")
    assert out is None


@pytest.mark.asyncio
async def test_api_get_retries_transient_transport_disconnect(monkeypatch):
    coll = _new_collector()
    coll._api_delay = 0
    coll._quota.consume = AsyncMock()
    sleeps = []

    async def sleep_event(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(github_mod, "sleep_rate_limit", sleep_event)
    http = MagicMock()
    ok = _make_response(status=200, json_body={"login": "octocat"})
    http.get = AsyncMock(side_effect=[
        github_mod.httpx.RemoteProtocolError("Server disconnected without sending a response."),
        ok,
    ])

    out = await coll._api_get(http, "https://api.github.com/users/octocat")

    assert out is ok
    assert http.get.await_count == 2
    assert sleeps == [1.0]
    assert coll.requests_made == 1
    assert coll.progress_count == 1


@pytest.mark.asyncio
async def test_api_get_returns_none_after_exhausted_transport_retries(monkeypatch):
    monkeypatch.setenv("GITHUB_API_TRANSPORT_RETRIES", "2")
    coll = _new_collector()
    coll._api_delay = 0
    coll._quota.consume = AsyncMock()
    coll.pool.execute = AsyncMock(return_value="INSERT 0 1")
    sleeps = []

    async def sleep_event(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(github_mod, "sleep_rate_limit", sleep_event)
    http = MagicMock()
    http.get = AsyncMock(side_effect=[
        github_mod.httpx.RemoteProtocolError("Server disconnected without sending a response."),
        github_mod.httpx.ConnectError("connection failed"),
        github_mod.httpx.RemoteProtocolError("Server disconnected without sending a response."),
    ])

    out = await coll._api_get(http, "https://api.github.com/repos/a/b/releases")

    assert out is None
    assert http.get.await_count == 3
    assert sleeps == [1.0, 2.0]
    assert coll.requests_made == 0
    assert coll.progress_count == 1
    sql, summary, metadata = coll.pool.execute.await_args.args
    assert "collector_operational_events" in sql
    assert "API transport error exhausted after 3 attempts" in summary
    payload = json.loads(metadata)
    assert payload["scope"] == "repos/a/b/releases"
    assert payload["attempts"] == 3


@pytest.mark.asyncio
async def test_api_get_records_github_quota_as_rate_limit_and_sleeps(monkeypatch):
    coll = _new_collector()
    coll._api_delay = 0
    coll._pats = ["one-token"]
    coll._quota.consume = AsyncMock()
    monkeypatch.setenv("GITHUB_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS", "60")
    monkeypatch.setattr(github_mod.time, "time", lambda: 1_000)
    events = []
    sleeps = []

    async def record_event(pool, **kwargs):
        events.append(kwargs)

    async def sleep_event(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(github_mod, "record_rate_limit_event", record_event)
    monkeypatch.setattr(github_mod, "sleep_rate_limit", sleep_event)
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=403,
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1120",
            "X-RateLimit-Limit": "5000",
        },
    ))

    out = await coll._api_get(http, "https://api.github.com/users/octocat/repos?page=1")

    assert out is None
    assert sleeps == [125]
    assert events[0]["source"] == "github"
    assert events[0]["account"] == "token_1"
    assert events[0]["scope"] == "users/octocat/repos"
    assert events[0]["status_code"] == 429
    assert events[0]["cooldown_seconds"] == 125
    assert events[0]["metadata"]["http_status_code"] == 403
    assert events[0]["metadata"]["rate_limit_remaining"] == 0


@pytest.mark.asyncio
async def test_api_get_records_quota_snapshot_and_adaptive_delay(monkeypatch):
    coll = _new_collector()
    coll._api_delay = 0
    coll._api_quota_target_ratio = 0.85
    coll._quota.consume = AsyncMock()
    monkeypatch.setattr(github_mod.time, "time", lambda: 1_000)
    sleeps = []
    snapshots = []

    async def sleep_event(seconds):
        sleeps.append(seconds)

    async def snapshot_event(pool, **kwargs):
        snapshots.append(kwargs)

    monkeypatch.setattr(github_mod, "sleep_rate_limit", sleep_event)
    monkeypatch.setattr(github_mod, "upsert_api_quota_snapshot", snapshot_event)
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=200,
        headers={
            "X-RateLimit-Remaining": "100",
            "X-RateLimit-Reset": "1900",
            "X-RateLimit-Limit": "1000",
        },
        json_body={"ok": True},
    ))

    out = await coll._api_get(http, "https://api.github.com/repos/a/b/commits")

    assert out is not None
    assert sleeps == [pytest.approx(9.0)]
    assert snapshots[0]["service"] == "github"
    assert snapshots[0]["bucket"] == "core_hour"
    assert snapshots[0]["used_units"] == 900
    assert snapshots[0]["remaining_units"] == 100
    assert snapshots[0]["target_ratio"] == 0.85
    assert snapshots[0]["metadata"]["adaptive_delay_seconds"] == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_api_get_rotates_available_pat_without_sleeping(monkeypatch):
    coll = _new_collector()
    coll._api_delay = 0
    coll._pats = ["one-token", "two-token"]
    coll._quota.consume = AsyncMock()
    monkeypatch.setattr(github_mod.time, "time", lambda: 1_000)
    events = []
    sleeps = []

    async def record_event(pool, **kwargs):
        events.append(kwargs)

    async def sleep_event(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(github_mod, "record_rate_limit_event", record_event)
    monkeypatch.setattr(github_mod, "sleep_rate_limit", sleep_event)
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=403,
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1120",
            "X-RateLimit-Limit": "5000",
        },
    ))

    out = await coll._api_get(http, "https://api.github.com/repos/a/b/contributors")

    assert out is None
    assert sleeps == []
    assert coll._pat_idx == 1
    assert events[0]["account"] == "token_1"
    assert events[0]["scope"] == "repos/a/b/contributors"


@pytest.mark.asyncio
async def test_api_get_skips_pat_during_its_cooldown(monkeypatch):
    coll = _new_collector()
    coll._api_delay = 0
    coll._pats = ["one-token", "two-token"]
    coll._quota.consume = AsyncMock()
    monkeypatch.setattr(github_mod.time, "time", lambda: 1_000)
    monkeypatch.setenv("GITHUB_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS", "60")
    monkeypatch.setattr(github_mod, "sleep_rate_limit", AsyncMock())
    http = MagicMock()
    http.get = AsyncMock(side_effect=[
        _make_response(
            status=403,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "0",
                "X-RateLimit-Limit": "5000",
            },
        ),
        _make_response(status=200, json_body={"ok": True}),
    ])

    limited = await coll._api_get(http, "https://api.github.com/repos/a/b/issues")
    ok = await coll._api_get(http, "https://api.github.com/repos/a/b/issues")

    assert limited is None
    assert ok is not None
    assert [call.kwargs["headers"].get("Authorization") for call in http.get.await_args_list] == [
        "token one-token",
        "token two-token",
    ]
    assert coll._pat_cooldown_until["token_1"] == 1_060


def test_retry_after_accepts_delta_seconds_and_http_date(monkeypatch):
    from datetime import timedelta
    from email.utils import format_datetime

    assert GithubCollector._retry_after_seconds("12.5") == 12
    # HTTP-date parsing uses wall clock; allow a little tolerance around construction.
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=120)
    parsed = GithubCollector._retry_after_seconds(format_datetime(retry_at, usegmt=True))
    assert parsed is not None and 118 <= parsed <= 120


# ── upserts (DB seam) ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upsert_user_writes_expected_columns():
    coll = _new_collector()
    user = {
        "id": 100,
        "login": "octocat",
        "name": "Octo",
        "company": "GH",
        "blog": "blog",
        "location": "loc",
        "email": "e@e",
        "bio": "hi",
        "public_repos": 3,
        "followers": 4,
        "following": 5,
        "created_at": "2010-01-01T00:00:00Z",
    }
    await coll._upsert_user(user)
    coll.pool._conn.execute.assert_awaited_once()
    args = coll.pool._conn.execute.await_args.args
    sql = args[0]
    assert "INSERT INTO github_users" in sql
    # Positional args: id, login, name, company, blog, location, email,
    # bio, public_repos, followers, following, created_at
    assert args[1] == 100
    assert args[2] == "octocat"
    assert args[10] == 4  # followers (column $10)


@pytest.mark.asyncio
async def test_upsert_repo_serialises_metadata_and_handles_no_license():
    coll = _new_collector()
    repo = {
        "id": 7, "name": "r", "full_name": "u/r",
        "description": "d", "homepage": "h",
        "language": "Python", "stargazers_count": 1,
        "watchers_count": 2, "forks_count": 3,
        "open_issues_count": 0, "topics": ["a"],
        "license": None, "created_at": None, "updated_at": None,
    }
    await coll._upsert_repo(repo)
    args = coll.pool._conn.execute.await_args.args
    assert "INSERT INTO github_repos" in args[0]
    # license-derived value (positional 13: name, ...) — None on missing
    # We just sanity-check the metadata column at the end is JSON.
    assert args[-1].startswith("{")


@pytest.mark.asyncio
async def test_upsert_readme_conflicts_on_repo_and_sha():
    """Unchanged README sha must update, not append a second row."""
    coll = _new_collector()
    rows: dict[tuple, str] = {}
    repo_id = uuid4()

    async def _execute(sql, *args):
        assert "ON CONFLICT (repo_id, sha) DO UPDATE SET collected_at = NOW()" in sql
        rows[(args[0], args[2])] = args[1]
        return "INSERT 0 1" if len(rows) == 1 else "UPDATE 1"

    coll.pool._conn.execute.side_effect = _execute

    await coll._upsert_readme(repo_id, "same", "sha1", 4)
    await coll._upsert_readme(repo_id, "same", "sha1", 4)
    assert len(rows) == 1

    await coll._upsert_readme(repo_id, "changed", "sha2", 7)
    assert rows == {(repo_id, "sha1"): "same", (repo_id, "sha2"): "changed"}


_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "src/db/migrations/20261029_github_readmes_unique_repo_sha.sql"
)


def test_github_readmes_migration_dedupes_before_unique_index():
    """Dedupe must run before the index build, and both must be re-runnable."""
    sql = "\n".join(
        line for line in _MIGRATION.read_text().splitlines()
        if not line.lstrip().startswith("--")
    )
    statements = [s.strip() for s in sql.split(";") if s.strip()]
    upper = [" ".join(s.upper().split()) for s in statements]

    delete_at = next(i for i, s in enumerate(upper) if s.startswith("DELETE FROM GITHUB_READMES"))
    index_at = next(
        i for i, s in enumerate(upper)
        if "CREATE UNIQUE INDEX IF NOT EXISTS GITHUB_READMES_REPO_SHA_UNIQ" in s
    )
    assert delete_at < index_at
    assert "(REPO_ID, SHA)" in statements[index_at].upper()
    # keeps the newest collected_at, ties broken by id
    assert "ROW_NUMBER() OVER" in upper[delete_at]
    assert "COLLECTED_AT DESC NULLS LAST, ID DESC" in upper[delete_at]
    assert "IF NOT EXISTS" in upper[index_at]


@pytest.mark.asyncio
async def test_upsert_commit_tolerates_none_author_blocks():
    """Null commit/author/gh-author are common on imported / signed commits."""
    coll = _new_collector()
    commit = {"sha": "abc", "commit": None, "author": None}
    await coll._upsert_commit(0, commit)
    coll.pool._conn.execute.assert_awaited_once()
    args = coll.pool._conn.execute.await_args.args
    # Param order: (sha, repo_id, author_name, author_email, ...)
    assert args[1] == "abc"  # sha
    assert args[2] == 0      # repo_id
    assert args[3] is None   # author_name (null commit/author coalesced)


@pytest.mark.asyncio
async def test_upsert_issue_flags_pull_request():
    coll = _new_collector()
    coll.pool._conn.fetchrow.return_value = {"id": "issue-uuid"}
    issue = {
        "id": 1, "number": 2, "title": "t", "body": "b",
        "state": "open", "pull_request": {"url": "..."},
        "labels": [{"name": "bug"}], "comments": 0,
        "created_at": None, "updated_at": None,
    }
    await coll._upsert_issue(0, issue)
    args = coll.pool._conn.fetchrow.await_args.args
    # Positional 7 is is_pull_request bool after SQL + repo/id fields.
    assert args[7] is True
    assert args[8] == ["bug"]  # labels list


# ── _enqueue_user behaviour ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_enqueue_user_returns_true_on_insert():
    coll = _new_collector()
    coll.pool._conn.execute.return_value = "INSERT 0 1"
    assert await coll._enqueue_user("alice", priority=2) is True


@pytest.mark.asyncio
async def test_enqueue_user_returns_false_on_conflict():
    coll = _new_collector()
    coll.pool._conn.execute.return_value = "INSERT 0 0"
    assert await coll._enqueue_user("alice", priority=2) is False


@pytest.mark.asyncio
async def test_enqueue_user_swallows_db_errors():
    coll = _new_collector()
    coll.pool._conn.execute.side_effect = RuntimeError("db down")
    # Must not propagate — the queue is best-effort.
    assert await coll._enqueue_user("alice", 2) is False


# ── collect() error path ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_collect_swallows_per_target_exceptions(monkeypatch, caplog):
    coll = _new_collector()
    # Disable spider drain so we don't traverse the queue path.
    monkeypatch.setenv("GITHUB_SPIDER_ENABLED", "false")

    http = MagicMock()
    _patch_make_client(coll, http)

    # Force the underlying per-target call to blow up; collect() must still
    # return cleanly and route through send_to_dlq instead of raising.
    coll._collect_user = AsyncMock(side_effect=RuntimeError("kaboom"))
    coll._spider_depth = 0  # don't try social-graph after
    coll.send_to_dlq = AsyncMock()

    with caplog.at_level("ERROR", logger="src.collectors.github"):
        await coll.collect(["octocat"])

    coll.send_to_dlq.assert_awaited_once()
    assert any("Failed github/octocat" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_quota_pusher_status_reports_idle_transport_and_active(monkeypatch):
    coll = _new_collector(monkeypatch)
    coll.pool._conn.fetchval = AsyncMock(side_effect=[0])

    idle = await coll._quota_pusher_status()
    assert idle["reason"] == "idle_no_work"

    coll.pool._conn.fetchval = AsyncMock(side_effect=[3, True])
    blocked = await coll._quota_pusher_status()
    assert blocked["reason"] == "transport_blocked"

    coll.pool._conn.fetchval = AsyncMock(side_effect=[3, False])
    coll.pool._conn.fetch = AsyncMock(return_value=[])
    active = await coll._quota_pusher_status()
    assert active["reason"] == "quota_fill_active"
    assert active["batch_size"] == 250


@pytest.mark.asyncio
async def test_quota_pusher_runs_spider_with_override_limits(monkeypatch):
    coll = _new_collector(monkeypatch)
    coll._quota_pusher_status = AsyncMock(return_value={  # type: ignore[method-assign]
        "reason": "quota_fill_active",
        "pending": 8,
    })
    coll._process_spider_queue = AsyncMock()  # type: ignore[method-assign]

    await coll._run_quota_pusher_spider()

    coll._process_spider_queue.assert_awaited_once_with(
        batch_size=250,
        concurrency=12,
        mode="quota_pusher",
    )


# ── EdgeFetcher ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_edge_fetcher_yields_followers():
    coll = _new_collector()

    response = MagicMock()
    response.json.return_value = [{"login": "x"}, {"login": "y"}, {}]
    coll._api_get = AsyncMock(return_value=response)

    # _make_client must yield *something*; the EdgeFetcher just needs the CM.
    http = MagicMock()
    _patch_make_client(coll, http)

    fetcher = coll.make_edge_fetcher()
    edges = []
    async for e in fetcher.fetch_edges("octocat", EdgeType.FOLLOWER):
        edges.append(e)

    assert [e.target for e in edges] == ["x", "y"]
    assert all(e.source == "octocat" for e in edges)
    assert "/followers" in coll._api_get.await_args.args[1]


@pytest.mark.asyncio
async def test_edge_fetcher_rejects_unsupported_type():
    coll = _new_collector()
    fetcher = coll.make_edge_fetcher()
    with pytest.raises(NotImplementedError):
        async for _ in fetcher.fetch_edges("octocat", EdgeType.STAR):
            pass


# ── reconcile_avatars ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_download_media_writes_vault_blob(monkeypatch, tmp_path):
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    monkeypatch.setattr(github_mod, "VAULT_ROOT", vault_root)
    coll = _new_collector(monkeypatch)
    coll._download_delay = 0
    coll.insert_media_item = AsyncMock(return_value=True)
    coll.send_to_dlq = AsyncMock()

    data = b"github asset bytes"
    digest = hashlib.sha256(data).hexdigest()
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(status=200, content=data))
    _patch_make_client(coll, client)

    await coll.download_media({
        "entity_id": "owner/repo",
        "entity_name": "owner",
        "content_type": "release_asset",
        "content_id": "asset1",
        "extension": "zip",
        "url": "https://github.com/owner/repo/releases/download/v1/a.zip",
        "source_url": "https://github.com/owner/repo/releases/tag/v1",
        "raw": {"asset": "a.zip"},
    })

    kwargs = coll.insert_media_item.await_args.kwargs
    stored_path = Path(kwargs["file_path"])
    assert stored_path == vault_root / "media" / "blobs" / digest[:2] / digest[2:4] / f"{digest}.zip"
    assert stored_path.read_bytes() == data
    assert kwargs["sha256"] == digest
    assert kwargs["file_size"] == len(data)
    assert kwargs["source_url"] == "https://github.com/owner/repo/releases/tag/v1"
    assert kwargs["metadata"]["raw"] == {"asset": "a.zip"}
    assert kwargs["metadata"]["vault_artifact"]["ok"] is True
    assert kwargs["metadata"]["vault_artifact"]["partial"] is False
    assert kwargs["metadata"]["vault_artifact"]["blob_path"].startswith("media/blobs/")
    coll.send_to_dlq.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_avatars_by_id_range_writes_vault_artifact(monkeypatch, tmp_path):
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    monkeypatch.setattr(github_mod, "VAULT_ROOT", vault_root)
    coll = _new_collector(monkeypatch)
    coll.send_to_dlq = AsyncMock()

    data = b"github avatar bytes"
    digest = hashlib.sha256(data).hexdigest()
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(status=200, content=data))
    _patch_make_client(coll, client)

    stats = await coll.download_avatars_by_id_range(42, 42, concurrency=1, delay=0)

    blob = vault_root / "media" / "blobs" / digest[:2] / digest[2:4] / f"{digest}.jpg"
    assert stats == {"downloaded": 1, "skipped_on_disk": 0, "errors": 0}
    assert blob.read_bytes() == data
    assert not (coll.account_media_dir / "avatars" / "42.jpg").exists()
    sidecar = next((vault_root / "sidecars" / "artifacts" / "github").rglob("*.json"))
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert payload["metadata"]["bulk_avatar_range"] is True
    assert payload["metadata"]["content_id"] == "avatar_42"
    assert payload["metadata"]["legacy_path"].endswith("avatars\\42.jpg") or payload["metadata"]["legacy_path"].endswith("avatars/42.jpg")
    coll.send_to_dlq.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_avatars_no_pool_short_circuits():
    coll = GithubCollector()  # no set_pool → pool is None
    out = await coll.reconcile_avatars()
    assert out == {"total": 0, "missing": 0, "redownloaded": 0, "errors": 0}


@pytest.mark.asyncio
async def test_reconcile_avatars_counts_missing(tmp_path):
    coll = _new_collector()
    missing = tmp_path / "does_not_exist.jpg"
    coll.pool._conn.fetch.return_value = [
        {"entity_id": "1", "entity_name": "u1",
         "file_path": str(missing), "source_url": "u",
         "metadata": None},
    ]
    coll.track_avatar_changes = AsyncMock(return_value=(True, missing))
    stats = await coll.reconcile_avatars()
    assert stats["total"] == 1
    assert stats["missing"] == 1
    assert stats["redownloaded"] == 1


# ── cleanup ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cleanup_is_a_noop_returning_none():
    coll = _new_collector()
    out = await coll.cleanup()
    assert out is None


# ── module surface smoke ──────────────────────────────────────────────────


def test_module_exposes_main_classes():
    assert hasattr(github_mod, "GithubCollector")
    assert hasattr(github_mod, "GithubEdgeFetcher")
    assert github_mod.AVATAR_CDN_BASE.startswith("https://avatars.")


@pytest.mark.asyncio
async def test_shared_github_graph_fetch_is_item_capped(monkeypatch):
    coll = _new_collector(monkeypatch)
    monkeypatch.setenv("GITHUB_SHARED_SPIDER_EDGE_CAP", "2")
    response = MagicMock()
    response.json.return_value = [
        {"login": "first"}, {"login": "second"}, {"login": "third"},
    ]
    coll._api_get = AsyncMock(return_value=response)

    @asynccontextmanager
    async def fake_client():
        yield object()

    monkeypatch.setattr(coll, "_make_client", fake_client)
    edges = [
        edge async for edge in github_mod.GithubEdgeFetcher(coll).fetch_edges(
            "seed", EdgeType.FOLLOWING,
        )
    ]

    assert [edge.target for edge in edges] == ["first", "second"]
    coll._api_get.assert_awaited_once()
    assert "per_page=2&page=1" in coll._api_get.await_args.args[1]


@pytest.mark.asyncio
async def test_shared_github_graph_marks_missing_api_page_unavailable(monkeypatch):
    coll = _new_collector(monkeypatch)
    coll._api_get = AsyncMock(return_value=None)

    @asynccontextmanager
    async def fake_client():
        yield object()

    monkeypatch.setattr(coll, "_make_client", fake_client)
    with pytest.raises(EdgeFetchUnavailable) as exc_info:
        async for _edge in github_mod.GithubEdgeFetcher(coll).fetch_edges(
            "seed", EdgeType.FOLLOWING,
        ):
            pass
    assert exc_info.value.error_class == "github_relationships_unavailable"


# ── startup reclaim ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reclaim_stranded_spider_queue_once(monkeypatch):
    coll = _new_collector(monkeypatch)
    conn = coll.pool._conn
    # One row stranded mid-work by a crashed process, one still queued.
    table = {"stranded": "processing", "queued": "pending"}

    async def _execute(sql, *args):
        if "SET status = 'pending'" in sql and "processing" in sql:
            n = 0
            for key, status in table.items():
                if status == "processing":
                    table[key] = "pending"
                    n += 1
            return f"UPDATE {n}"
        return "UPDATE 0"

    conn.execute = AsyncMock(side_effect=_execute)

    await coll._reclaim_stranded_spider_queue()

    # Both rows are now visible to the drain loop's status='pending' claim.
    assert table == {"stranded": "pending", "queued": "pending"}
    conn.execute.assert_awaited_once()
    sql = conn.execute.await_args.args[0]
    assert "github_spider_queue" in sql
    assert "lease_expires_at <= NOW()" in sql

    # Second call in the same process is a no-op.
    await coll._reclaim_stranded_spider_queue()
    conn.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_spider_claim_locks_only_queue_row(monkeypatch):
    coll = _new_collector(monkeypatch)
    coll._reclaim_stranded_spider_queue = AsyncMock()
    monkeypatch.setattr(github_mod, "refresh_account_proximity_cache", AsyncMock())
    coll.pool._conn.fetchrow = AsyncMock(return_value=None)
    _patch_make_client(coll, MagicMock())

    await coll._process_spider_queue(batch_size=1, concurrency=1)

    claim_sql = coll.pool._conn.fetchrow.await_args.args[0]
    assert "FOR UPDATE OF q SKIP LOCKED" in claim_sql


# ── queue drain robustness (2026-12-05 spider queue triage) ────────────────


def _quiet_api(coll, monkeypatch):
    coll._api_delay = 0
    coll._quota.consume = AsyncMock()
    sleeps: list[float] = []

    async def sleep_event(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(github_mod, "sleep_rate_limit", sleep_event)
    monkeypatch.setattr(github_mod, "record_rate_limit_event", AsyncMock())
    return sleeps


@pytest.mark.asyncio
async def test_api_get_retries_5xx_then_returns_response(monkeypatch):
    coll = _new_collector(monkeypatch)
    sleeps = _quiet_api(coll, monkeypatch)
    ok = _make_response(status=200, json_body=[])
    http = MagicMock()
    http.get = AsyncMock(side_effect=[_make_response(status=502), ok])

    out = await coll._api_get(http, "https://api.github.com/repos/a/b/commits?page=6")

    assert out is ok
    assert http.get.await_count == 2
    assert sleeps == [1.0]


@pytest.mark.asyncio
async def test_api_get_skips_sub_endpoint_after_persistent_5xx(monkeypatch):
    """A 5xx deep inside a repo used to raise and fail the whole spider row."""
    monkeypatch.setenv("GITHUB_API_TRANSPORT_RETRIES", "1")
    coll = _new_collector(monkeypatch)
    _quiet_api(coll, monkeypatch)
    http = MagicMock()
    bad = _make_response(status=500)
    bad.raise_for_status = MagicMock(side_effect=AssertionError("must not raise"))
    http.get = AsyncMock(return_value=bad)

    out = await coll._api_get(http, "https://api.github.com/repos/a/b/commits?page=3")

    assert out is None
    assert http.get.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 410, 451])
async def test_api_get_primary_gone_raises_terminal(monkeypatch, status):
    coll = _new_collector(monkeypatch)
    _quiet_api(coll, monkeypatch)
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(status=status))

    with pytest.raises(github_mod.GithubTargetUnavailable) as info:
        await coll._api_get(http, "https://api.github.com/users/ghost", primary=True)
    assert info.value.status == status


@pytest.mark.asyncio
async def test_api_get_primary_rate_limit_is_retryable_not_done(monkeypatch):
    """A rate-limited profile fetch used to return None, marking the row done."""
    coll = _new_collector(monkeypatch)
    _quiet_api(coll, monkeypatch)
    coll._pats = ["a", "b"]
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "5000"},
    ))

    with pytest.raises(github_mod.GithubRetryableError):
        await coll._api_get(http, "https://api.github.com/users/octocat", primary=True)


@pytest.mark.asyncio
async def test_paginate_strips_nul_characters(monkeypatch):
    coll = _new_collector(monkeypatch)
    _quiet_api(coll, monkeypatch)
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(
        status=200,
        json_body=[{"commit": {"message": "fix\x00 it"}, "list": ["a\x00b"]}],
    ))

    rows = await coll._paginate(http, "https://api.github.com/repos/a/b/commits")

    assert rows == [{"commit": {"message": "fix it"}, "list": ["ab"]}]


def test_effective_enqueue_depth_follows_crawl_depth(monkeypatch):
    monkeypatch.setenv("GITHUB_SPIDER_DEPTH", "4")
    monkeypatch.setenv("GITHUB_SPIDER_ENQUEUE_MAX_DEPTH", "2")
    coll = _new_collector(monkeypatch)

    # Operator target crawl: edge priorities pass through.
    assert coll._effective_enqueue_depth(1) == 1
    assert coll._effective_enqueue_depth(2) == 2
    assert coll._effective_enqueue_depth(3) is None  # past the fan-out cap

    token = github_mod._SPIDER_ROW_DEPTH.set(1)
    try:
        # A commit author of a depth-1 user is depth 2, not depth 1.
        assert coll._effective_enqueue_depth(1) == 2
    finally:
        github_mod._SPIDER_ROW_DEPTH.reset(token)

    token = github_mod._SPIDER_ROW_DEPTH.set(2)
    try:
        assert coll._effective_enqueue_depth(1) is None
    finally:
        github_mod._SPIDER_ROW_DEPTH.reset(token)


@pytest.mark.asyncio
async def test_enqueue_user_drops_past_depth_and_over_pending_cap(monkeypatch):
    monkeypatch.setenv("GITHUB_SPIDER_MAX_PENDING", "100")
    coll = _new_collector(monkeypatch)
    conn = coll.pool._conn
    conn.fetchval = AsyncMock(return_value=100)

    token = github_mod._SPIDER_ROW_DEPTH.set(2)
    try:
        assert await coll._enqueue_user("deep-user", 1) is False
    finally:
        github_mod._SPIDER_ROW_DEPTH.reset(token)
    # Backlog at the cap: depth-2 discoveries are dropped, depth-1 kept.
    assert await coll._enqueue_user("fan-out", 2) is False
    assert await coll._enqueue_user("direct", 1) is True
    inserts = [c for c in conn.execute.await_args_list if "INSERT INTO github_spider_queue" in c.args[0]]
    assert [c.args[1] for c in inserts] == ["direct"]


def _claimed_row(target="octocat", depth=1):
    return {"id": uuid4(), "target_type": "user", "target_identifier": target,
            "priority": depth, "claim_token": uuid4()}


async def _run_row(coll, monkeypatch, exc):
    @asynccontextmanager
    async def _lease(*a, **k):
        yield

    monkeypatch.setattr(github_mod, "maintain_legacy_spider_lease", _lease)
    coll._collect_user = AsyncMock(side_effect=exc)
    coll._enqueue_neighbors = AsyncMock(return_value=0)
    row = _claimed_row()
    outcome = await coll._process_spider_row(MagicMock(), 0, row, "user", "octocat", 1)
    sql = coll.pool._conn.execute.await_args.args[0]
    return outcome, sql


@pytest.mark.asyncio
async def test_spider_row_gone_is_terminal(monkeypatch):
    coll = _new_collector(monkeypatch)
    outcome, sql = await _run_row(
        coll, monkeypatch, github_mod.GithubTargetUnavailable(404, "u"))
    assert outcome == "gone"
    assert "status='gone'" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    github_mod.GithubRetryableError("rate limited"),
    github_mod.httpx.ConnectError("boom"),
    OSError(-2, "Name or service not known"),
])
async def test_spider_row_transient_failure_is_requeued(monkeypatch, exc):
    coll = _new_collector(monkeypatch)
    outcome, sql = await _run_row(coll, monkeypatch, exc)
    assert outcome == "pending"
    assert "status='pending'" in sql
    assert "collected_at = NOW()" in sql


@pytest.mark.asyncio
async def test_spider_row_unexpected_error_fails_and_done_sets_completion(monkeypatch):
    coll = _new_collector(monkeypatch)
    outcome, sql = await _run_row(coll, monkeypatch, ValueError("bug"))
    assert outcome == "failed"
    assert "status='failed'" in sql

    outcome, sql = await _run_row(coll, monkeypatch, None)
    assert outcome == "done"
    assert "status='done'" in sql
    assert "claimed_at=NOW()" in sql
    # Depth-1 row with enqueue cap 2 still fans out one hop.
    coll._enqueue_neighbors.assert_awaited_once()


@pytest.mark.asyncio
async def test_api_delay_paces_each_token_separately(monkeypatch):
    coll = _new_collector(monkeypatch)
    sleeps = _quiet_api(coll, monkeypatch)
    coll._api_delay = 2.0
    coll._pats = ["a", "b", "c"]
    http = MagicMock()
    http.get = AsyncMock(return_value=_make_response(status=200, json_body={}))

    for _ in range(3):
        await coll._api_get(http, "https://api.github.com/users/x")
    # Three tokens, one request each: nobody waits.
    assert sleeps == []
    await coll._api_get(http, "https://api.github.com/users/x")
    # Back on token_1 immediately: it waits out the rest of its own window.
    assert len(sleeps) == 1 and 1.5 < sleeps[0] <= 2.0


@pytest.mark.asyncio
async def test_collect_drains_spider_queue_while_targets_run(monkeypatch):
    """The drain used to wait for every (hours-long) target crawl to finish."""
    monkeypatch.setenv("GITHUB_SPIDER_ENABLED", "true")
    coll = _new_collector(monkeypatch)
    _patch_make_client(coll, MagicMock())
    coll._spider_depth = 0
    coll._run_quota_pusher_spider = AsyncMock()
    coll._run_shared_spider = AsyncMock()
    drained = asyncio.Event()
    batches: list[int] = []

    async def _drain(**kwargs):
        batches.append(1)
        drained.set()
        return 0  # queue empty: the drain loop stops

    async def _slow_target(client, target):
        # The target only finishes once the drain has already run.
        await asyncio.wait_for(drained.wait(), timeout=2)

    coll._process_spider_queue = _drain
    coll._collect_user = _slow_target

    await coll.collect(["octocat"])

    assert batches == [1]
    coll._run_quota_pusher_spider.assert_awaited_once()


@pytest.mark.asyncio
async def test_claim_tries_proximity_then_expired_then_ordered_backlog(monkeypatch):
    coll = _new_collector(monkeypatch)
    row = {"id": uuid4()}
    coll.pool._conn.fetchrow = AsyncMock(side_effect=[None, None, row])

    assert await coll._claim_spider_row() is row

    sqls = [c.args[0] for c in coll.pool._conn.fetchrow.await_args_list]
    assert "account_proximity_cache" in sqls[0]
    assert "lease_expires_at <= NOW()" in sqls[1]
    assert "ORDER BY q.priority ASC, q.collected_at ASC" in sqls[2]
    # No full-queue LEFT JOIN onto the proximity cache any more.
    assert all("LEFT JOIN LATERAL" not in s for s in sqls)
    assert all("FOR UPDATE OF q SKIP LOCKED" in s for s in sqls)


def test_enqueue_due_skips_logins_seen_within_the_hour():
    # One commit loop can hit the same author 1,000 times; each used to be a
    # spider-queue INSERT round trip on a slow disk.
    collector = _new_collector()
    assert collector._enqueue_due("alice") is True
    assert collector._enqueue_due("alice") is False
    assert collector._enqueue_due("bob") is True


def test_commit_edges_do_not_copy_the_full_commit_payload():
    import inspect
    src = inspect.getsource(GithubCollector._store_commit_and_edges)
    assert "raw_payload=commit" not in src
    assert 'raw_payload={"sha": sha}' in src


def _commit_payload(i, author="alice", committer="bob", message="work"):
    return {
        "sha": f"{i:040d}",
        "html_url": f"https://github.com/owner/repo/commit/{i:040d}",
        "author": {"login": author, "type": "User"},
        "committer": {"login": committer, "type": "User"},
        "commit": {
            "message": message,
            "author": {"name": author, "email": f"{author}@example.test", "date": "2026-12-01T00:00:00Z"},
        },
    }


@pytest.mark.asyncio
async def test_buffered_commit_edges_flush_as_batches(monkeypatch):
    monkeypatch.setenv("GITHUB_WRITE_BATCH_SIZE", "500")
    coll = _new_collector(monkeypatch)
    coll._progress_count = 0
    repo_uuid = uuid4()

    for i in range(5):
        await coll._store_commit_and_edges(repo_uuid, "owner/repo", "owner", _commit_payload(i))

    await coll._flush_writes()

    conn = coll.pool._conn
    commit_calls = [c for c in conn.execute.await_args_list if "INSERT INTO github_commits" in c.args[0]]
    assert len(commit_calls) == 1
    edge_calls = [c for c in conn.executemany.await_args_list if "INSERT INTO github_edges" in c.args[0]]
    assert len(edge_calls) == 1
    edge_rows = edge_calls[0].args[1]
    assert len(edge_rows) == 10
    queue_calls = [c for c in conn.execute.await_args_list if "INSERT INTO github_spider_queue" in c.args[0] or "github_spider_queue" in c.args[0]]
    assert len(queue_calls) == 1
    assert coll._progress_count == 5
    assert conn.execute.await_count >= 1


@pytest.mark.asyncio
async def test_buffered_duplicate_edge_keys_merge_max_strength(monkeypatch):
    coll = _new_collector(monkeypatch)
    repo_uuid = uuid4()
    await coll._store_commit_and_edges(repo_uuid, "owner/repo", "owner", _commit_payload(1))
    await coll._store_commit_and_edges(repo_uuid, "owner/repo", "owner", _commit_payload(1, author="alice"))

    await coll._flush_writes()

    conn = coll.pool._conn
    edge_rows = next(c.args[1] for c in conn.executemany.await_args_list if "INSERT INTO github_edges" in c.args[0])
    author_rows = [r for r in edge_rows if r[3] == "commit_author"]
    assert len(author_rows) == 1
    assert author_rows[0][4] == 80


@pytest.mark.asyncio
async def test_buffered_edges_respect_depth_and_pending_cap_at_buffer_time(monkeypatch):
    monkeypatch.setenv("GITHUB_SPIDER_MAX_PENDING", "100")
    coll = _new_collector(monkeypatch)
    conn = coll.pool._conn
    conn.fetchval = AsyncMock(return_value=100)
    repo_uuid = uuid4()
    token = github_mod._SPIDER_ROW_DEPTH.set(3)
    try:
        await coll._store_commit_and_edges(repo_uuid, "owner/repo", "owner", _commit_payload(1))
    finally:
        github_mod._SPIDER_ROW_DEPTH.reset(token)

    await coll._flush_writes()

    queue_calls = [c for c in conn.execute.await_args_list if "github_spider_queue" in c.args[0]]
    assert queue_calls == []


@pytest.mark.asyncio
async def test_repo_content_flushes_buffered_writes_in_finally_on_exception(monkeypatch):
    coll = _new_collector(monkeypatch)
    repo_uuid = uuid4()
    coll.pool._conn.fetchrow = AsyncMock(return_value={"id": repo_uuid})
    coll._api_get = AsyncMock(return_value=None)

    async def _paginate(client, url, max_items=None):
        if "/commits" in url and "sha=" not in url:
            return [_commit_payload(1)]
        if "/issues" in url:
            return [{"id": 1, "number": 2, "title": "t", "body": "b", "state": "open", "comments": 0}]
        return []

    coll._paginate = AsyncMock(side_effect=_paginate)
    coll._upsert_issue = AsyncMock(side_effect=RuntimeError("issue boom"))

    with pytest.raises(RuntimeError, match="issue boom"):
        await coll._collect_repo_content(object(), "owner/repo", "1", "owner", repo_pid=123)

    conn = coll.pool._conn
    assert conn.executemany.await_count >= 1
    assert coll._edge_buf == {}
    assert coll._commit_buf == []


@pytest.mark.asyncio
async def test_weak_fanout_and_neighbors_use_buffered_flush(monkeypatch):
    coll = _new_collector(monkeypatch)
    coll._paginate = AsyncMock(return_value=[
        {"login": "alice", "type": "User"},
        {"login": "bob", "type": "User"},
    ])

    await coll._collect_weak_repo_fanout(object(), "owner/repo", "owner", 2)
    await coll._enqueue_neighbors(object(), "owner", 1)

    conn = coll.pool._conn
    edge_calls = [c for c in conn.executemany.await_args_list if "INSERT INTO github_edges" in c.args[0]]
    assert edge_calls
    assert conn.executemany.await_count >= 2
