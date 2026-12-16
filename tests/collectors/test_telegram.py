"""Tests for src/collectors/telegram.py — Wave 2 Batch E.

Pure-unit. Telethon is never imported live; every TelegramClient is a
MagicMock/AsyncMock stand-in. Exercises:

  • module helpers (_tg_json, _ext_from_mime, _is_flood_wait, SessionState)
  • TelegramCollector construction + feature gates
  • _dispatch hashing (deterministic + balanced)
  • collect() bail paths (missing api creds, no workers)
  • _process_spider_queue claim-and-mark loop
  • _handle_flood_wait state transitions
  • backfill_chat happy path + FloodWait path + bail path
  • collect_dialogs aggregation/dedup
  • collect_chat_members role classification
  • collect_user_profile w/ broken UserChangeTracker (must not crash)
  • download_message_media routing for photo/document/generic
  • cleanup() teardown sequence
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from src.collectors import telegram as tg_mod
from src.collectors.telegram import (
    EntityResolveDeferred,
    EntityUnresolvable,
    SessionState,
    TelegramCollector,
    TelegramWorker,
    _ext_from_mime,
    _format_exception,
    _is_flood_wait,
    _telegram_message_content_id,
    _tg_json,
)


@pytest.fixture(autouse=True)
def _telegram_tmp_vault(tmp_path, monkeypatch):
    """Point the vault root at a real tmp dir for every telegram test.

    The drive/vault default is now the fail-closed non-existent sentinel, so a
    media-writing test that does not set its own VAULT_ROOT would hit "vault root
    missing". Tests that set their own VAULT_ROOT override this (their
    monkeypatch applies after this fixture's); the reserve-active test patches
    the write gate directly, so a valid root here does not affect it.
    """
    auto_vault = tmp_path / "_auto_vault"
    (auto_vault / "media").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tg_mod, "VAULT_ROOT", auto_vault, raising=False)
    # BaseCollector sets self.drive_ok = check_drive() at construction; the
    # no-arg default resolves the fail-closed /nonexistent sentinel, so history
    # traversals would defer every media download to the DLQ. Treat the drive as
    # present for unit tests (the blob write itself only needs VAULT_ROOT above).
    monkeypatch.setattr("src.core.base_collector.check_drive", lambda *a, **k: True, raising=False)
    yield


# ── shared helpers ────────────────────────────────────────────────────────


class _FakeFloodWait(Exception):
    """Mimics telethon.errors.FloodWaitError without importing telethon."""

    def __init__(self, seconds: int = 5):
        super().__init__(f"flood wait {seconds}s")
        self.seconds = seconds

    # __name__ lookup uses type(exc).__name__ — name the class deliberately
    # so _is_flood_wait recognises it.

# Rename the class so type(exc).__name__ == "FloodWaitError".
_FakeFloodWait.__name__ = "FloodWaitError"


class _FakeFileReferenceExpired(Exception):
    """Mimics telethon.errors.FileReferenceExpiredError without importing telethon."""


_FakeFileReferenceExpired.__name__ = "FileReferenceExpiredError"


class _FakePool:
    """Minimal asyncpg-pool stand-in: pool.acquire() returns an async ctx
    manager whose __aenter__ yields a connection mock with execute/fetchrow.

    Smart fetchrow: returns a fake row with an 'id' UUID for platform_chat_id /
    platform_user_id / platform_message_id lookups (so the new UUID-resolution
    code paths in collect_chat_members / capture_reactions / etc. work in
    isolated tests). Tests that need fetchrow=None can overwrite ``conn.fetchrow``
    after construction.
    """

    def __init__(self):
        import uuid as _uuid
        self.conn = MagicMock()
        self.conn.execute = AsyncMock()

        async def _smart_fetchval(sql, *args, **kwargs):
            # These unit tests mock media downloads away, so the per-chat
            # DLQ pending-media count must read 0 — the generic True default
            # would make the post-traversal DLQ guard raise spuriously.
            sql_lc = str(sql).lower()
            if "dead_letter_queue" in sql_lc and "count(" in sql_lc:
                return 0
            return True

        self.conn.fetchval = AsyncMock(side_effect=_smart_fetchval)

        async def _smart_fetchrow(sql, *args, **kwargs):
            # Default behaviour: return a fake-id row for the common lookup
            # patterns the collector uses post-Phase-1.
            sql_lc = sql.lower() if isinstance(sql, str) else ""
            if (
                "from telegram_chats where platform_chat_id" in sql_lc
                or "from telegram_users where platform_user_id" in sql_lc
                or "from telegram_messages where platform_message_id" in sql_lc
            ):
                return {"id": _uuid.uuid4()}
            # INSERT … RETURNING id (used by _upsert_message)
            if "returning id" in sql_lc:
                return {"id": _uuid.uuid4()}
            return None

        self.conn.fetchrow = AsyncMock(side_effect=_smart_fetchrow)
        self.conn.fetch = AsyncMock(return_value=[])
        self.conn.executemany = AsyncMock()

    def acquire(self):
        conn = self.conn

        @asynccontextmanager
        async def _cm():
            yield conn

        return _cm()


def _aiter(seq):
    """Build an async iterator over `seq`."""

    async def _gen():
        for x in seq:
            yield x

    return _gen()


def _make_collector(monkeypatch, *, accounts=None, api_id="123", api_hash="x"):
    """Build a TelegramCollector with a fake pool + zero-or-more dummy
    accounts pre-installed, bypassing env-driven account loading."""
    monkeypatch.setenv("TELEGRAM_API_ID", api_id)
    monkeypatch.setenv("TELEGRAM_API_HASH", api_hash)
    monkeypatch.setenv("PROXIMITY_CACHE_ENABLED", "false")
    monkeypatch.setenv("COLLECTOR_TIER1_RAW_PAYLOADS_ENABLED", "0")
    # Avoid noisy disk scans
    monkeypatch.setattr(tg_mod, "logger", tg_mod.logger)  # no-op, kept for symmetry

    coll = TelegramCollector()
    pool = _FakePool()
    # Use set_pool so UserChangeTracker is wired (parity with runtime behaviour).
    coll.set_pool(pool)
    # Plug in the stable account list — bypass env loader
    if accounts is None:
        accounts = []
    coll.account_pool._accounts = list(accounts)
    return coll


def _make_worker(coll, *, name="acct1"):
    acct = SimpleNamespace(
        name=name,
        credentials={"api_id": "1", "api_hash": "h", "session": "s", "phone": "+1"},
    )
    w = TelegramWorker(coll, acct, worker_id=0)
    w.client = MagicMock()
    w.state = SessionState.CONNECTED
    return w


@pytest.mark.asyncio
async def test_history_baseline_records_each_connected_worker(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll._workers = [_make_worker(coll, name="one"), _make_worker(coll, name="two")]
    coll._record_history_throughput = AsyncMock()

    await coll._record_history_baseline()

    assert [call.args[0] for call in coll._record_history_throughput.await_args_list] == ["one", "two"]


def test_adaptive_history_runs_before_regular_target_dispatch():
    source = inspect.getsource(TelegramCollector.collect)

    assert source.index("Claim the initial bounded history window") < source.index(
        "# Dispatch targets to workers"
    )


def test_initial_spider_claim_starts_before_priority_dialog_enumeration():
    source = inspect.getsource(TelegramCollector.collect)

    assert source.index("spider_tasks =") < source.index("self._priority_backfill_task =")
    assert source.index("spider_tasks =") < source.index(
        "prioritizing pending channel targets after initial history claims"
    )


@pytest.mark.asyncio
async def test_linked_discussion_lookup_bounds_both_provider_requests(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    linked = SimpleNamespace(id=902)
    worker.client = AsyncMock(return_value=SimpleNamespace(
        full_chat=SimpleNamespace(linked_chat_id=902), chats=[]
    ))
    worker.client.get_entity = AsyncMock(return_value=linked)
    coll.wait_rate_limit = AsyncMock()
    monkeypatch.setenv("TELEGRAM_RESOLVE_TIMEOUT", "7")
    timeouts = []

    async def bounded(awaitable, timeout):
        timeouts.append(timeout)
        return await awaitable

    monkeypatch.setattr(tg_mod.asyncio, "wait_for", bounded)

    linked_id, entity = await coll._resolve_linked_discussion_entity(
        worker, SimpleNamespace(id=901), "901"
    )

    assert (linked_id, entity) == (902, linked)
    assert timeouts == [7.0, 7.0]


# ── module-level helpers ──────────────────────────────────────────────────


async def test_spawn_workers_disconnects_timed_out_worker(monkeypatch):
    acct = SimpleNamespace(
        name="slowacct",
        credentials={"api_id": "1", "api_hash": "h", "session": "s", "phone": "+1"},
    )
    coll = _make_collector(monkeypatch, accounts=[acct])
    disconnected = []

    async def fake_connect(self):
        return None

    async def fake_disconnect(self):
        disconnected.append(self.account.name)

    async def fake_wait_for(coro, timeout):
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(TelegramWorker, "connect", fake_connect)
    monkeypatch.setattr(TelegramWorker, "disconnect", fake_disconnect)
    monkeypatch.setattr(tg_mod.asyncio, "wait_for", fake_wait_for)

    live = await coll._spawn_workers()

    assert live == []
    assert disconnected == ["slowacct"]


def test_tg_json_handles_bytes_and_datetime():
    assert _tg_json(b"\xde\xad\xbe\xef") == "deadbeef"
    dt = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert _tg_json(dt) == dt.isoformat()
    # Anything else falls through to str()
    assert _tg_json(SessionState.INIT) == "SessionState.INIT"


def test_ext_from_mime_known_and_unknown():
    assert _ext_from_mime("image/jpeg") == "jpg"
    assert _ext_from_mime("VIDEO/MP4") == "mp4"
    assert _ext_from_mime("application/octet-stream") is None
    assert _ext_from_mime(None) is None
    assert _ext_from_mime("") is None


def test_is_flood_wait_detection():
    assert _is_flood_wait(_FakeFloodWait(10)) is True

    class _Other(Exception):
        seconds = 5

    # name not flood-related and seconds attr alone shouldn't match unless
    # the class name *contains* flood — guard against false positives.
    assert _is_flood_wait(_Other()) is False
    assert _is_flood_wait(RuntimeError("boom")) is False


def test_format_exception_keeps_blank_timeouts_readable():
    assert _format_exception(TimeoutError()) == "TimeoutError"
    assert _format_exception(RuntimeError("boom")) == "RuntimeError: boom"


@pytest.mark.asyncio
async def test_upsert_message_extracts_links(monkeypatch):
    coll = _make_collector(monkeypatch)
    message = SimpleNamespace(
        id=12,
        sender_id=77,
        message="join https://t.me/example and read https://example.com/page.",
        caption=None,
        photo=False,
        video=False,
        voice=False,
        date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        pinned=False,
        reactions=None,
        media=None,
        to_dict=lambda: {"id": 12, "message": "with links"},
    )

    await coll._upsert_message(message, chat_id=55, sender_uuid="sender-uuid")

    link_calls = [
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO discovered_links" in c.args[0]
    ]
    assert len(link_calls) == 2
    assert {c.args[6] for c in link_calls} == {
        "https://t.me/example",
        "https://example.com/page",
    }
    assert all(c.args[1] == "telegram" for c in link_calls)
    assert all(c.args[3] == "55:12" for c in link_calls)


@pytest.mark.asyncio
async def test_upsert_message_records_mentions(monkeypatch):
    coll = _make_collector(monkeypatch)
    message = SimpleNamespace(
        id=13,
        sender_id=77,
        message="hi @AliceDemo see https://t.me/BobDemo",
        caption=None,
        photo=False,
        video=False,
        voice=False,
        date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        pinned=False,
        reactions=None,
        media=None,
        action=None,
        entities=[],
        caption_entities=[],
        to_dict=lambda: {"id": 13, "message": "with mentions"},
    )

    await coll._upsert_message(message, chat_id=55, sender_uuid="sender-uuid")

    mention_calls = [
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO telegram_message_mentions" in c.args[0]
    ]
    assert len(mention_calls) == 2
    assert {c.args[3] for c in mention_calls} == {"alicedemo", "bobdemo"}

    queue_calls = [
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO telegram_spider_queue" in c.args[0]
        and "'mention'" in c.args[0]
    ]
    assert {c.args[1] for c in queue_calls} == {"alicedemo", "bobdemo"}

    edge_calls = [
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO graph_edges" in c.args[0]
    ]
    assert {c.args[2] for c in edge_calls} == {"alicedemo", "bobdemo"}


def test_extract_message_mentions_from_dict_entities(monkeypatch):
    coll = _make_collector(monkeypatch)
    message = SimpleNamespace(
        message="read this",
        caption=None,
        entities=[
            {
                "_": "MessageEntityTextUrl",
                "offset": 0,
                "length": 4,
                "url": "https://t.me/HiddenDemo",
            },
            {
                "_": "MessageEntityMentionName",
                "offset": 5,
                "length": 4,
                "user_id": 123456,
            },
        ],
        caption_entities=[],
    )

    mentions = coll._extract_message_mentions(message)
    assert any(m["username"] == "hiddendemo" for m in mentions)
    assert any(m["user_id"] == "123456" for m in mentions)


def test_session_state_enum_complete():
    # The enum is the worker FSM contract — nail down its members so
    # downstream callers (state == CONNECTED checks) don't silently break.
    assert SessionState.INIT.value == "init"
    assert SessionState.CONNECTING.value == "connecting"
    assert SessionState.CONNECTED.value == "connected"


@pytest.mark.asyncio
async def test_mark_runtime_healthy_clears_stale_source_health(monkeypatch):
    coll = _make_collector(monkeypatch)

    await coll._mark_runtime_healthy("connected")

    sql = coll.pool.conn.execute.await_args.args[0]
    assert "INSERT INTO source_health" in sql
    assert "last_error=NULL" in sql
    assert "status='running'" in sql


# ── construction + feature gate ───────────────────────────────────────────


def test_constructor_picks_up_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_ID", "999")
    monkeypatch.setenv("TELEGRAM_API_HASH", "abc")
    monkeypatch.setenv("TELEGRAM_BATCH_SIZE", "42")
    monkeypatch.setenv("TELEGRAM_MAX_MEDIA_SIZE_MB", "7")
    monkeypatch.setenv("TELEGRAM_BACKFILL_ENABLED", "false")
    monkeypatch.setenv("TELEGRAM_STORY_SCAN_ENABLED", "false")
    monkeypatch.setenv("TELEGRAM_GROUP_JOIN_ENABLED", "false")

    coll = TelegramCollector()
    assert coll._api_id == "999"
    assert coll._api_hash == "abc"
    assert coll._batch_size == 42
    assert coll._max_media_size == 7 * 1024 * 1024
    assert coll._backfill_enabled is False
    assert coll._story_enabled is False
    assert coll._group_join_enabled is False
    assert coll.SOURCE_NAME == "telegram"
    assert coll._workers == []
    assert coll._primary_client is None
    assert coll._realtime_running is False


def test_constructor_uses_bounded_join_jitter(monkeypatch):
    monkeypatch.setenv("TELEGRAM_JOIN_JITTER", "12")
    coll = _make_collector(monkeypatch)
    assert coll._join_jitter == 12


def test_telegram_message_content_id_is_chat_scoped():
    assert _telegram_message_content_id("12345", 99) == "12345_99"


def test_parse_telegram_link_target():
    assert TelegramCollector._parse_telegram_link_target(
        "https://t.me/+AbCdEf123"
    ) == {"kind": "invite", "invite_hash": "AbCdEf123"}
    assert TelegramCollector._parse_telegram_link_target(
        "https://t.me/joinchat/InviteHash"
    ) == {"kind": "invite", "invite_hash": "InviteHash"}
    assert TelegramCollector._parse_telegram_link_target(
        "https://t.me/s/SomeChannel/123"
    ) == {"kind": "public", "username": "somechannel"}
    assert TelegramCollector._parse_telegram_link_target(
        "https://t.me/c/123/456"
    ) is None


@pytest.mark.asyncio
async def test_process_join_queue_times_out_hanging_link(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    coll._workers = [_make_worker(coll)]
    coll._join_links_max_per_cycle = 1
    coll._join_link_timeout = 0.01
    coll.pool.conn.fetch = AsyncMock(
        return_value=[{
            "id": 1, "url": "https://t.me/+InviteHash",
            "approval_id": "approval-1", "account_name": "acct1",
        }]
    )

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(coll, "_visit_telegram_link", _hang)
    with caplog.at_level("WARNING", logger="src.collectors.telegram"):
        processed = await coll._process_join_queue()

    assert processed == 1
    assert any("telegram link visit timed out" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_process_join_queue_skips_cooling_spider_accounts(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll._workers = [_make_worker(coll)]
    coll._worker_can_resolve = MagicMock(return_value=False)

    processed = await coll._process_join_queue()

    assert processed == 0
    coll.pool.conn.fetch.assert_not_awaited()


def test_spider_allowlist_matches_worker_account(monkeypatch):
    monkeypatch.setenv("TELEGRAM_SPIDER_ACCOUNTS", "acct2, acct3")
    coll = _make_collector(monkeypatch)
    assert coll._is_spider_allowed(_make_worker(coll, name="acct2")) is True
    assert coll._is_spider_allowed(_make_worker(coll, name="acct1")) is False


def test_account_media_dir_isolated_per_session(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_SESSION", "alice/?weird")
    coll = _make_collector(monkeypatch)
    # Force media_dir into a tmp path so the test never writes into the
    # production drive root.
    monkeypatch.setattr(
        type(coll), "media_dir",
        property(lambda self: tmp_path),
    )
    p = coll.account_media_dir
    assert p.parent == tmp_path
    # sanitized: '/' and '?' shouldn't survive into the directory name
    assert "/" not in p.name
    assert "?" not in p.name
    assert p.is_dir()


# ── _dispatch ─────────────────────────────────────────────────────────────


def test_dispatch_partitions_targets_deterministically(monkeypatch):
    coll = _make_collector(monkeypatch)
    targets = [f"chat-{i}" for i in range(20)]
    a = coll._dispatch(targets, 4)
    b = coll._dispatch(targets, 4)
    assert a == b  # deterministic
    flat = [t for bucket in a for t in bucket]
    assert sorted(flat) == sorted(targets)
    assert len(a) == 4
    # Each target ends up in EXACTLY one bucket — no duplication
    assert len({t for bucket in a for t in bucket}) == len(targets)


def test_dispatch_with_one_worker_keeps_all_targets():
    coll = TelegramCollector.__new__(TelegramCollector)
    out = coll._dispatch(["a", "b", "c"], 1)
    assert out == [["a", "b", "c"]]


# ── collect() bail paths ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_collect_bails_without_api_credentials(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_API_ID", "")
    monkeypatch.setenv("TELEGRAM_API_HASH", "")
    coll = TelegramCollector()
    coll.pool = _FakePool()
    sleep = AsyncMock()
    monkeypatch.setattr(tg_mod.asyncio, "sleep", sleep)

    with caplog.at_level("ERROR", logger="src.collectors.telegram"):
        out = await coll.collect(["@somechan"])
    sleep.assert_not_awaited()
    assert out is None  # no return value, just an early-out
    assert any("API_ID" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_collect_bails_when_no_workers_connect(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    coll._spawn_workers = AsyncMock(return_value=[])
    sleep = AsyncMock()
    monkeypatch.setattr(tg_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(tg_mod.asyncio, "get_event_loop", lambda: SimpleNamespace(time=lambda: 100.0))
    with caplog.at_level("ERROR", logger="src.collectors.telegram"):
        await coll.collect(["@a"])
    assert any("No Telegram workers" in r.getMessage() for r in caplog.records)
    sleep.assert_awaited_once_with(30)


@pytest.mark.asyncio
async def test_priority_backfills_promote_both_accounts_without_resetting_queue(monkeypatch):
    coll = _make_collector(monkeypatch)
    bryan = _make_worker(coll, name="bryanseah234")
    xinyi = _make_worker(coll, name="xinyi")
    coll._workers = [bryan, xinyi]
    coll.collect_dialogs = AsyncMock(return_value=[{"platform_chat_id": "42", "title": "Group"}])
    coll._spider_enqueue = AsyncMock(return_value=1)
    monkeypatch.setenv("TELEGRAM_PRIORITY_ACCOUNTS", "bryanseah234,xinyi")

    await coll._queue_priority_account_backfills()

    assert coll.collect_dialogs.await_args_list == [
        call(workers=(bryan,), exclude_chat_ids={"777000"}),
        call(workers=(xinyi,), exclude_chat_ids={"777000"}),
    ]
    assert coll._spider_enqueue.await_args_list == [
        call([{"platform_chat_id": "42", "title": "Group"}], "priority:bryanseah234", priority=-1000),
        call([{"platform_chat_id": "42", "title": "Group"}], "priority:xinyi", priority=-1000),
    ]


# ── _handle_flood_wait ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handle_flood_wait_records_and_sleeps(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.account_pool.record_flood_wait = MagicMock()
    sleeps: list[float] = []

    async def _fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(tg_mod.asyncio, "sleep", _fake_sleep)

    err = _FakeFloodWait(seconds=12)
    await coll._handle_flood_wait(worker, err)

    coll.account_pool.record_flood_wait.assert_called_once_with(worker.account.name, 12.0)
    event_call = next(
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO rate_limit_events" in c.args[0]
    )
    assert event_call.args[1:7] == (
        "telegram",
        worker.account.name,
        "flood_wait",
        429,
        12,
        "Telegram FloodWaitError",
    )
    metadata = json.loads(event_call.args[7])
    assert metadata["exception"] == "FloodWaitError"
    assert metadata["wait_seconds"] == 12
    assert sleeps == [12]  # min(12, 300) == 12
    assert worker.state == SessionState.CONNECTED


@pytest.mark.asyncio
async def test_handle_flood_wait_caps_sleep_at_300(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.account_pool.record_flood_wait = MagicMock()
    sleeps: list[float] = []

    async def _fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(tg_mod.asyncio, "sleep", _fake_sleep)
    await coll._handle_flood_wait(worker, _FakeFloodWait(seconds=9_999))
    assert sleeps == [300]
    coll.account_pool.record_flood_wait.assert_called_once_with(worker.account.name, 9999.0)
    event_call = next(
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO rate_limit_events" in c.args[0]
    )
    assert event_call.args[5] == 9999


@pytest.mark.asyncio
async def test_handle_flood_wait_can_pin_without_sleep(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.account_pool.record_flood_wait = MagicMock()
    sleeps: list[float] = []

    async def _fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(tg_mod.asyncio, "sleep", _fake_sleep)
    await coll._handle_flood_wait(worker, _FakeFloodWait(seconds=77), sleep=False)

    assert sleeps == []
    assert worker.state == SessionState.FLOOD_WAIT
    coll.account_pool.record_flood_wait.assert_called_once_with(worker.account.name, 77.0)
    event_call = next(
        c for c in coll.pool.conn.execute.await_args_list
        if "INSERT INTO rate_limit_events" in c.args[0]
    )
    assert event_call.args[5] == 77


def test_collect_chat_checkpoints_seen_messages_not_only_media():
    # After PERF-004 sub-plan 4C step 10 the ``_collect_chat`` body lives in
    # ``src/collectors/telegram/collector.py`` rather than ``__init__.py``.
    # ``inspect.getsource`` resolves the method wherever it currently lives,
    # so this regression check no longer depends on a fixed file layout.
    import inspect
    block = inspect.getsource(tg_mod.TelegramCollector._collect_chat)

    assert "seen_count += 1" in block
    assert "last_seen_message_id = int(message.id)" in block
    assert "if seen_count % self._batch_size == 0" in block
    assert "if last_seen_message_id is not None:" in block
    assert "save_chat_progress(chat_id, last_seen_message_id)" in block
    assert "_resolve_chat_min_id(chat_id)" in block
    assert "save_progress(str(last_seen_message_id))" not in block
    assert "if count % self._batch_size" not in block


# ── chat-scoped checkpoints (task 16) ─────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_cursor_store_roundtrips_numeric_and_ignores_non_numeric():
    from src.core.checkpoint import CheckpointManager

    mgr = CheckpointManager("telegram")
    pool = _FakePool()
    mgr.set_pool(pool)

    async def _empty_then_saved(sql, *args, **kwargs):
        if "SELECT last_processed_id FROM service_cursors" in sql:
            return None
        if "INSERT INTO service_cursors" in sql and "RETURNING last_processed_id" in sql:
            return {"last_processed_id": args[1]}
        return {"last_processed_id": "4567"}

    pool.conn.fetchrow = AsyncMock(side_effect=_empty_then_saved)

    await mgr.save_chat_progress("100200", 4567)
    assert pool.conn.fetchrow.await_count == 2
    sql, key, value, _stamp, expected = pool.conn.fetchrow.await_args.args
    assert "INSERT INTO service_cursors" in sql
    assert "IS NOT DISTINCT FROM $4" in sql
    assert key == "telegram:chat:100200"
    assert value == "4567"
    assert expected is None

    pool.conn.fetchrow = AsyncMock(return_value={"last_processed_id": "4567"})
    assert await mgr.load_chat_progress("100200") == 4567

    pool.conn.fetchrow = AsyncMock(return_value={"last_processed_id": "@somechannel"})
    assert await mgr.load_chat_progress("100200") is None

    pool.conn.fetchrow = AsyncMock(return_value={"last_processed_id": None})
    assert await mgr.load_chat_progress("100200") is None

    pool.conn.fetchrow = AsyncMock(return_value=None)
    assert await mgr.load_chat_progress("100200") is None


@pytest.mark.asyncio
async def test_resolve_chat_min_id_seeds_only_from_chat_cursor(monkeypatch):
    coll = _make_collector(monkeypatch)
    # Legacy global cursor values (numeric or target string) must never seed a chat.
    coll.checkpoint.last_processed_id = "@legacy_target"
    coll.checkpoint.load_chat_progress = AsyncMock(return_value=4242)
    assert await coll._resolve_chat_min_id("1001") == 4242

    coll.checkpoint.last_processed_id = "8888"
    coll.checkpoint.load_chat_progress = AsyncMock(return_value=77)
    assert await coll._resolve_chat_min_id("1001") == 77


@pytest.mark.asyncio
async def test_resolve_chat_min_id_legacy_target_schedules_full_backfill(
    monkeypatch, caplog
):
    coll = _make_collector(monkeypatch)
    coll.checkpoint.last_processed_id = "@legacy_target"
    coll.checkpoint.load_chat_progress = AsyncMock(return_value=None)

    with caplog.at_level("WARNING", logger="src.collectors.telegram"):
        assert await coll._resolve_chat_min_id("1001") == 0
    assert any(
        "legacy" in r.getMessage().lower() and "backfill" in r.getMessage().lower()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_resolve_chat_min_id_legacy_numeric_global_is_not_a_chat_seed(
    monkeypatch, caplog
):
    coll = _make_collector(monkeypatch)
    coll.checkpoint.last_processed_id = "8888"
    coll.checkpoint.load_chat_progress = AsyncMock(return_value=None)

    assert await coll._resolve_chat_min_id("1001") == 0


def _stub_chat_pipeline(coll, streams_by_chat):
    """Stub every side-effect collaborator of _collect_chat; return the
    (min_id, entity.id) pairs observed on client.iter_messages calls."""

    async def _fake_resolve(w, target):
        entity = SimpleNamespace(
            id=int(target), title=f"chat{target}", username=None,
            broadcast=False, megagroup=False,
        )
        return w, entity

    coll._resolve_entity_any_worker = AsyncMock(side_effect=_fake_resolve)
    coll._upsert_chat = AsyncMock()
    coll._collect_profile_photo = AsyncMock()
    coll.wait_rate_limit = AsyncMock()
    coll._upsert_message = AsyncMock()
    coll._enqueue_forward_edges = AsyncMock()
    coll._download_any_message_media = AsyncMock(return_value=True)
    coll.collect_chat_members = AsyncMock()

    observed = []

    def _attach(worker):
        def _iter_messages(*args, **kwargs):
            observed.append((kwargs.get("min_id"), args[0].id))
            ids = streams_by_chat[str(args[0].id)].pop(0) if streams_by_chat[
                str(args[0].id)
            ] else []
            return _aiter([SimpleNamespace(id=i, sender_id=None) for i in ids])

        worker.client.iter_messages = _iter_messages
        return observed

    return _attach, observed


@pytest.mark.asyncio
async def test_collect_chat_cursors_independent_across_chats_and_resume(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._batch_size = 2

    streams = {
        "1001": [[101, 102, 103], [104, 105]],
        "2002": [[7, 8], [9]],
    }
    attach, observed = _stub_chat_pipeline(coll, streams)
    attach(worker)

    loads = {"1001": None, "2002": None}
    saved = []

    async def _fake_load(chat_id):
        return loads[chat_id]

    async def _fake_save(chat_id, message_id):
        saved.append((chat_id, message_id))
        loads[chat_id] = message_id

    coll.checkpoint.load_chat_progress = AsyncMock(side_effect=_fake_load)
    coll.checkpoint.save_chat_progress = AsyncMock(side_effect=_fake_save)
    coll.checkpoint.save_progress = AsyncMock()

    await coll._collect_chat(worker, "1001")
    await coll._collect_chat(worker, "2002")
    # First pass: both chats start from 0 — never from each other's ids.
    assert observed == [(0, 1001), (0, 2002)]
    assert loads == {"1001": 103, "2002": 8}

    # Restart simulation: each chat resumes at its OWN cursor, not the other's.
    await coll._collect_chat(worker, "1001")
    await coll._collect_chat(worker, "2002")
    assert observed == [(0, 1001), (0, 2002), (103, 1001), (8, 2002)]
    assert loads == {"1001": 105, "2002": 9}

    # Collection must not write the chat-ambiguous service-level cursor.
    coll.checkpoint.save_progress.assert_not_awaited()


@pytest.mark.asyncio
async def test_collect_chat_legacy_target_cursor_backfills_without_numeric_seed(
    monkeypatch, caplog
):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._batch_size = 5

    streams = {"3003": [[11, 12]]}
    attach, observed = _stub_chat_pipeline(coll, streams)
    attach(worker)

    coll.checkpoint.load_chat_progress = AsyncMock(return_value=None)
    coll.checkpoint.save_chat_progress = AsyncMock()
    coll.checkpoint.last_processed_id = "@legacy_target"
    coll.checkpoint.save_progress = AsyncMock()

    with caplog.at_level("WARNING", logger="src.collectors.telegram"):
        await coll._collect_chat(worker, "3003")

    # Full safe backfill: min_id=0 explicitly, never the legacy global value.
    assert observed == [(0, 3003)]
    assert any(
        "legacy" in r.getMessage().lower() and "backfill" in r.getMessage().lower()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
    coll.checkpoint.save_progress.assert_not_awaited()


@pytest.mark.asyncio
async def test_collect_chat_history_window_checkpoints_and_defers_completion(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    streams = {"3005": [[11, 12, 13]]}
    attach, _ = _stub_chat_pipeline(coll, streams)
    attach(worker)
    coll._history_window_limits = {"3005": 2}
    coll.checkpoint.load_chat_progress = AsyncMock(return_value=0)
    coll.checkpoint.save_chat_progress = AsyncMock()
    coll.mark_target_collected = AsyncMock()

    assert await coll._collect_chat(worker, "3005") == 2
    coll.checkpoint.save_chat_progress.assert_awaited_with("3005", 12)
    coll.mark_target_collected.assert_not_awaited()
    assert "3005" in coll._history_windowed_chats


@pytest.mark.asyncio
async def test_collect_chat_defers_an_unresponsive_history_iterator_without_penalty(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    entity = SimpleNamespace(
        id=3004, title="Slow chat", username=None, broadcast=False, megagroup=False,
    )
    coll._resolve_entity_any_worker = AsyncMock(return_value=(worker, entity))
    coll._upsert_chat = AsyncMock()
    coll._collect_profile_photo = AsyncMock()
    coll.collect_chat_members = AsyncMock()
    coll.checkpoint.load_chat_progress = AsyncMock(return_value=0)
    coll.checkpoint.save_chat_progress = AsyncMock()
    monkeypatch.setenv("TELEGRAM_HISTORY_MESSAGE_TIMEOUT", "0.01")

    release = asyncio.Event()

    async def _stalled_iterator():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        yield SimpleNamespace(id=1, sender_id=None)  # pragma: no cover

    worker.client.iter_messages = lambda *_args, **_kwargs: _stalled_iterator()

    with pytest.raises(EntityResolveDeferred, match="history iterator timed out"):
        await coll._collect_chat(worker, "3004")

    coll.checkpoint.save_chat_progress.assert_not_awaited()
    pending = worker._history_message_task
    assert pending is not None and not pending.done()
    release.set()
    await pending
    assert worker._history_message_task is None


@pytest.mark.asyncio
async def test_upsert_sender_skips_a_stalled_provider_lookup(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    monkeypatch.setenv("TELEGRAM_RESOLVE_TIMEOUT", "0.01")
    release = asyncio.Event()

    async def _stalled_lookup(_platform_user_id):
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return SimpleNamespace(id=1)  # pragma: no cover

    worker.client.get_entity = _stalled_lookup

    assert await coll._upsert_sender(worker, 1) is None
    pending = worker._sender_lookup_task
    assert pending is not None and not pending.done()
    release.set()
    await pending
    assert worker._sender_lookup_task is None


class _ServerOrderFakeClient:
    """iter_messages with genuine Telegram ordering semantics.

    Yields ids strictly greater than ``min_id`` — ascending when
    ``reverse=True`` (oldest→newest), descending otherwise (Telethon's
    newest-first default). The descending branch exists so a traversal
    regression actually fails the test: a newest-first stream with a rising
    min_id checkpoint strands every id below the last save.
    """

    def __init__(self, ids):
        self.ids = list(ids)
        self.calls: list[dict] = []

    def iter_messages(self, entity, **kwargs):
        self.calls.append(dict(kwargs))
        min_id = kwargs.get("min_id") or 0
        remaining = [i for i in self.ids if i > min_id]
        if kwargs.get("reverse"):
            remaining.sort()
        else:
            remaining.sort(reverse=True)
        return _aiter([SimpleNamespace(id=i, sender_id=None) for i in remaining])


@pytest.mark.asyncio
async def test_full_history_traversal_is_ordered_resumable_and_gap_free(monkeypatch):
    """GAP-4 synthetic 100-message proof of the traversal contract.

    Contract (task 17): ``iter_messages(entity, min_id=<chat cursor>,
    reverse=True, limit=None)`` — oldest→newest, bounded below by the
    chat-scoped cursor. First run imports ids 1..100 exactly once; second
    run imports 0 old messages; an interrupted run resumes at its persisted
    cursor with no gaps and no duplicate inserts.
    """
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._batch_size = 2

    async def _fake_resolve(w, target):
        entity = SimpleNamespace(
            id=int(target), title=f"chat{target}", username=None,
            broadcast=False, megagroup=False,
        )
        return w, entity

    coll._resolve_entity_any_worker = AsyncMock(side_effect=_fake_resolve)
    coll._upsert_chat = AsyncMock()
    coll._collect_profile_photo = AsyncMock()
    coll.wait_rate_limit = AsyncMock()
    coll._enqueue_forward_edges = AsyncMock()
    coll._download_any_message_media = AsyncMock(return_value=False)
    coll.collect_chat_members = AsyncMock()

    fake = _ServerOrderFakeClient(list(range(1, 101)))
    worker.client.iter_messages = fake.iter_messages

    cursors: dict[str, int | None] = {"700": None}

    async def _load(chat_id):
        return cursors.get(chat_id)

    async def _save(chat_id, message_id):
        cursors[chat_id] = message_id

    coll.checkpoint.load_chat_progress = AsyncMock(side_effect=_load)
    coll.checkpoint.save_chat_progress = AsyncMock(side_effect=_save)
    coll.checkpoint.last_processed_id = None
    coll.checkpoint.save_progress = AsyncMock()

    collected: list[int] = []
    insert_counts: dict[int, int] = {}

    async def _record(message, *_args, **_kwargs):
        collected.append(message.id)
        insert_counts[message.id] = insert_counts.get(message.id, 0) + 1

    coll._upsert_message = AsyncMock(side_effect=_record)

    # Run 1: full ascending backfill — all 100 ids collected exactly once.
    await coll._collect_chat(worker, "700")
    assert sorted(collected) == list(range(1, 101))
    assert len(set(collected)) == 100
    assert cursors["700"] == 100
    assert fake.calls and all(call.get("reverse") is True for call in fake.calls)
    assert fake.calls[0]["min_id"] == 0

    # Run 2: rerun imports 0 old messages; only genuinely new ones.
    collected.clear()
    fake.ids = list(range(1, 103))
    await coll._collect_chat(worker, "700")
    assert collected == [101, 102]
    assert cursors["700"] == 102
    assert fake.calls[-1]["min_id"] == 100

    # Run 3: interrupted after 3 of the 4 new messages. Ascending order keeps
    # the persisted cursor exactly at the last processed id.
    collected.clear()
    fake.ids = list(range(1, 107))

    async def _record_and_stop(message, *_args, **_kwargs):
        await _record(message)
        if len(collected) >= 3:
            coll._stop.set()

    coll._upsert_message = AsyncMock(side_effect=_record_and_stop)
    await coll._collect_chat(worker, "700")
    assert collected == [103, 104, 105]
    assert cursors["700"] == 105

    # Run 4: resume from the persisted cursor — the remaining id arrives, no
    # gap between the interruption point and the resume.
    coll._stop.clear()
    collected.clear()
    coll._upsert_message = AsyncMock(side_effect=_record)
    await coll._collect_chat(worker, "700")
    assert collected == [106]
    assert cursors["700"] == 106
    assert fake.calls[-1]["min_id"] == 105

    # No duplicate inserts across every run; union covers ids 1..106.
    assert set(insert_counts) == set(range(1, 107))
    assert all(count == 1 for count in insert_counts.values())


@pytest.mark.asyncio
async def test_run_targets_never_writes_target_string_into_service_cursor(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._collect_chat = AsyncMock()
    coll.checkpoint.save_progress = AsyncMock()
    coll.checkpoint.touch = AsyncMock()
    coll.account_pool.record_success = MagicMock()

    await worker.run_targets(["@somechannel"])

    coll.checkpoint.touch.assert_awaited_once()
    coll.checkpoint.save_progress.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_unresolvable_target_does_not_penalize_account(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._collect_chat = AsyncMock(side_effect=EntityUnresolvable("no connected account owns entity 'bad'"))
    coll._mark_collection_target_error = AsyncMock()
    coll.send_to_dlq = AsyncMock()
    coll.account_pool.record_error_classified = MagicMock()
    coll.account_pool.record_success = MagicMock()

    await worker.run_targets(["bad"])

    coll.account_pool.record_error_classified.assert_not_called()
    coll.account_pool.record_success.assert_not_called()
    coll._mark_collection_target_error.assert_awaited_once()
    args = coll._mark_collection_target_error.await_args.args
    assert args[0] == "bad"
    assert args[1] == "unresolvable"
    coll.send_to_dlq.assert_awaited_once()
    assert coll._target_unresolvable_until("bad") > 0


@pytest.mark.asyncio
async def test_resolve_rejects_account_name_target_without_network(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll, name="shotsbyseah234")
    worker.client.get_entity = AsyncMock()
    coll._workers = [worker]

    with pytest.raises(EntityUnresolvable, match="connected Telegram account name"):
        await coll._resolve_entity_any_worker(worker, "shotsbyseah234")

    worker.client.get_entity.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_uses_marked_channel_form_for_bare_queue_id(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    entity = SimpleNamespace(id=123, title="Owned channel")
    worker.client.get_entity = AsyncMock(
        side_effect=[ValueError("not a user"), ValueError("not a username"), entity]
    )
    coll._workers = [worker]

    owner, resolved = await coll._resolve_entity_any_worker(worker, "123")

    assert owner is worker
    assert resolved is entity
    assert [call.args[0] for call in worker.client.get_entity.await_args_list] == [
        123, "123", -1_000_000_000_123,
    ]


@pytest.mark.asyncio
async def test_worker_deferred_target_does_not_penalize_account(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._collect_chat = AsyncMock(side_effect=EntityResolveDeferred("account unavailable or in cooldown"))
    coll._mark_collection_target_error = AsyncMock()
    coll.send_to_dlq = AsyncMock()
    coll.account_pool.record_error_classified = MagicMock()
    coll.account_pool.record_success = MagicMock()

    await worker.run_targets(["chat"])

    coll.account_pool.record_error_classified.assert_not_called()
    coll.account_pool.record_success.assert_not_called()
    coll.send_to_dlq.assert_not_called()
    coll._mark_collection_target_error.assert_awaited_once()
    args = coll._mark_collection_target_error.await_args.args
    assert args[0] == "chat"
    assert args[1] == "pending"


@pytest.mark.asyncio
async def test_resolve_sweep_uses_local_session_cache_only_by_default(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    worker.client.session = SimpleNamespace(get_input_entity=MagicMock(side_effect=ValueError("cold cache")))
    worker.client.get_input_entity = AsyncMock()
    coll._workers = [worker]

    verdict = await coll._resolves_on_any_worker("123")

    assert verdict == "transient"
    worker.client.get_input_entity.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_sweep_network_flood_aborts_without_sleep(monkeypatch):
    monkeypatch.setenv("TELEGRAM_RESOLVE_SWEEP_ALLOW_NETWORK", "true")
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    worker.client.session = SimpleNamespace(get_input_entity=MagicMock(side_effect=ValueError("cold cache")))
    worker.client.get_input_entity = AsyncMock(side_effect=_FakeFloodWait(seconds=44))
    coll._handle_flood_wait = AsyncMock()
    coll._workers = [worker]

    verdict = await coll._resolves_on_any_worker("123")

    assert verdict == "rate_limited"
    coll._handle_flood_wait.assert_awaited_once()
    assert coll._handle_flood_wait.await_args.kwargs == {"sleep": False}


@pytest.mark.asyncio
async def test_sweep_resolve_pending_pauses_after_rate_limit(monkeypatch):
    monkeypatch.setenv("TELEGRAM_RESOLVE_SWEEP_ENABLED", "1")
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]
    coll.pool.conn.fetch = AsyncMock(
        return_value=[
            {"platform_chat_id": "1"},
            {"platform_chat_id": "2"},
        ]
    )
    coll._resolves_on_any_worker = AsyncMock(return_value="rate_limited")

    out = await coll._sweep_resolve_pending()

    assert out == {"checked": 1, "resolvable": 0, "unresolvable": 0, "transient": 1}
    coll._resolves_on_any_worker.assert_awaited_once_with("1")


@pytest.mark.asyncio
async def test_restore_flood_waits_from_events_locks_known_account(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll.account_pool.add_account("acct1", credentials={})
    coll.pool.conn.fetch = AsyncMock(
        return_value=[
            {
                "account": "acct1",
                "cooldown_until": datetime.now(timezone.utc) + timedelta(seconds=60),
            }
        ]
    )

    restored = await coll._restore_flood_waits_from_events()

    assert restored == 1
    assert coll.account_pool.is_available("acct1") is False


# ── _process_spider_queue ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_process_spider_queue_claims_and_marks_completed(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)

    # First fetchrow returns a job, second returns None to terminate.
    coll.pool.conn.fetchrow.side_effect = [
        {"platform_chat_id": "123", "title": "Sample"},
        None,
    ]
    coll._collect_chat = AsyncMock()

    await coll._process_spider_queue(worker)

    coll._collect_chat.assert_awaited_once_with(worker, "123")
    claim_query = coll.pool.conn.fetchrow.await_args_list[0].args[0]
    assert "telegram_user_accounts a" in claim_query
    assert claim_query.index("q.priority ASC") < claim_query.index("owned_chat DESC")
    assert "owned_chat DESC" in claim_query
    assert "telegram_chats c" in claim_query
    assert "known_chat DESC" in claim_query
    # 'completed' UPDATE must fire exactly once; failed path NOT taken
    completed_calls = [
        c for c in coll.pool.conn.execute.await_args_list
        if "completed" in c.args[0]
    ]
    assert len(completed_calls) == 1


@pytest.mark.asyncio
async def test_process_spider_queue_requeues_a_clean_history_window(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.pool.conn.fetchrow.side_effect = [
        {"platform_chat_id": "123", "title": "Sample"},
        None,
    ]

    async def collect(_worker, chat_id):
        coll._history_windowed_chats.add(chat_id)
        return 2

    coll._collect_chat = collect
    await coll._process_spider_queue(worker)

    status_calls = [
        call for call in coll.pool.conn.execute.await_args_list
        if "CASE WHEN $2 THEN 'pending'" in call.args[0]
    ]
    assert len(status_calls) == 1
    assert status_calls[0].args[1:] == ("123", True)
    assert coll._history_scheduler.snapshot(worker.account.name)["claim_budget"] == 1


@pytest.mark.asyncio
async def test_process_spider_queue_skips_when_worker_account_cooling_down(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll.account_pool.add_account("acct1", credentials={})
    coll.account_pool.record_flood_wait("acct1", 60)
    worker = _make_worker(coll, name="acct1")
    coll._collect_chat = AsyncMock()

    processed = await coll._process_spider_queue(worker)

    assert processed == 0
    coll.pool.conn.fetchrow.assert_not_awaited()
    coll._collect_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_spider_queue_does_not_retry_deferred_chat_within_cycle(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    monkeypatch.setenv("TELEGRAM_SPIDER_MAX_PER_CYCLE", "2")
    claim_count = 0

    async def fetch_claim(sql, *args):
        nonlocal claim_count
        assert "ranked AS" in sql
        claim_count += 1
        if args and args[0]:
            return None
        if claim_count <= 3:
            return {"platform_chat_id": "123", "title": "Deferred"}
        return None

    coll.pool.conn.fetchrow.side_effect = fetch_claim
    coll._collect_chat = AsyncMock(
        side_effect=EntityResolveDeferred("account unavailable or in cooldown")
    )
    coll._record_history_throughput = AsyncMock()

    await coll._process_spider_queue(worker)

    coll._collect_chat.assert_awaited_once_with(worker, "123")
    claim_calls = [
        call for call in coll.pool.conn.fetchrow.await_args_list
        if "ranked AS" in call.args[0]
    ]
    assert len(claim_calls) == 1
    assert claim_calls[0].args[1] == []
    assert coll._record_history_throughput.await_count == 2
    coll._record_history_throughput.assert_any_await(worker.account.name)


@pytest.mark.asyncio
async def test_process_spider_queue_records_unresolvable_claim_telemetry(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.pool.conn.fetchrow.side_effect = [
        {"platform_chat_id": "123", "title": "Gone"},
        None,
    ]
    coll._collect_chat = AsyncMock(side_effect=EntityUnresolvable("not owned"))
    coll._record_history_throughput = AsyncMock()

    await coll._process_spider_queue(worker)

    assert coll._record_history_throughput.await_count == 2
    coll._record_history_throughput.assert_any_await(worker.account.name)


@pytest.mark.asyncio
async def test_process_spider_queue_marks_failed_on_exception(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.pool.conn.fetchrow.side_effect = [
        {"platform_chat_id": "999", "title": "x"},
        {"attempts": 5, "status": "failed"},
        None,
    ]
    coll._collect_chat = AsyncMock(side_effect=RuntimeError("boom"))
    coll._record_history_throughput = AsyncMock()

    await coll._process_spider_queue(worker)

    retry_or_fail_calls = [
        c for c in coll.pool.conn.fetchrow.await_args_list
        if "failed" in c.args[0]
    ]
    assert len(retry_or_fail_calls) == 1
    assert coll._record_history_throughput.await_count == 2
    coll._record_history_throughput.assert_any_await(worker.account.name)


@pytest.mark.asyncio
async def test_process_spider_queue_terminates_on_empty(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.pool.conn.fetchrow.return_value = None  # empty from the start
    coll._collect_chat = AsyncMock()

    await coll._process_spider_queue(worker)
    coll._collect_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_spider_queue_dispatches_earned_claims_concurrently(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._history_scheduler.state(worker.account.name).claim_budget = 2
    coll.pool.conn.fetchrow.side_effect = [
        {"platform_chat_id": "one", "title": "One"},
        {"platform_chat_id": "two", "title": "Two"},
    ]
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    async def collect(_worker, _chat_id):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            started.set()
        await release.wait()
        active -= 1
        return 1

    coll._collect_chat = collect
    snapshots = []

    async def record_throughput(account):
        snapshots.append(coll._history_scheduler.snapshot(account))

    coll._record_history_throughput = record_throughput
    task = asyncio.create_task(coll._process_spider_queue(worker))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert snapshots == [{
        "account_identity": worker.account.name,
        "claim_budget": 2,
        "active_claims": 2,
        "claims_done": 0,
        "write_rate": 0.0,
        "written_messages": 0,
        "flood_waits": 0,
        "cooldown_seconds": 0,
    }]
    release.set()

    assert await task == 2
    assert peak == 2


@pytest.mark.asyncio
async def test_history_drain_runs_while_target_sweep_is_active(monkeypatch):
    coll = _make_collector(monkeypatch)
    first = _make_worker(coll, name="one")
    second = _make_worker(coll, name="two")
    coll._workers = [first, second]
    coll._is_spider_allowed = lambda _worker: True
    coll._worker_can_resolve = lambda _worker: True
    calls = []

    async def process(worker):
        calls.append(worker.account.name)
        if len(calls) == 2:
            coll._stop.set()

    coll._process_spider_queue = process
    monkeypatch.setenv("TELEGRAM_BACKFILL_DRAIN_INTERVAL", "0")

    await coll._drain_history_during_target_sweep()

    assert calls == ["one", "two"]


# ── backfill_chat ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_backfill_chat_persists_messages_across_pages(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]
    coll._batch_size = 2

    # Entity for this chat
    entity = SimpleNamespace(id=42, title="Demo", username="demo", broadcast=True)
    worker.client.get_entity = AsyncMock(return_value=entity)

    coll._upsert_chat = AsyncMock()
    coll._upsert_sender = AsyncMock(return_value="sender-uuid")
    coll._upsert_message = AsyncMock()

    # Pages: 2 messages, 2 messages, then 1 (partial → end-of-channel).
    page1 = [SimpleNamespace(id=10, sender_id=1), SimpleNamespace(id=9, sender_id=2)]
    page2 = [SimpleNamespace(id=8, sender_id=3), SimpleNamespace(id=7, sender_id=4)]
    page3 = [SimpleNamespace(id=6, sender_id=5)]
    pages = iter([page1, page2, page3])

    def _iter_messages(*args, **kwargs):
        try:
            batch = next(pages)
        except StopIteration:
            batch = []
        return _aiter(batch)

    worker.client.iter_messages = _iter_messages

    written = await coll.backfill_chat("42", target_depth=None, max_iterations=10, worker=worker)

    assert written == 5
    assert coll._upsert_message.await_count == 5
    coll._upsert_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_backfill_chat_respects_target_depth(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._batch_size = 5

    entity = SimpleNamespace(id=7, title="t", username=None, broadcast=False)
    worker.client.get_entity = AsyncMock(return_value=entity)
    coll._upsert_chat = AsyncMock()
    coll._upsert_sender = AsyncMock(return_value=None)
    coll._upsert_message = AsyncMock()

    msgs = [SimpleNamespace(id=100 - i, sender_id=None) for i in range(5)]
    worker.client.iter_messages = lambda *a, **kw: _aiter(msgs)

    written = await coll.backfill_chat("7", target_depth=3, max_iterations=10, worker=worker)
    # target_depth=3 → after the first batch of 5 we have written>=3; loop breaks.
    assert written == 5
    # Only one fetch round before breaking
    assert coll._upsert_message.await_count == 5


@pytest.mark.asyncio
async def test_backfill_chat_handles_flood_wait_then_continues(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._batch_size = 2

    entity = SimpleNamespace(id=1, title=None, username="u", broadcast=False)
    worker.client.get_entity = AsyncMock(return_value=entity)
    coll._upsert_chat = AsyncMock()
    coll._upsert_sender = AsyncMock(return_value=None)
    coll._upsert_message = AsyncMock()
    coll._handle_flood_wait = AsyncMock()

    calls = {"n": 0}

    def _iter_messages(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            async def _boom():
                raise _FakeFloodWait(seconds=2)
                yield  # pragma: no cover  (make it an async generator)

            return _boom()
        # Second call: empty → end-of-channel
        return _aiter([])

    worker.client.iter_messages = _iter_messages
    written = await coll.backfill_chat("1", max_iterations=5, worker=worker)
    assert written == 0
    coll._handle_flood_wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_backfill_chat_bails_when_no_workers(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    coll._spawn_workers = AsyncMock(return_value=[])
    sleep = AsyncMock()
    monkeypatch.setattr(tg_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(tg_mod.asyncio, "get_event_loop", lambda: SimpleNamespace(time=lambda: 100.0))
    with caplog.at_level("ERROR", logger="src.collectors.telegram"):
        out = await coll.backfill_chat("1")
    assert out == 0
    assert any("no Telegram workers" in r.getMessage() for r in caplog.records)


# ── collect_dialogs ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_collect_dialogs_dedupes_across_workers(monkeypatch):
    coll = _make_collector(monkeypatch)
    w1 = _make_worker(coll, name="a")
    w2 = _make_worker(coll, name="b")
    coll._workers = [w1, w2]
    coll._upsert_chat = AsyncMock()

    e1 = SimpleNamespace(id=1, title="One", username=None, broadcast=True, megagroup=False)
    e2 = SimpleNamespace(id=2, title="Two", username=None, broadcast=False, megagroup=True)
    e3 = SimpleNamespace(id=1, title="OneDup", username=None, broadcast=True, megagroup=False)

    w1.client.iter_dialogs = lambda: _aiter([SimpleNamespace(entity=e1), SimpleNamespace(entity=e2)])
    w2.client.iter_dialogs = lambda: _aiter([SimpleNamespace(entity=e3)])

    out = await coll.collect_dialogs()
    cids = {d["platform_chat_id"] for d in out}
    assert cids == {"1", "2"}
    types = {d["platform_chat_id"]: d["type"] for d in out}
    assert types["1"] == "channel"
    assert types["2"] == "supergroup"


@pytest.mark.asyncio
async def test_collect_dialogs_skips_frozen_dialog_without_upserting(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]
    coll._upsert_chat = AsyncMock()
    frozen = SimpleNamespace(id=777000, title="Telegram", username=None, broadcast=False, megagroup=False)
    allowed = SimpleNamespace(id=8, title="Group", username=None, broadcast=False, megagroup=False)
    worker.client.iter_dialogs = lambda: _aiter([SimpleNamespace(entity=frozen), SimpleNamespace(entity=allowed)])

    out = await coll.collect_dialogs(exclude_chat_ids={"777000"})

    assert [dialog["platform_chat_id"] for dialog in out] == ["8"]
    coll._upsert_chat.assert_awaited_once_with(allowed)


@pytest.mark.asyncio
async def test_collect_dialogs_continues_when_one_worker_raises(monkeypatch):
    coll = _make_collector(monkeypatch)
    w1 = _make_worker(coll, name="a")
    w2 = _make_worker(coll, name="b")
    coll._workers = [w1, w2]
    coll._upsert_chat = AsyncMock()

    def _boom():
        async def _g():
            raise RuntimeError("api crash")
            yield  # pragma: no cover

        return _g()

    w1.client.iter_dialogs = _boom
    e2 = SimpleNamespace(id=99, title="GroupOnly", username=None, broadcast=False, megagroup=False)
    w2.client.iter_dialogs = lambda: _aiter([SimpleNamespace(entity=e2)])

    out = await coll.collect_dialogs()
    # Even though w1 blew up, w2's dialog still surfaces.
    assert any(d["platform_chat_id"] == "99" for d in out)


# ── collect_chat_members ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_collect_chat_members_classifies_roles(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]
    coll._upsert_chat = AsyncMock()
    coll._upsert_user_full = AsyncMock()

    entity = SimpleNamespace(id=55)
    worker.client.get_entity = AsyncMock(return_value=entity)

    # Build participants exposing different `participant` subtype names.
    def _p(uid, type_name):
        sub = type(type_name, (), {"date": None})()
        return SimpleNamespace(id=uid, participant=sub)

    parts = [_p(1, "ChannelParticipantCreator"),
             _p(2, "ChannelParticipantAdmin"),
             _p(3, "ChannelParticipantBanned"),
             _p(4, "ChannelParticipantLeft"),
             _p(5, "ChannelParticipant")]

    worker.client.iter_participants = lambda e: _aiter(parts)
    n = await coll.collect_chat_members("55", worker=worker)
    assert n == 5

    # Roles fed into the upsert SQL — pick out the executed roles.
    roles = [c.args[3] for c in coll.pool.conn.execute.await_args_list
             if c.args and "telegram_chat_members" in c.args[0]]
    assert roles == ["creator", "admin", "banned", "left", "member"]


@pytest.mark.asyncio
async def test_collect_chat_members_handles_flood_wait(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]
    coll._upsert_chat = AsyncMock()
    coll._handle_flood_wait = AsyncMock()

    entity = SimpleNamespace(id=10)
    worker.client.get_entity = AsyncMock(return_value=entity)

    def _explode(e):
        async def _g():
            raise _FakeFloodWait(seconds=3)
            yield  # pragma: no cover

        return _g()

    worker.client.iter_participants = _explode
    out = await coll.collect_chat_members("10", worker=worker)
    assert out == 0
    coll._handle_flood_wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_linked_discussion_reads_full_channel_response(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll.wait_rate_limit = AsyncMock()
    linked = SimpleNamespace(id=902, title="Discussion")
    worker = SimpleNamespace(client=AsyncMock())
    worker.client.return_value = SimpleNamespace(
        full_chat=SimpleNamespace(linked_chat_id=902),
        chats=[linked],
    )
    worker.client.get_entity = AsyncMock()
    channel = SimpleNamespace(id=901)

    linked_id, entity = await coll._resolve_linked_discussion_entity(
        worker, channel, "901"
    )

    assert linked_id == 902
    assert entity is linked
    assert type(worker.client.await_args.args[0]).__name__ == "GetFullChannelRequest"
    worker.client.get_entity.assert_not_awaited()
    coll.wait_rate_limit.assert_awaited_once_with("telegram.org")


@pytest.mark.asyncio
async def test_resolve_linked_discussion_caches_channels_without_a_link(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll.wait_rate_limit = AsyncMock()
    worker = SimpleNamespace(client=AsyncMock())
    worker.client.return_value = SimpleNamespace(
        full_chat=SimpleNamespace(linked_chat_id=None),
        chats=[],
    )
    channel = SimpleNamespace(id=901)

    first = await coll._resolve_linked_discussion_entity(worker, channel, "901")
    second = await coll._resolve_linked_discussion_entity(worker, channel, "901")

    assert first == (None, None)
    assert second == (None, None)
    assert worker.client.await_count == 1
    coll.wait_rate_limit.assert_awaited_once_with("telegram.org")


@pytest.mark.asyncio
async def test_discussion_visit_without_membership_records_residual_gap(monkeypatch):
    """GAP-6 fail-closed membership guard: a discussion group the account has
    not joined is inaccessible content. The collector records the visit with
    abort_reason='membership_writes_disabled' (the 24h gate then prevents
    repeating the gap every cycle) and never sends a join/scrape request."""
    coll = _make_collector(monkeypatch)
    coll.pool.conn.fetchval = AsyncMock(return_value=None)
    coll._resolve_linked_discussion_entity = AsyncMock(
        return_value=(902, SimpleNamespace(id=902, title="Discussion"))
    )
    coll._upsert_chat = AsyncMock()
    coll._consume_join_budget = AsyncMock(return_value=True)
    coll.collect_chat_members = AsyncMock()
    worker = SimpleNamespace(
        worker_id=0,
        account=SimpleNamespace(name="acct1"),
        client=AsyncMock(),
    )
    worker.client.get_me = AsyncMock(return_value=SimpleNamespace(id=1))
    worker.client.get_permissions = AsyncMock(return_value=SimpleNamespace(left=True))
    worker.client.iter_messages = MagicMock()

    await coll._spider_discussion_group(worker, SimpleNamespace(id=901), "901")

    assert worker.client.await_args_list == []
    worker.client.iter_messages.assert_not_called()
    coll.collect_chat_members.assert_not_awaited()
    coll._consume_join_budget.assert_not_awaited()
    visit_calls = [
        call for call in coll.pool.conn.fetchval.await_args_list
        if "INSERT INTO telegram_discussion_visits" in call.args[0]
    ]
    assert len(visit_calls) == 1
    assert visit_calls[0].args[7] == "membership_writes_disabled"


@pytest.mark.asyncio
async def test_discussion_visit_scrapes_existing_membership_and_records_visit(monkeypatch):
    """Already-member visit: scraping still happens with the membership the
    account already holds, zero raw RPC requests are sent (no
    JoinChannelRequest/LeaveChannelRequest), and collect_chat_members uses
    the current signature (task 16 kwargs drift:
    max_participants=None, sleep_on_flood_wait=True outside startup mode)."""
    coll = _make_collector(monkeypatch)
    coll._discussion_message_limit = 2
    coll._admin_log_enabled = False
    coll.pool.conn.fetchval = AsyncMock(return_value=None)
    discussion = SimpleNamespace(id=902, title="Discussion", username=None)
    coll._resolve_linked_discussion_entity = AsyncMock(return_value=(902, discussion))
    coll._upsert_chat = AsyncMock()
    coll.collect_chat_members = AsyncMock(return_value=2)
    coll._upsert_message = AsyncMock()
    coll._enqueue_forward_edges = AsyncMock()
    coll._download_any_message_media = AsyncMock()
    worker = SimpleNamespace(
        worker_id=0,
        account=SimpleNamespace(name="acct1"),
        client=AsyncMock(),
    )
    worker.client.get_me = AsyncMock(return_value=SimpleNamespace(id=77))
    worker.client.get_permissions = AsyncMock(return_value=SimpleNamespace(left=False))
    worker.client.iter_messages = MagicMock(return_value=_aiter([
        SimpleNamespace(id=1, sender_id=None),
        SimpleNamespace(id=2, sender_id=None),
    ]))

    await coll._spider_discussion_group(worker, SimpleNamespace(id=901), "901")

    assert worker.client.await_args_list == []
    coll.collect_chat_members.assert_awaited_once_with(
        902, worker=worker, max_participants=None, sleep_on_flood_wait=True,
    )
    assert coll._upsert_message.await_count == 2
    visit_call = next(
        call for call in coll.pool.conn.fetchval.await_args_list
        if "INSERT INTO telegram_discussion_visits" in call.args[0]
    )
    assert visit_call.args[3] == "acct1"
    assert visit_call.args[4] is None  # left_at: never joined, never leaves
    assert visit_call.args[5:8] == (2, 2, None)


@pytest.mark.asyncio
async def test_pending_leave_recovery_never_sends_leave_request(monkeypatch):
    """GAP-6: pending-leave recovery relabels the row in the database instead
    of sending LeaveChannelRequest — no Telegram RPC of any kind."""
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    worker.client = AsyncMock()

    await coll._retry_discussion_leave_after_cooldown(worker, "902", 42)

    worker.client.assert_not_awaited()
    execute_calls = [
        call for call in coll.pool.conn.execute.await_args_list
        if "telegram_discussion_visits" in call.args[0]
    ]
    assert len(execute_calls) == 1
    assert "membership_writes_disabled" in execute_calls[0].args[0]
    assert execute_calls[0].args[1] == 42


@pytest.mark.asyncio
async def test_invite_link_visit_joins_authorized_account_with_budget(monkeypatch):
    """Eligible accounts import an invite only after taking the paced join budget."""
    coll = _make_collector(monkeypatch)
    coll._record_invite_visit = AsyncMock()
    coll._consume_join_budget = AsyncMock(return_value=True)
    coll._scrape_joined_entity = AsyncMock(return_value=(None, 0, 0))
    worker = _make_worker(coll)
    worker.client = AsyncMock()
    joined = SimpleNamespace(id=77, title="Joined")
    worker.client.side_effect = [
        SimpleNamespace(chats=[], chat=None),
        SimpleNamespace(chats=[joined], chat=None),
    ]

    row = {"id": 7, "url": "https://t.me/+InvHash"}
    parsed = {"kind": "invite", "invite_hash": "InvHash"}
    await coll._visit_telegram_link(worker, row, parsed)

    assert len(worker.client.await_args_list) == 2
    assert type(worker.client.await_args_list[0].args[0]).__name__ == (
        "CheckChatInviteRequest"
    )
    assert type(worker.client.await_args_list[1].args[0]).__name__ == (
        "ImportChatInviteRequest"
    )
    coll._consume_join_budget.assert_awaited_once()
    coll._scrape_joined_entity.assert_awaited_once_with(worker, joined, message_limit=None)
    coll._record_invite_visit.assert_awaited_once()
    kwargs = coll._record_invite_visit.await_args.kwargs
    assert kwargs["status"] == "completed"
    assert kwargs["joined_this_pass"] is True


@pytest.mark.asyncio
async def test_username_link_visit_joins_authorized_account_with_budget(monkeypatch):
    """Eligible accounts join public channels only after taking the paced budget."""
    coll = _make_collector(monkeypatch)
    coll._record_invite_visit = AsyncMock()
    coll._consume_join_budget = AsyncMock(return_value=True)
    coll._scrape_joined_entity = AsyncMock(return_value=(None, 0, 0))
    worker = _make_worker(coll)
    worker.client = AsyncMock()
    worker.client.get_entity = AsyncMock(
        return_value=SimpleNamespace(id=555, title="Chan", username="chan")
    )
    worker.client.get_me = AsyncMock(return_value=SimpleNamespace(id=1))
    worker.client.get_permissions = AsyncMock(return_value=SimpleNamespace(left=True))

    row = {"id": 8, "url": "https://t.me/chan"}
    parsed = {"kind": "username", "username": "chan"}
    await coll._visit_telegram_link(worker, row, parsed)

    assert len(worker.client.await_args_list) == 1
    assert type(worker.client.await_args_list[0].args[0]).__name__ == "JoinChannelRequest"
    coll._consume_join_budget.assert_awaited_once()
    coll._scrape_joined_entity.assert_awaited_once_with(
        worker, worker.client.get_entity.return_value, message_limit=None,
    )
    assert coll._record_invite_visit.await_args.kwargs["status"] == "completed"
    assert coll._record_invite_visit.await_args.kwargs["joined_this_pass"] is True


@pytest.mark.asyncio
async def test_username_link_visit_scrapes_existing_membership_without_join(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll._record_invite_visit = AsyncMock()
    coll._scrape_joined_entity = AsyncMock(return_value=(None, 3, 4))
    worker = _make_worker(coll)
    worker.client = AsyncMock()
    worker.client.get_entity = AsyncMock(
        return_value=SimpleNamespace(id=555, title="Chan", username="chan")
    )
    worker.client.get_me = AsyncMock(return_value=SimpleNamespace(id=1))
    worker.client.get_permissions = AsyncMock(return_value=SimpleNamespace(left=False))

    row = {"id": 9, "url": "https://t.me/chan"}
    parsed = {"kind": "username", "username": "chan"}
    await coll._visit_telegram_link(worker, row, parsed)

    assert worker.client.await_args_list == []
    coll._scrape_joined_entity.assert_awaited_once()
    assert coll._record_invite_visit.await_args.kwargs["status"] == "completed"


@pytest.mark.asyncio
async def test_readonly_client_rejects_membership_write_requests():
    """GAP-6: the generic client(request) RPC escape hatch must fail closed
    on membership writes — raise, and never forward to the inner client."""
    from telethon.tl.functions.channels import JoinChannelRequest, LeaveChannelRequest
    from telethon.tl.functions.messages import ImportChatInviteRequest

    from src.core.readonly_client import ReadOnlyTelegramClient

    inner = AsyncMock()
    wrapped = ReadOnlyTelegramClient(inner)

    for request in (
        JoinChannelRequest("somechannel"),
        ImportChatInviteRequest("a1b2c3"),
        LeaveChannelRequest("somechannel"),
    ):
        with pytest.raises(RuntimeError, match="Membership write blocked"):
            await wrapped(request)
    inner.assert_not_awaited()

    # Read requests keep forwarding through the wrapper.
    await wrapped(SimpleNamespace())
    inner.assert_awaited_once()


@pytest.mark.asyncio
async def test_readonly_client_allows_only_opted_in_join_requests():
    from telethon.tl.functions.channels import JoinChannelRequest, LeaveChannelRequest
    from telethon.tl.functions.messages import ImportChatInviteRequest

    from src.core.readonly_client import ReadOnlyTelegramClient

    inner = AsyncMock()
    wrapped = ReadOnlyTelegramClient(inner, allow_membership_joins=True)

    await wrapped(JoinChannelRequest("somechannel"))
    await wrapped(ImportChatInviteRequest("a1b2c3"))
    with pytest.raises(RuntimeError, match="Membership write blocked"):
        await wrapped(LeaveChannelRequest("somechannel"))
    assert inner.await_count == 2


def test_message_membership_event_specs_normalize_join_and_leave(monkeypatch):
    coll = _make_collector(monkeypatch)
    add_action = type("MessageActionChatAddUser", (), {"users": [101, 102]})()
    delete_action = type("MessageActionChatDeleteUser", (), {"user_id": 103})()
    link_action = type("MessageActionChatJoinedByLink", (), {})()

    assert coll._message_membership_event_specs(add_action, 900) == [
        ("join", 101, 900),
        ("join", 102, 900),
    ]
    assert coll._message_membership_event_specs(delete_action, 901) == [
        ("leave", 103, 901),
    ]
    assert coll._message_membership_event_specs(link_action, 104) == [
        ("join", 104, None),
    ]


@pytest.mark.asyncio
async def test_message_membership_signals_write_deduplicated_event_rows(monkeypatch):
    import uuid

    coll = _make_collector(monkeypatch)
    coll._ensure_telegram_user_stub = AsyncMock(
        side_effect=lambda _conn, user_id: uuid.uuid5(uuid.NAMESPACE_OID, str(user_id))
    )
    coll._upsert_chat_member_observation = AsyncMock()
    action = type("MessageActionChatAddUser", (), {"users": [101, 102]})()
    message = SimpleNamespace(action=action, sender_id=900, date=datetime.now(timezone.utc))
    message_uuid = uuid.uuid4()
    chat_uuid = uuid.uuid4()
    sender_uuid = uuid.uuid5(uuid.NAMESPACE_OID, "900")

    await coll._record_message_membership_signals(
        coll.pool.conn,
        message,
        chat_uuid,
        sender_uuid,
        message_uuid=message_uuid,
        platform_chat_id="77",
        platform_message_id="77:55",
    )

    event_calls = [
        call for call in coll.pool.conn.execute.await_args_list
        if "telegram_join_leave_events" in call.args[0]
    ]
    assert len(event_calls) == 2
    assert [call.args[7] for call in event_calls] == ["join", "join"]
    assert [call.args[8] for call in event_calls] == [
        "MessageActionChatAddUser",
        "MessageActionChatAddUser",
    ]


# ── collect_user_profile (UserChangeTracker hook safety) ──────────────────


@pytest.mark.asyncio
async def test_collect_user_profile_survives_tracker_failure(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]
    coll._upsert_user_full = AsyncMock()

    user = SimpleNamespace(
        id=77, username="bob", first_name="Bob", last_name="X",
        about="hi", premium=False, verified=True, phone="+1",
        photo=SimpleNamespace(photo_id=42), bot=False,
    )
    worker.client.get_entity = AsyncMock(return_value=user)
    worker.client.download_profile_photo = AsyncMock(return_value=None)
    worker.client.get_profile_photos = AsyncMock(return_value=[])

    # Patch UserChangeTracker so detect_and_log raises — the hook MUST NOT
    # be allowed to abort profile ingestion.
    bogus_tracker = MagicMock()
    bogus_tracker.detect_and_log = AsyncMock(side_effect=RuntimeError("schema drift"))
    monkeypatch.setattr(tg_mod, "UserChangeTracker", lambda _pool: bogus_tracker)

    out = await coll.collect_user_profile(77, worker=worker)
    assert out is not None
    assert out["platform_user_id"] == "77"
    assert out["username"] == "bob"
    coll._upsert_user_full.assert_awaited_once()  # primary write still happens
    bogus_tracker.detect_and_log.assert_awaited_once()


@pytest.mark.asyncio
async def test_collect_user_profile_returns_none_on_resolve_failure(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll._workers = [worker]

    async def _bad(arg):
        # int(arg) succeeds for both branches → both raise generic Exception
        raise RuntimeError("not found")

    worker.client.get_entity = _bad
    with caplog.at_level("WARNING", logger="src.collectors.telegram"):
        out = await coll.collect_user_profile("abc", worker=worker)
    assert out is None


# ── download_message_media ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_download_media_writes_vault_blob(monkeypatch, tmp_path):
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    monkeypatch.setattr(tg_mod, "VAULT_ROOT", vault_root)
    coll = _make_collector(monkeypatch)
    coll.insert_media_item = AsyncMock(return_value=True)
    coll.send_to_dlq = AsyncMock()

    data = b"telegram image bytes"
    digest = hashlib.sha256(data).hexdigest()

    await coll.download_media({
        "entity_id": "12345",
        "entity_name": "Test Chat",
        "content_type": "photo",
        "content_id": "99",
        "data": data,
        "extension": "jpg",
        "raw": {"message": "hello"},
        "chat_username": "testchat",
        "message_id": 99,
    })

    kwargs = coll.insert_media_item.await_args.kwargs
    stored_path = Path(kwargs["file_path"])
    assert stored_path == vault_root / "media" / "blobs" / digest[:2] / digest[2:4] / f"{digest}.jpg"
    assert stored_path.read_bytes() == data
    assert kwargs["sha256"] == digest
    assert kwargs["file_size"] == len(data)
    assert kwargs["source_url"] == "https://t.me/testchat/99"
    assert kwargs["metadata"]["raw"] == {"message": "hello"}
    assert kwargs["metadata"]["vault_artifact"]["ok"] is True
    assert kwargs["metadata"]["vault_artifact"]["partial"] is False
    assert kwargs["metadata"]["vault_artifact"]["blob_path"].startswith("media/blobs/")
    coll.send_to_dlq.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_media_dlq_records_exception_type_for_blank_timeout(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll.insert_media_item = AsyncMock()
    coll.send_to_dlq = AsyncMock()
    worker = _make_worker(coll)
    worker.client.download_media = AsyncMock(side_effect=TimeoutError())

    await coll.download_media({
        "entity_id": "12345",
        "entity_name": "Test Chat",
        "content_type": "photo",
        "content_id": "blank-timeout",
        "media": object(),
        "extension": "jpg",
    }, worker=worker)

    coll.insert_media_item.assert_not_awaited()
    coll.send_to_dlq.assert_awaited_once()
    assert coll.send_to_dlq.await_args.args == ("12345", "blank-timeout", "TimeoutError")


@pytest.mark.asyncio
async def test_download_media_refreshes_expired_file_reference(monkeypatch, tmp_path):
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    monkeypatch.setattr(tg_mod, "VAULT_ROOT", vault_root)
    coll = _make_collector(monkeypatch)
    coll.insert_media_item = AsyncMock(return_value=True)
    coll.send_to_dlq = AsyncMock()
    worker = _make_worker(coll)

    stale_media = object()
    fresh_media = object()
    fresh_message = SimpleNamespace(
        id=99,
        media=SimpleNamespace(photo=fresh_media),
        to_dict=lambda: {"id": 99, "refreshed": True},
    )
    worker.client.get_messages = AsyncMock(return_value=fresh_message)
    worker.client.download_media = AsyncMock(
        side_effect=[_FakeFileReferenceExpired("file reference has expired"), b"fresh bytes"]
    )

    await coll.download_media({
        "entity_id": "12345",
        "entity_name": "Test Chat",
        "content_type": "photo",
        "content_id": "12345_99",
        "media": stale_media,
        "extension": "jpg",
        "message_id": 99,
    }, worker=worker)

    worker.client.get_messages.assert_awaited_once_with(12345, ids=99)
    assert worker.client.download_media.await_args_list[0].args == (stale_media, bytes)
    assert worker.client.download_media.await_args_list[1].args == (fresh_media, bytes)
    kwargs = coll.insert_media_item.await_args.kwargs
    assert Path(kwargs["file_path"]).read_bytes() == b"fresh bytes"
    assert kwargs["metadata"]["raw"] == {"id": 99, "refreshed": True}
    coll.send_to_dlq.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_downloads_respect_configured_concurrency(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_MEDIA_CONCURRENCY", "1")
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    monkeypatch.setattr(tg_mod, "VAULT_ROOT", vault_root)
    coll = _make_collector(monkeypatch)
    coll.insert_media_item = AsyncMock(return_value=True)
    coll.send_to_dlq = AsyncMock()
    worker = _make_worker(coll)

    active = 0
    max_active = 0

    async def controlled_download(*_args):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0)
        active -= 1
        return b"throttled bytes"

    worker.client.download_media = AsyncMock(side_effect=controlled_download)

    await asyncio.gather(*[
        coll.download_media({
            "entity_id": "12345",
            "entity_name": "Test Chat",
            "content_type": "photo",
            "content_id": f"concurrent-{idx}",
            "media": object(),
            "extension": "jpg",
        }, worker=worker)
        for idx in range(3)
    ])

    assert worker.client.download_media.await_count == 3
    assert max_active == 1
    coll.send_to_dlq.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_message_deleted_retries_transient_db_timeout(monkeypatch):
    from src.collectors.telegram.mixins import realtime as realtime_mixin

    coll = _make_collector(monkeypatch)
    coll._realtime_write_retry_delay = 0
    worker = _make_worker(coll)
    monkeypatch.setattr(realtime_mixin.archive_fallback, "enqueue", AsyncMock())
    coll.pool.conn.execute.side_effect = [TimeoutError(), "UPDATE 1"]
    event = SimpleNamespace(chat_id=12345, deleted_ids=[99])

    await coll._on_message_deleted(worker, event)

    assert coll.pool.conn.execute.await_count == 2
    assert coll.pool.conn.execute.await_args.args[1] == "12345:99"


@pytest.mark.asyncio
async def test_on_raw_poll_update_refreshes_public_voters_without_poll_payload(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    message_uuid = "poll-message-uuid"
    chat_uuid = "poll-chat-uuid"
    coll.pool.conn.fetchrow = AsyncMock(return_value={
        "message_id": message_uuid,
        "is_anonymous": False,
        "is_closed": False,
        "question": "Question",
        "options": [{"text": "Yes", "data": "01"}, {"text": "No", "data": "02"}],
        "allows_multiple": False,
        "chat_id": chat_uuid,
        "platform_chat_id": "12345",
        "platform_message_id": "12345:99",
    })
    coll._capture_poll = AsyncMock()
    coll._enumerate_poll_votes_and_enqueue = AsyncMock(return_value=2)
    update = SimpleNamespace(
        poll_id=456,
        results=SimpleNamespace(total_voters=2, results=[]),
        peer=SimpleNamespace(channel_id=12345),
        msg_id=99,
        poll=None,
    )

    await coll._on_raw_poll_update(worker, update)
    await coll._on_raw_poll_update(worker, update)

    coll._capture_poll.assert_awaited_once()
    stored_message = coll._capture_poll.await_args.args[2]
    assert stored_message.id == 99
    assert stored_message.peer_id == update.peer
    assert stored_message.poll.poll.public_voters is True
    assert [answer.option for answer in stored_message.poll.poll.answers] == [b"\x01", b"\x02"]
    coll._enumerate_poll_votes_and_enqueue.assert_awaited_once()
    vote_message = coll._enumerate_poll_votes_and_enqueue.await_args.args[1]
    assert vote_message.id == 99
    assert vote_message.peer_id == update.peer
    assert coll._enumerate_poll_votes_and_enqueue.await_args.args[2] == "12345"
    assert coll._enumerate_poll_votes_and_enqueue.await_args.args[3] == message_uuid
    assert coll._enumerate_poll_votes_and_enqueue.await_args.kwargs["chat_uuid"] == chat_uuid
    coll.pool.conn.fetchrow.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_anonymous", [True, None])
async def test_on_raw_poll_update_skips_anonymous_or_unknown_poll(monkeypatch, is_anonymous):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    coll.pool.conn.fetchrow = AsyncMock(return_value={
        "message_id": "poll-message-uuid",
        "is_anonymous": is_anonymous,
        "is_closed": False,
        "question": "Question",
        "options": [],
        "allows_multiple": False,
        "chat_id": "poll-chat-uuid",
        "platform_chat_id": "12345",
        "platform_message_id": "12345:99",
    })
    coll._capture_poll = AsyncMock()
    coll._enumerate_poll_votes_and_enqueue = AsyncMock()

    await coll._on_raw_poll_update(worker, SimpleNamespace(poll_id=456, poll=None))

    coll._capture_poll.assert_not_awaited()
    coll._enumerate_poll_votes_and_enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_raw_poll_update_resolves_missing_message_reference(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    entity = SimpleNamespace(id=12345)
    peer = SimpleNamespace(channel_id=12345)
    coll.pool.conn.fetchrow = AsyncMock(return_value={
        "message_id": "poll-message-uuid",
        "is_anonymous": False,
        "is_closed": False,
        "question": "Question",
        "options": [{"text": "Yes", "data": "01"}],
        "allows_multiple": False,
        "chat_id": "poll-chat-uuid",
        "platform_chat_id": "12345",
        "platform_message_id": "12345:99",
    })
    coll._resolve_entity_any_worker = AsyncMock(return_value=(worker, entity))
    coll.wait_rate_limit = AsyncMock()
    worker.client.get_messages = AsyncMock(return_value=SimpleNamespace(id=99, peer_id=peer))
    coll._capture_poll = AsyncMock()
    coll._enumerate_poll_votes_and_enqueue = AsyncMock(return_value=1)

    await coll._on_raw_poll_update(
        worker,
        SimpleNamespace(
            poll_id=789,
            results=SimpleNamespace(total_voters=1, results=[]),
            poll=None,
        ),
    )

    coll._resolve_entity_any_worker.assert_awaited_once_with(worker, "12345")
    worker.client.get_messages.assert_awaited_once_with(entity, ids=99)
    coll._enumerate_poll_votes_and_enqueue.assert_awaited_once()
    vote_message = coll._enumerate_poll_votes_and_enqueue.await_args.args[1]
    assert vote_message.peer_id == peer
    assert vote_message.id == 99


def test_realtime_registration_includes_raw_poll_updates(monkeypatch):
    from telethon.tl.types import UpdateMessagePoll

    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    events = SimpleNamespace(
        NewMessage=lambda: "new-message",
        MessageEdited=lambda: "message-edited",
        MessageDeleted=lambda: "message-deleted",
        ChatAction=lambda: "chat-action",
        UserUpdate=lambda: "user-update",
        Raw=lambda types: ("raw", types),
    )

    assert coll._register_realtime_handlers_for_worker(worker, events) is True

    raw_filters = [
        call.args[1]
        for call in worker.client.add_event_handler.call_args_list
        if isinstance(call.args[1], tuple) and call.args[1][0] == "raw"
    ]
    assert any(UpdateMessagePoll in event_types for _, event_types in raw_filters)


@pytest.mark.asyncio
async def test_upsert_message_archives_raw_payload(monkeypatch):
    coll = _make_collector(monkeypatch)
    monkeypatch.setenv("COLLECTOR_TIER1_RAW_PAYLOADS_ENABLED", "1")
    calls = []

    def fake_write_raw_payload(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(ok=True, path=None, relative_path=None, sidecar=None, error=None)

    monkeypatch.setattr(tg_mod, "write_raw_payload", fake_write_raw_payload)
    message = SimpleNamespace(
        id=99,
        sender_id=123,
        message="hello",
        caption=None,
        date=datetime(2026, 7, 24, tzinfo=timezone.utc),
        photo=None,
        video=None,
        voice=None,
        pinned=False,
        reactions=None,
        media=None,
        action=None,
        to_dict=lambda: {"id": 99, "message": "hello", "sender_id": 123},
    )

    await coll._upsert_message(message, 42, "sender-uuid")

    assert coll.progress_count == 1
    assert calls
    assert calls[0]["source"] == "telegram"
    assert calls[0]["artifact_id"] == "messages/42:99"
    assert calls[0]["target_tables"] == ["telegram_messages"]
    assert calls[0]["payload"]["message"] == "hello"
    assert calls[0]["metadata"]["platform_chat_id"] == "42"


@pytest.mark.asyncio
async def test_upsert_user_full_archives_raw_payload(monkeypatch):
    coll = _make_collector(monkeypatch)
    monkeypatch.setenv("COLLECTOR_TIER1_RAW_PAYLOADS_ENABLED", "1")
    calls = []

    def fake_write_raw_payload(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(ok=True, path=None, relative_path=None, sidecar=None, error=None)

    monkeypatch.setattr(tg_mod, "write_raw_payload", fake_write_raw_payload)
    user = SimpleNamespace(
        id=77,
        username="alice",
        first_name="Alice",
        last_name="Example",
        phone="+1",
        bio="bio",
        bot=False,
        to_dict=lambda: {"id": 77, "username": "alice"},
    )

    await coll._upsert_user_full(user)

    assert calls
    assert calls[0]["artifact_id"] == "users/77"
    assert calls[0]["target_tables"] == ["telegram_users"]
    assert calls[0]["payload"]["username"] == "alice"


@pytest.mark.asyncio
async def test_download_message_media_routes_photo(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)

    # Make the isinstance() checks succeed by patching the imported names
    # inside the function. The function imports them locally each call,
    # so monkey-patching the module-level telethon classes is unreliable;
    # instead, bypass the routing by stubbing the helpers + faking
    # MessageMedia*.
    import sys
    import types
    fake_types = types.ModuleType("telethon.tl.types")

    class _MMP:  # MessageMediaPhoto
        pass

    class _MMD:  # MessageMediaDocument
        pass

    fake_types.MessageMediaPhoto = _MMP
    fake_types.MessageMediaDocument = _MMD
    fake_tl = types.ModuleType("telethon.tl")
    fake_tl.types = fake_types
    fake_telethon = sys.modules.get("telethon") or types.ModuleType("telethon")
    fake_telethon.tl = fake_tl
    monkeypatch.setitem(sys.modules, "telethon", fake_telethon)
    monkeypatch.setitem(sys.modules, "telethon.tl", fake_tl)
    monkeypatch.setitem(sys.modules, "telethon.tl.types", fake_types)

    coll._handle_photo = AsyncMock()
    coll._handle_document = AsyncMock()

    msg = SimpleNamespace(id=99, media=_MMP(), chat_id=5)
    worker.client.get_entity = AsyncMock(
        return_value=SimpleNamespace(id=5, title="C", username="c"),
    )
    out = await coll.download_message_media(msg, worker=worker, chat_id=5)
    assert out is True
    coll._handle_photo.assert_awaited_once()
    coll._handle_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_historical_media_defers_when_vault_reserve_is_active(monkeypatch):
    import src.collectors.telegram.collector as collector_mod

    coll = _make_collector(monkeypatch)
    coll.send_to_dlq = AsyncMock()
    monkeypatch.setattr(
        collector_mod,
        "historical_media_storage_gate",
        lambda _root: SimpleNamespace(allowed=False, reason="reserve active"),
    )

    saved = await coll._download_any_message_media(
        _make_worker(coll),
        SimpleNamespace(id=99, media=object()),
        "42",
        "Chat",
        None,
        historical=True,
    )

    assert saved is False
    coll.send_to_dlq.assert_awaited_once_with(
        "42", _telegram_message_content_id("42", 99), "historical media storage paused: reserve active"
    )


@pytest.mark.asyncio
async def test_download_message_media_no_media_returns_none(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    msg = SimpleNamespace(id=1, media=None, chat_id=2)
    out = await coll.download_message_media(msg, worker=worker, chat_id=2)
    assert out is None


@pytest.mark.asyncio
async def test_realtime_write_retries_transient_timeout(monkeypatch):
    monkeypatch.setenv("TELEGRAM_REALTIME_WRITE_ATTEMPTS", "2")
    monkeypatch.setenv("TELEGRAM_REALTIME_WRITE_RETRY_DELAY", "0")
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    message = SimpleNamespace(id=99)
    write = AsyncMock(side_effect=[asyncio.TimeoutError(), None])
    coll._write_realtime_message = write

    await coll._write_realtime_message_with_retry(worker, message, 42)

    assert write.await_count == 2


@pytest.mark.asyncio
async def test_realtime_write_does_not_retry_non_transient_error(monkeypatch):
    monkeypatch.setenv("TELEGRAM_REALTIME_WRITE_ATTEMPTS", "3")
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    message = SimpleNamespace(id=99)
    write = AsyncMock(side_effect=ValueError("bad row"))
    coll._write_realtime_message = write

    with pytest.raises(ValueError):
        await coll._write_realtime_message_with_retry(worker, message, 42)

    assert write.await_count == 1


@pytest.mark.asyncio
async def test_download_message_media_bails_without_workers(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    coll._spawn_workers = AsyncMock(return_value=[])
    sleep = AsyncMock()
    monkeypatch.setattr(tg_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(tg_mod.asyncio, "get_event_loop", lambda: SimpleNamespace(time=lambda: 100.0))
    with caplog.at_level("ERROR", logger="src.collectors.telegram"):
        out = await coll.download_message_media(SimpleNamespace(media=None), chat_id=1)
    assert out is None


@pytest.mark.asyncio
async def test_download_message_media_id_resolution_get_messages_failure(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    worker.client.get_messages = AsyncMock(side_effect=RuntimeError("api"))
    with caplog.at_level("ERROR", logger="src.collectors.telegram"):
        out = await coll.download_message_media(123, worker=worker, chat_id=4)
    assert out is None


@pytest.mark.asyncio
async def test_download_message_media_uses_explicit_fetch_entity(monkeypatch):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    worker.client.get_messages = AsyncMock(return_value=None)

    out = await coll.download_message_media(
        123, worker=worker, chat_id="1626494792", fetch_entity="@skzmemoriess",
    )

    assert out is None
    worker.client.get_messages.assert_awaited_once_with("@skzmemoriess", ids=123)


@pytest.mark.asyncio
async def test_download_message_media_id_without_chat_id_returns_none(monkeypatch, caplog):
    coll = _make_collector(monkeypatch)
    worker = _make_worker(coll)
    with caplog.at_level("ERROR", logger="src.collectors.telegram"):
        out = await coll.download_message_media(123, worker=worker, chat_id=None)
    assert out is None


# ── cleanup ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cleanup_disconnects_workers_and_stops_pools(monkeypatch):
    coll = _make_collector(monkeypatch)
    w1 = _make_worker(coll, name="a")
    w2 = _make_worker(coll, name="b")
    w1.disconnect = AsyncMock()
    w2.disconnect = AsyncMock()
    coll._workers = [w1, w2]
    coll._realtime_running = True
    coll._hub_notifier.stop = AsyncMock()
    coll._bot_pool.stop_health_monitor = AsyncMock()
    coll._primary_client = MagicMock()

    await coll.cleanup()

    assert coll._realtime_running is False
    coll._hub_notifier.stop.assert_awaited_once()
    coll._bot_pool.stop_health_monitor.assert_awaited_once()
    w1.disconnect.assert_awaited_once()
    w2.disconnect.assert_awaited_once()
    assert coll._workers == []
    assert coll._primary_client is None


@pytest.mark.asyncio
async def test_cleanup_swallows_hub_and_bot_errors(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll._hub_notifier.stop = AsyncMock(side_effect=RuntimeError("nope"))
    coll._bot_pool.stop_health_monitor = AsyncMock(side_effect=RuntimeError("also nope"))
    coll._workers = []
    # Must not propagate.
    await coll.cleanup()


@pytest.mark.asyncio
async def test_location_backfill_walks_partial_geo_index_and_logs_failures(monkeypatch, caplog):
    """The backfill must ORDER BY the idx_tg_messages_geo key: unordered, the
    planner seq-scanned 2.3M rows (~98s) and every run hit the pool's 60s
    command_timeout, silently (DEBUG) stranding locations after 2026-10-16."""
    import re as _re

    coll = _make_collector(monkeypatch)
    coll.pool.conn.execute = AsyncMock(return_value="INSERT 0 3")
    assert await coll._backfill_message_locations(batch=50) == 3
    sql = " ".join(coll.pool.conn.execute.await_args.args[0].split())
    assert _re.search(r"ORDER BY m\.collected_at DESC LIMIT \$1", sql)

    coll.pool.conn.execute = AsyncMock(side_effect=TimeoutError())
    with caplog.at_level("WARNING", logger=tg_mod.logger.name):
        assert await coll._backfill_message_locations(batch=50) == 0
    assert any("_backfill_message_locations failed: TimeoutError" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_location_backfill_loop_runs_while_parked(monkeypatch):
    coll = _make_collector(monkeypatch)
    calls = []

    async def _backfill(batch):
        calls.append(batch)
        return 0

    coll._backfill_message_locations = _backfill
    sleeps = []

    async def _sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError

    import src.collectors.telegram.collector as tg_collector_mod
    monkeypatch.setattr(tg_collector_mod, "_maintenance_sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await coll._location_backfill_loop()
    assert calls == [500] and sleeps == [900]


@pytest.mark.asyncio
async def test_join_queue_loop_reruns_join_queue_while_parked(monkeypatch):
    coll = _make_collector(monkeypatch)
    coll._group_join_enabled = True
    calls = []

    async def _join():
        calls.append(1)
        return 0

    coll._process_join_queue = _join
    sleeps = []

    async def _sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise asyncio.CancelledError

    import src.collectors.telegram.collector as tg_collector_mod
    monkeypatch.setattr(tg_collector_mod, "_maintenance_sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await coll._join_queue_loop()
    assert calls == [1] and sleeps == [300, 1800]


def test_maintenance_loops_start_independently_of_realtime(monkeypatch):
    src = open(tg_mod.__file__.replace("__init__.py", "collector.py")).read() if tg_mod.__file__.endswith("__init__.py") else open(tg_mod.__file__).read()
    collect = src.split("    async def collect(self, targets", 1)[1].split("\n    async def ", 1)[0]
    assert collect.index("self._start_maintenance_loops()") < collect.index("asyncio.gather")
