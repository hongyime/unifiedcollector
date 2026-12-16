"""Concrete :class:`TelegramCollector` — composes the mixins with
:class:`~src.core.base_collector.BaseCollector`.

Extracted from :mod:`src.collectors.telegram` (PERF-004 sub-plan 4C step 10).
``src/collectors/telegram/__init__.py`` re-exports :class:`TelegramCollector`
from here so the historic import surface (``from src.collectors.telegram
import TelegramCollector``) keeps working unchanged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import UUID

from src.core.base_collector import BaseCollector
from src.collectors.telegram.parse import (
    detect_message_type as _parse_detect_message_type,
    extract_file_info as _parse_extract_file_info,
)
from src.core.account_pool import AccountPool
from src.core.account_state_repository import AccountStateRepository
from src.core.bot_pool import BotPool
from src.core.hub_notifier import HubNotifier, NotifyCategory
from src.core.discovered_links import persist_discovered_links
from src.core.file_naming import sanitize_name
from src.core.proximity import refresh_account_proximity_cache
from src.core.raw_archive import report_raw_archive_result
from src.core.rate_limit_events import record_rate_limit_event
from src.core.telegram_throughput import AdaptiveTelegramHistoryScheduler
from src.core.user_change_tracker import (
    UserChangeTracker,
)
from src.core.vault import (
    VAULT_ROOT,
    historical_media_storage_gate,
    write_atomic_artifact,
    write_raw_payload,
)


def _vault_root():
    """Resolve ``VAULT_ROOT`` via the parent :mod:`src.collectors.telegram`
    module so tests can monkeypatch ``tg_mod.VAULT_ROOT`` to redirect writes.
    Falls back to the module-local binding when the parent is unavailable
    (e.g. during interpreter shutdown)."""
    try:
        from src.collectors import telegram as _tg_shell
        return getattr(_tg_shell, "VAULT_ROOT", VAULT_ROOT)
    except Exception:
        return VAULT_ROOT


def _write_raw_payload(**kwargs):
    """Route ``write_raw_payload`` through the parent module so tests can
    monkeypatch ``tg_mod.write_raw_payload`` to intercept archive writes."""
    try:
        from src.collectors import telegram as _tg_shell
        fn = getattr(_tg_shell, "write_raw_payload", write_raw_payload)
    except Exception:
        fn = write_raw_payload
    return fn(**kwargs)

# ──────────────────────────────────────────────────────────────────────────
# Module-level helpers live in ``helpers.py`` (PERF-004 sub-plan 4C step 2).
# Re-exported here so the pre-split import surface — used by
# ``tests/collectors/test_telegram*.py`` — is preserved verbatim.
# ──────────────────────────────────────────────────────────────────────────
from src.collectors.telegram.helpers import (  # noqa: F401 — re-export
    _MIME_EXT_MAP,
    _TELEGRAM_LINK_USERNAME_RE,
    _TELEGRAM_RESERVED_PATHS,
    _TELEGRAM_USERNAME_RE,
    _as_int,
    _ext_from_mime,
    _format_exception,
    _is_file_reference_expired,
    _is_flood_wait,
    _is_transient,
    _is_transient_realtime_write_error,
    _message_text_for_mentions,
    _normalize_telegram_username,
    _obj_get,
    _parse_int_set_env,
    _parse_optional_int_env,
    _telegram_message_content_id,
    _telethon_payload,
    _tg_json,
    _tg_jsonb,
    _tier1_raw_archives_enabled,
)

# Captured at import so tests that patch asyncio.sleep cannot turn the
# maintenance loops into busy loops.
_maintenance_sleep = asyncio.sleep
logger = logging.getLogger("src.collectors.telegram")

_LINK_JOIN_EXCLUDED_ACCOUNTS = frozenset({"bryanseah234", "shotsbyseah234"})


# ──────────────────────────────────────────────────────────────────────────
# SessionState + TelegramWorker + exceptions live in ``session.py``
# (PERF-004 sub-plan 4C step 3). Re-exported here so the pre-split import
# surface — used by ``tests/collectors/test_telegram*.py`` — is preserved.
# ──────────────────────────────────────────────────────────────────────────
from src.collectors.telegram.session import (  # noqa: E402,F401 — re-export
    EntityResolveDeferred,
    EntityUnresolvable,
    SessionState,
    TelegramWorker,
)

# ──────────────────────────────────────────────────────────────────────────
# Mixins own one concern each of the collector — extracted in PERF-004
# sub-plan 4C steps 4–9. TelegramCollector composes them via multiple
# inheritance so the pre-split public method surface is preserved.
# ──────────────────────────────────────────────────────────────────────────
from src.collectors.telegram.mixins.backfill import BackfillMixin
from src.collectors.telegram.mixins.dialogs import DialogsMixin
from src.collectors.telegram.mixins.media import MediaMixin
from src.collectors.telegram.mixins.members import MembersMixin
from src.collectors.telegram.mixins.profile import ProfileMixin
from src.collectors.telegram.mixins.realtime import RealtimeMixin


# ──────────────────────────────────────────────────────────────────────────
# Collector
# ──────────────────────────────────────────────────────────────────────────


class TelegramCollector(
    BackfillMixin,
    RealtimeMixin,
    DialogsMixin,
    MembersMixin,
    ProfileMixin,
    MediaMixin,
    BaseCollector,
):
    SOURCE_NAME = "telegram"
    INGEST_PATH = "messaging"  # realtime messaging path (P2 review §3 provenance)

    def __init__(self):
        super().__init__()
        self._api_id = os.getenv("TELEGRAM_API_ID", "")
        self._api_hash = os.getenv("TELEGRAM_API_HASH", "")
        self._session_name = os.getenv("TELEGRAM_SESSION", "collector")
        self._workers: list[TelegramWorker] = []
        self._primary_client = None  # for HubNotifier/BotPool/etc that expect a single client
        self._account_state_repo: AccountStateRepository | None = None
        self._spider_queue_recovered = False
        self._sem = asyncio.Semaphore(max(1, int(os.getenv("TELEGRAM_MEDIA_CONCURRENCY", "3"))))
        self._batch_size = int(os.getenv("TELEGRAM_BATCH_SIZE", "100"))
        self._max_media_size = int(os.getenv("TELEGRAM_MAX_MEDIA_SIZE_MB", "50")) * 1024 * 1024
        self._download_all_media = os.getenv("TELEGRAM_DOWNLOAD_ALL_MEDIA", "false").lower() == "true"
        self._backfill_enabled = os.getenv("TELEGRAM_BACKFILL_ENABLED", "true").lower() == "true"
        self._history_scheduler = AdaptiveTelegramHistoryScheduler(
            max_claims=max(1, int(os.getenv("TELEGRAM_HISTORY_MAX_CLAIMS_PER_ACCOUNT", "4"))),
            clean_windows_to_raise=max(1, int(os.getenv("TELEGRAM_HISTORY_CLEAN_WINDOWS", "3"))),
        )
        self._history_window_messages = max(
            1, int(os.getenv("TELEGRAM_HISTORY_WINDOW_MESSAGES", "10"))
        )
        self._history_window_limits: dict[str, int] = {}
        self._history_claim_accounts: dict[str, str] = {}
        self._history_windowed_chats: set[str] = set()
        self._story_enabled = os.getenv("TELEGRAM_STORY_SCAN_ENABLED", "true").lower() == "true"
        self._story_interval = int(os.getenv("TELEGRAM_STORY_SCAN_INTERVAL", "300"))

        self.account_pool = AccountPool(
            default_cooldown=600.0,
            error_cooldown=1800.0,
            max_consecutive_errors=3,
        )
        self._load_accounts()
        self._bot_pool = BotPool()
        self._hub_notifier = HubNotifier()
        self._join_timestamps: deque = deque()
        self._discussion_link_cache: dict[tuple[int, str], tuple[float, int | None, object | None]] = {}
        self._max_joins_per_hour = int(os.getenv("TELEGRAM_MAX_JOINS_PER_HOUR", "5"))
        self._join_min_delay = int(os.getenv("TELEGRAM_JOIN_MIN_DELAY", "30"))
        self._join_jitter = max(0, int(os.getenv("TELEGRAM_JOIN_JITTER", "15")))
        self._admin_log_enabled = (
            os.getenv(
                "TELEGRAM_ADMIN_LOG_ENABLED",
                os.getenv("TELEGRAM_POLL_ADMIN_LOGS", "true"),
            ).lower() == "true"
        )
        self._admin_log_limit = int(os.getenv("TELEGRAM_ADMIN_LOG_LIMIT", "1000"))
        self._group_join_enabled = os.getenv("TELEGRAM_GROUP_JOIN_ENABLED", "true").lower() == "true"
        self._join_links_max_per_cycle = int(os.getenv("TELEGRAM_JOIN_LINKS_MAX_PER_CYCLE", "10"))
        self._join_link_timeout = float(os.getenv("TELEGRAM_JOIN_LINK_TIMEOUT", "120"))
        raw_join_limit = os.getenv("TELEGRAM_JOIN_MESSAGE_LIMIT", "0").strip()
        try:
            parsed_join_limit = int(raw_join_limit)
        except ValueError:
            parsed_join_limit = 0
        self._join_message_limit: int | None = (
            None if parsed_join_limit <= 0 else parsed_join_limit
        )
        _spider_accts = os.getenv("TELEGRAM_SPIDER_ACCOUNTS", "")
        self._spider_accounts: set[str] = (
            {a.strip().lower() for a in _spider_accts.split(",") if a.strip()}
            if _spider_accts else set()
        )
        self._unresolvable_target_ttl = float(os.getenv("TELEGRAM_UNRESOLVABLE_TARGET_TTL_SECONDS", "86400"))
        self._unresolvable_targets: dict[str, float] = {}
        self._allow_account_name_targets = (
            os.getenv("TELEGRAM_ALLOW_ACCOUNT_NAME_TARGETS", "false").lower() == "true"
        )
        self._resolve_sweep_enabled = os.getenv("TELEGRAM_RESOLVE_SWEEP_ENABLED", "0").lower() == "1"
        self._resolve_sweep_batch = max(1, int(os.getenv("TELEGRAM_RESOLVE_SWEEP_BATCH", "25")))
        self._resolve_sweep_interval = float(os.getenv("TELEGRAM_RESOLVE_SWEEP_INTERVAL", "300"))
        self._resolve_sweep_allow_network = (
            os.getenv("TELEGRAM_RESOLVE_SWEEP_ALLOW_NETWORK", "false").lower() == "true"
        )

        # Realtime listener state — populated by collect_realtime()
        self._realtime_running = False
        self._realtime_handler_clients: set[tuple[int, int]] = set()
        # Hub-group loop guard: our own collector accounts populate this group,
        # so ingesting it would loop our own data back in. TELEGRAM_HUB_GROUP_ID
        # is the bare platform_chat_id (e.g. 5233855517); we match every Telethon
        # event.chat_id marking (basic group -X, supergroup -100X, marked input).
        self._hub_group_ids: frozenset[int] = frozenset()
        _hub_raw = _parse_optional_int_env("TELEGRAM_HUB_GROUP_ID", None)
        if _hub_raw is not None:
            _bare = abs(_hub_raw)
            _s = str(_bare)
            if _s.startswith("100") and len(_s) >= 13:
                _bare = int(_s[3:])
            self._hub_group_ids = frozenset(
                {_hub_raw, _bare, -_bare, int(f"-100{_bare}")}
            )
        # Self-bot skip filter — prevents circular loop where the realtime-feed
        # bot posts to a Telegram log group we also monitor via Telethon. Two
        # complementary layers:
        #   Layer 1: sender_id == our notify bot's user_id  (env: UC_NOTIFY_BOT_USER_ID
        #            or resolved lazily via NOTIFY_TELEGRAM_BOT_TOKEN + /getMe).
        #   Layer 2: chat_id == TELEGRAM_LOGS_CHAT_ID  (defaults to TELEGRAM_CHAT_ID
        #            / NOTIFY_TELEGRAM_CHAT_ID). Aggressive: the logs chat is ours,
        #            not a collection target.
        # See src/notifications/realtime_feed.py for the defense-in-depth pre-check.
        self._logs_chat_id: int | None = _parse_optional_int_env(
            "TELEGRAM_LOGS_CHAT_ID",
            os.getenv("TELEGRAM_CHAT_ID") or os.getenv("NOTIFY_TELEGRAM_CHAT_ID"),
        )
        self._notify_bot_user_id: int | None = _parse_optional_int_env(
            "UC_NOTIFY_BOT_USER_ID", None
        )
        self._notify_bot_user_id_lock: asyncio.Lock | None = None
        self._notify_bot_resolve_attempted = False
        # SHIP #2: extra sender ids to skip on ingest (defence-in-depth for the
        # self-bot loop, and any additional collector-owned bots that should
        # never be ingested as sources). Default seeds the known notify bot id
        # 8953242118 (@unifiedcollector234bot) so a fresh deploy is safe even
        # before /getMe resolution completes.
        self._ignore_sender_ids: frozenset[int] = _parse_int_set_env(
            "COLLECTOR_TELEGRAM_IGNORE_SENDER_IDS", "8953242118",
        )
        try:
            self._realtime_write_attempts = max(
                1,
                int(os.getenv("TELEGRAM_REALTIME_WRITE_ATTEMPTS", "3")),
            )
        except ValueError:
            self._realtime_write_attempts = 3
        try:
            self._realtime_write_retry_delay = max(
                0.0,
                float(os.getenv("TELEGRAM_REALTIME_WRITE_RETRY_DELAY", "0.75")),
            )
        except ValueError:
            self._realtime_write_retry_delay = 0.75

        # User change tracker — wires telegram_user_changes writes into _upsert_user_full.
        # Lazy: created on first DB-bound call (since pool is set up by BaseCollector at startup).
        self._user_change_tracker: UserChangeTracker | None = None

        # Reaction-list per-message cap (Q2 decision: per-emoji per-message).
        self._reaction_user_cap = int(os.getenv("TELEGRAM_REACTION_USER_CAP", "500"))
        self._poll_vote_user_cap = int(os.getenv("TELEGRAM_POLL_VOTE_USER_CAP", "500"))
        self._poll_vote_update_cooldown = max(
            60.0,
            float(os.getenv("TELEGRAM_POLL_VOTE_UPDATE_COOLDOWN_SECONDS", "1800")),
        )
        self._poll_vote_update_last_seen: dict[str, float] = {}
        self._mention_backfill_batch = int(os.getenv("TELEGRAM_MENTION_BACKFILL_BATCH", "2000"))
        self._mention_backfill_interval = float(os.getenv("TELEGRAM_MENTION_BACKFILL_INTERVAL", "60"))
        self._mention_backfill_task: asyncio.Task | None = None

        # Discussion-group dwell range — random jitter to look human (Q3 always-leave).
        self._discussion_dwell_min = int(os.getenv("TELEGRAM_DISCUSSION_DWELL_MIN", "60"))
        self._discussion_dwell_max = int(os.getenv("TELEGRAM_DISCUSSION_DWELL_MAX", "180"))
        raw_discussion_limit = os.getenv("TELEGRAM_DISCUSSION_MESSAGE_LIMIT", "200").strip()
        try:
            parsed_discussion_limit = int(raw_discussion_limit)
        except ValueError:
            parsed_discussion_limit = 200
        self._discussion_message_limit: int | None = (
            None if parsed_discussion_limit <= 0 else parsed_discussion_limit
        )
        self._discussion_leave_tasks: set[asyncio.Task] = set()
        self._discussion_leave_visit_ids: set[str] = set()
        self._discussion_leave_locks: dict[str, asyncio.Lock] = {}

        # Hot-reload task (item 4.6) — listens for new accounts via NOTIFY.
        self._hot_reload_task: asyncio.Task | None = None
        self._priority_backfill_task: asyncio.Task | None = None
        self._worker_spawn_lock = asyncio.Lock()

    def _is_spider_allowed(self, worker: "TelegramWorker") -> bool:
        """Return whether this worker may process spider/join work."""
        if not self._spider_accounts:
            return True
        return getattr(worker.account, "name", "").lower() in self._spider_accounts

    def _load_accounts(self):
        self.account_pool.load_from_env("TELEGRAM", ["NAME", "API_ID", "API_HASH", "SESSION", "PHONE"])

    async def _load_accounts_from_db(self):
        """Load accounts from telegram_user_accounts table (item 4.5).

        This supplements env-based accounts with bot-onboarded accounts stored
        in the database. Called at startup after set_pool() provides the DB pool.
        """
        if self.pool is None:
            return

        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT name, api_id, api_hash, phone, session_string
                    FROM telegram_user_accounts
                    WHERE status = 'active'
                    """
                )

            for row in rows:
                # Check if already loaded from env (env takes precedence)
                existing = [a for a in self.account_pool._accounts if a.name == row["name"]]
                if existing:
                    env_session = existing[0].credentials.get("session", "")
                    env_session_usable = bool(
                        env_session
                        and (
                            len(env_session) > 100
                            or Path(env_session).exists()
                        )
                    )
                    db_session = row["session_string"]
                    if (
                        not env_session_usable
                        and db_session
                        and len(db_session) > 100
                    ):
                        existing[0].credentials["session"] = db_session
                        logger.info(
                            "Replaced unusable env session for account %s with DB StringSession",
                            row["name"],
                        )
                    else:
                        logger.debug(
                            "Skipping DB account %s — already loaded from env",
                            row["name"],
                        )
                    continue

                self.account_pool.add_account(
                    name=row["name"],
                    credentials={
                        "api_id": str(row["api_id"]),
                        "api_hash": row["api_hash"],
                        "phone": row["phone"],
                        "session": row["session_string"],  # StringSession export
                    },
                )
                logger.info("Loaded account %s from telegram_user_accounts", row["name"])

        except Exception as exc:
            logger.warning("Failed to load accounts from DB: %s", exc)

    def set_pool(self, pool):
        """Override BaseCollector.set_pool to also wire UserChangeTracker."""
        super().set_pool(pool)
        # Tracker is generic — needs the asyncpg pool to write to telegram_user_changes.
        self._user_change_tracker = UserChangeTracker(pool)
        self._account_state_repo = AccountStateRepository(pool)

    async def _restore_account_pool_state(self) -> None:
        """Restore durable Telegram account cooldowns before heavy API work."""
        if self.pool is None:
            return
        try:
            repo = getattr(self, "_account_state_repo", None) or AccountStateRepository(self.pool)
            await repo.clear_expired_cooldowns()
            loaded = await repo.load_into_pool(self.account_pool)
            restored = await self._restore_flood_waits_from_events()
            if loaded or restored:
                logger.info(
                    "Telegram account state restored: account_state=%d active_floodwait=%d",
                    loaded,
                    restored,
                )
        except Exception as exc:
            logger.warning("Telegram account state restore failed: %s", exc)

    async def _flush_account_pool_state(self) -> None:
        """Persist AccountPool cooldowns/quotas across collector restarts."""
        if self.pool is None:
            return
        try:
            repo = getattr(self, "_account_state_repo", None) or AccountStateRepository(self.pool)
            await repo.flush_pool(self.account_pool)
        except Exception as exc:
            logger.debug("Telegram account state flush failed: %s", exc)

    async def _record_history_throughput(self, account: str) -> None:
        """Persist only measured historical-drain telemetry; realtime is reserved.

        ``cooldown_until`` is a display snapshot. Restart recovery deliberately
        reads the authoritative ``rate_limit_events`` ledger instead.
        """
        if self.pool is None:
            return
        row = self._history_scheduler.snapshot(account)
        cooldown_seconds = max(0, int(row["cooldown_seconds"] or 0))
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO telegram_account_throughput
                        (account_identity,claim_budget,active_claims,claims_done,written_messages,
                         write_rate,flood_waits,cooldown_until,updated_at)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,
                            CASE WHEN $8::int > 0 THEN now()+($8::text || ' seconds')::interval ELSE NULL END,now())
                    ON CONFLICT (account_identity) DO UPDATE SET
                        claim_budget=EXCLUDED.claim_budget, active_claims=EXCLUDED.active_claims,
                        claims_done=EXCLUDED.claims_done, written_messages=EXCLUDED.written_messages,
                        write_rate=EXCLUDED.write_rate, flood_waits=EXCLUDED.flood_waits,
                        cooldown_until=EXCLUDED.cooldown_until, updated_at=now()
                    """,
                    account, row["claim_budget"], row["active_claims"], row["claims_done"],
                    row["written_messages"], row["write_rate"], row["flood_waits"], cooldown_seconds,
                )
        except Exception:
            logger.debug("telegram throughput telemetry write failed", exc_info=True)

    async def _record_history_baseline(self) -> None:
        """Make connected, idle accounts visible before their first history claim."""
        for worker in self._workers:
            await self._record_history_throughput(worker.account.name)

    async def _restore_flood_waits_from_events(self) -> int:
        """Hydrate active Telegram FloodWait cooldowns recorded before restart."""
        if self.pool is None:
            return 0
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT account,
                       MAX(created_at + (COALESCE(cooldown_seconds, 0) * INTERVAL '1 second'))
                           AS cooldown_until
                FROM rate_limit_events
                WHERE source = 'telegram'
                  AND scope = 'flood_wait'
                  AND account IS NOT NULL
                  AND COALESCE(cooldown_seconds, 0) > 0
                  AND created_at + (COALESCE(cooldown_seconds, 0) * INTERVAL '1 second') > NOW()
                GROUP BY account
                """
            )
        if not rows:
            return 0
        now_wall = datetime.now(timezone.utc)
        restored = 0
        with self.account_pool._lock:  # noqa: SLF001 - AccountStateRepository uses the same boundary.
            by_name = {a.name: a for a in self.account_pool._accounts}
            for row in rows:
                account_name = row["account"]
                acct = by_name.get(account_name)
                if acct is None:
                    continue
                deadline = row["cooldown_until"]
                if deadline is None:
                    continue
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                seconds_left = (deadline - now_wall).total_seconds()
                if seconds_left <= 0:
                    continue
                locked_until = time.monotonic() + seconds_left
                if locked_until > acct.locked_until:
                    acct.locked_until = locked_until
                    acct.cooldown_reason = "flood_wait"
                    acct.last_error_kind = "flood_wait"
                    restored += 1
        return restored

    async def _mark_runtime_healthy(self, detail: str) -> None:
        """Clear stale source_health failures after a clean Telegram reconnect."""
        if self.pool is None:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO source_health (source, status, last_success_at, last_error, updated_at)
                    VALUES ('telegram', 'running', NOW(), NULL, NOW())
                    ON CONFLICT (source) DO UPDATE
                    SET status='running',
                        last_success_at=NOW(),
                        last_error=NULL,
                        updated_at=NOW()
                    """,
                )
            logger.info("telegram source_health recovered: %s", detail)
        except Exception:
            logger.debug("telegram source_health recovery update failed", exc_info=True)

    @property
    def account_media_dir(self) -> Path:
        # Use session name for isolation (kept for backward compat).
        acc_name = sanitize_name(self._session_name)
        path = self.media_dir / f"session_{acc_name}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _account_media_dir_for(self, worker: "TelegramWorker") -> Path:
        acc_name = sanitize_name(worker.account.name)
        path = self.media_dir / f"session_{acc_name}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------

    def _connected_workers(self) -> list[TelegramWorker]:
        """Return currently usable workers without touching session files."""
        live: list[TelegramWorker] = []
        for worker in self._workers:
            client = getattr(worker, "client", None)
            if client is None:
                continue
            try:
                if client.is_connected():
                    live.append(worker)
            except Exception:
                continue
        return live

    async def _spawn_workers(self) -> list[TelegramWorker]:
        """Connect one TelegramClient per loaded account, sequentially with delays.
        
        We connect sequentially (not in parallel) because Telegram rate-limits
        multiple concurrent connections from the same IP. A small delay between
        connections avoids triggering this limit.
        """
        async with self._worker_spawn_lock:
            accounts = list(self.account_pool._accounts)  # snapshot
            if not accounts:
                logger.error("No Telegram accounts in pool — cannot start workers")
                return []

            account_names = {acc.name for acc in accounts}
            live: list[TelegramWorker] = [
                w for w in self._connected_workers()
                if w.account.name in account_names
            ]
            live_names = {w.account.name for w in live}
            if len(live_names) == len(account_names):
                logger.info(
                    "Telegram workers already connected: %d/%d; reusing existing clients",
                    len(live_names), len(account_names),
                )
                self._workers = live
                self._primary_client = live[0].client if live else None
                await self._mark_runtime_healthy("all configured workers connected")
                return live

            # Drop stale disconnected worker objects before opening missing sessions.
            stale = [
                w for w in self._workers
                if w.account.name in account_names and w.account.name not in live_names
            ]
            for worker in stale:
                await worker.disconnect()

            next_worker_id = 0
            if live:
                next_worker_id = max(w.worker_id for w in live) + 1
            workers = list(live)
            for acc in accounts:
                if acc.name in live_names:
                    continue
                workers.append(TelegramWorker(self, acc, next_worker_id))
                next_worker_id += 1

            for w in workers:
                if w.account.name in live_names:
                    continue
                try:
                    connect_timeout = int(os.getenv("TELEGRAM_CONNECT_TIMEOUT_SECONDS", "90"))
                    await asyncio.wait_for(w.connect(), timeout=connect_timeout)
                    live.append(w)
                    live_names.add(w.account.name)
                    # 15s between new connections — prevents Telegram treating rapid
                    # parallel logins as a security event and revoking auth keys.
                    if len(live_names) < len(account_names):
                        await asyncio.sleep(15)
                except asyncio.TimeoutError:
                    logger.error(
                        "[worker=%d account=%s] connect timed out after 45s",
                        w.worker_id, w.account.name,
                    )
                    await w.disconnect()
                except Exception as e:
                    logger.error(
                        "[worker=%d account=%s] failed to connect: %s",
                        w.worker_id, w.account.name, e,
                    )
                    await w.disconnect()

            self._workers = live
            if live:
                self._primary_client = live[0].client
            # P4-5: session-volume drift guard. Authoritative sessions are host files
            # synced into the named volume by the boot script; a manual `compose up`
            # bypasses that sync and can drift to stale/unauthorized sessions ->
            # silent auth failure. Log LOUDLY (not INFO) when any worker failed to
            # connect, naming the drifted accounts, so the gap is unmissable.
            failed = [acc.name for acc in accounts if acc.name not in live_names]
            if failed:
                logger.error(
                    "TELEGRAM SESSION DRIFT: only %d/%d worker(s) connected. "
                    "UNAUTHORIZED/UNREACHABLE accounts: %s. The boot session-sync was "
                    "likely bypassed (manual `compose up`?). Re-run the boot script or "
                    "restore authorized .session files.",
                    len(live), len(accounts), ", ".join(sorted(failed)),
                )
            else:
                logger.info(
                    "Telegram parallel mode: %d/%d worker(s) connected",
                    len(live), len(accounts),
                )
                await self._mark_runtime_healthy("all configured workers connected")
            return live

    async def _auto_backfill_new_accounts(self) -> None:
        """Auto-discover and backfill new Telegram accounts (item 2.4).

        For each connected worker, we check if their account name exists in a
        tracking set (`telegram_known_accounts` key-value in DB metadata, or
        just by checking if any `telegram_chats` rows were collected by them).

        For simplicity, we use a lightweight approach: check if we've seen ANY
        message from this account's phone number. If not → new account →
        run `collect_dialogs()` which enumerates all their chats.

        The discovered chats get upserted into `telegram_chats` and enqueued
        into `telegram_spider_queue` for full backfill.
        """
        for worker in self._workers:
            account_name = worker.account.name
            phone = worker.account.credentials.get("phone", "")

            # Check if we've ever seen this account.
            # Simple heuristic: if the account's phone appears in any telegram_users.phone,
            # we've processed them before. Otherwise, new account.
            seen_before = False
            if phone:
                async with self.pool.acquire() as conn:
                    row = await conn.fetchval(
                        "SELECT 1 FROM telegram_users WHERE phone = $1 LIMIT 1",
                        phone,
                    )
                    seen_before = row is not None

            if seen_before:
                logger.debug(
                    "[worker=%d account=%s] Account already known — skipping auto-backfill",
                    worker.worker_id, account_name,
                )
                continue

            logger.info(
                "[worker=%d account=%s] NEW account detected — running full dialog discovery at HIGH priority",
                worker.worker_id, account_name,
            )

            # Enumerate all dialogs this account is in.
            dialogs = await self.collect_dialogs()

            # Each dialog was upserted into telegram_chats by collect_dialogs().
            # P3-2: bounded enqueue with backpressure (was an unbounded loop).
            # New accounts get priority -500 for immediate breadth-first scraping.
            enqueued = await self._spider_enqueue(dialogs, "auto_backfill", priority=-500)

            logger.info(
                "[worker=%d account=%s] Enqueued %d/%d chat(s) for auto-backfill",
                worker.worker_id, account_name, enqueued, len(dialogs),
            )

            # Record the account's own user profile.
            try:
                me = await worker.client.get_me()
                await self._upsert_user_full(me)
            except Exception as exc:
                logger.debug("get_me() failed for account=%s: %s", account_name, exc)

    async def _listen_for_new_accounts(self) -> None:
        """Listen for pg_notify('telegram_account_added', name) and hot-reload (item 4.6).

        This runs as a background task during the collection cycle. When a new
        account is onboarded via bot or dashboard, we receive the notification,
        load the account from DB, spawn a new worker, and trigger backfill.
        """
        if self.pool is None:
            return

        try:
            conn = await self.pool.acquire()
            await conn.add_listener("telegram_account_added", self._on_account_added_notify)
            logger.info("Listening for telegram_account_added notifications")

            # Keep connection alive while listening.
            while not self._stop.is_set():
                await asyncio.sleep(5)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("_listen_for_new_accounts failed: %s", exc)
        finally:
            try:
                await conn.remove_listener("telegram_account_added", self._on_account_added_notify)
                await self.pool.release(conn)
            except Exception:
                pass

    def _on_account_added_notify(self, conn, pid, channel, payload: str) -> None:
        """Handle pg_notify callback for new account."""
        logger.info("Received telegram_account_added notification: %s", payload)
        # Schedule the async handler — can't await directly from callback.
        asyncio.create_task(self._handle_new_account(payload))

    async def _handle_new_account(self, account_name: str) -> None:
        """Load and connect a newly-onboarded account, then trigger backfill."""
        if self.pool is None:
            return

        # Load account from DB.
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT name, api_id, api_hash, phone, session_string
                FROM telegram_user_accounts
                WHERE name = $1 AND status = 'active'
                """,
                account_name,
            )

        if not row:
            logger.warning("Account %s not found or inactive — skipping hot-reload", account_name)
            return

        # Check if already loaded.
        existing = [a for a in self.account_pool._accounts if a.name == row["name"]]
        if existing:
            logger.info("Account %s already loaded — skipping", account_name)
            return

        # Add to pool.
        self.account_pool.add_account(
            name=row["name"],
            credentials={
                "api_id": str(row["api_id"]),
                "api_hash": row["api_hash"],
                "phone": row["phone"],
                "session": row["session_string"],
            },
        )
        logger.info("Hot-loaded account %s from DB", account_name)

        # Spawn a new worker for this account.
        from src.collectors.telegram import TelegramWorker
        new_account = self.account_pool._accounts[-1]  # Just added
        worker = TelegramWorker(self, new_account, len(self._workers))
        try:
            await worker.connect()
            self._workers.append(worker)
            logger.info("[worker=%d account=%s] Hot-connected new worker", worker.worker_id, account_name)
            if os.getenv("TELEGRAM_REALTIME_ENABLED", "true").lower() == "true":
                self._register_realtime_handlers_for_worker(worker)

            # Trigger full dialog discovery + backfill for the new account.
            dialogs = await self.collect_dialogs()
            # P3-2: bounded enqueue with backpressure (was an unbounded loop).
            enqueued = await self._spider_enqueue(dialogs, "hot_reload", priority=9)
            logger.info("[worker=%d] Enqueued %d/%d chats for hot-reload backfill", worker.worker_id, enqueued, len(dialogs))

        except Exception as exc:
            logger.error("Failed to hot-connect account %s: %s", account_name, exc)

    async def _queue_priority_account_backfills(self) -> None:
        """Promote the configured accounts' dialogs without resetting queue state."""
        configured = os.getenv(
            "TELEGRAM_PRIORITY_ACCOUNTS", os.getenv("TELEGRAM_PRIORITY_ACCOUNT", "")
        )
        account_names = dict.fromkeys(
            name.strip() for name in configured.split(",") if name.strip()
        )
        for account_name in account_names:
            worker = next(
                (w for w in self._workers if w.account.name.lower() == account_name.lower()),
                None,
            )
            if worker is None:
                logger.error("Priority Telegram account %s is not connected", account_name)
                continue
            try:
                # The operator explicitly froze this support dialog and message.
                dialogs = await self.collect_dialogs(
                    workers=(worker,), exclude_chat_ids={"777000"}
                )
                enqueued = await self._spider_enqueue(
                    dialogs, f"priority:{account_name}", priority=-1000
                )
                logger.info(
                    "Priority Telegram account %s promoted %d/%d dialogs for full backfill",
                    account_name, enqueued, len(dialogs),
                )
            except Exception as exc:
                logger.error("Priority Telegram account %s backfill failed: %s", account_name, exc)

    def _target_unresolvable_until(self, target: str) -> float:
        until = self._unresolvable_targets.get(str(target), 0.0)
        if until and until <= time.monotonic():
            self._unresolvable_targets.pop(str(target), None)
            return 0.0
        return until

    def _remember_unresolvable_target(self, target: str) -> None:
        if self._unresolvable_target_ttl <= 0:
            return
        self._unresolvable_targets[str(target)] = time.monotonic() + self._unresolvable_target_ttl

    async def _mark_collection_target_error(self, target_id: str, status: str, error: str) -> None:
        if self.pool is None:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE collection_targets
                    SET status = $3,
                        error_message = $4,
                        last_collection_at = NOW()
                    WHERE source = $1 AND target_id = $2
                    """,
                    self.SOURCE_NAME,
                    target_id,
                    status,
                    (error or "")[:500],
                )
        except Exception as exc:
            logger.debug(
                "Failed to mark telegram target %s as %s: %s",
                target_id,
                status,
                exc,
            )

    def _dispatch(self, targets: list[str], num_workers: int) -> list[list[str]]:
        """Hash-bucket targets so each chat is owned by exactly one worker.

        Even if multiple accounts are members of the same chat, only one
        worker (one account) will scrape it per cycle — shared-channel dedup.
        """
        buckets: list[list[str]] = [[] for _ in range(num_workers)]
        for t in targets:
            idx = (hash(t) & 0x7FFFFFFF) % num_workers
            buckets[idx].append(t)
        for i, b in enumerate(buckets):
            logger.info("[dispatch] worker=%d -> %d target(s)", i, len(b))
        return buckets

    # ------------------------------------------------------------------
    # Top-level collect (parallel)
    # ------------------------------------------------------------------

    async def collect(self, targets: list[str]):
        if not self._api_id or not self._api_hash:
            logger.error("TELEGRAM_API_ID and TELEGRAM_API_HASH required")
            return

        # Longer delay to let other collectors (instagram/tiktok) finish their
        # SYNC initialization that blocks the event loop. Without this, our
        # async connects never complete because instaloader's retry loops freeze
        # the entire asyncio event loop.
        logger.info("[telegram.collect] waiting 30s for other collectors to settle...")
        await asyncio.sleep(30)
        # Periodic maintenance runs as independent tasks from the start: the
        # worker backfill/spider gathers below can block for many hours, so
        # anything placed after them (or at realtime entry) never ran.
        self._start_maintenance_loops()

        # Rate-limit full reconnect cycles — Telegram revokes auth keys when
        # all accounts reconnect rapidly in a short window (e.g. container restarts).
        # Enforce minimum 5 minutes between full connection attempts.
        now = asyncio.get_event_loop().time()
        last = getattr(self, "_last_connect_time", 0)
        min_interval = 300.0  # 5 minutes
        if last and now - last < min_interval:
            wait = min_interval - (now - last)
            logger.info("[telegram.collect] rate-limiting reconnect — waiting %.0fs", wait)
            await asyncio.sleep(wait)
        self._last_connect_time = asyncio.get_event_loop().time()

        logger.info("[telegram.collect] ENTER with %d targets", len(targets))

        # Load accounts from DB (supplements env-based accounts) — item 4.5
        logger.info("[telegram.collect] calling _load_accounts_from_db")
        await self._load_accounts_from_db()
        await self._restore_account_pool_state()
        await self._recover_interrupted_spider_queue()

        logger.info("[telegram.collect] calling _spawn_workers")
        self._workers = await self._spawn_workers()

        # Start the listener even when this collection cycle has no connected
        # workers, so bot-onboarded accounts can recover the collector in place.
        if self._hot_reload_task is None or self._hot_reload_task.done():
            self._hot_reload_task = asyncio.create_task(self._listen_for_new_accounts())
            logger.info("[telegram.collect] hot_reload_task started")

        if not self._workers:
            logger.error("No Telegram workers connected — aborting cycle")
            return
        logger.info("[telegram.collect] got %d workers", len(self._workers))
        await self._recover_pending_discussion_leaves()

        # Register realtime handlers EARLY — telethon fires them from each client's own
        # update loop the moment they're attached, so LIVE messages stream in while the
        # heavy historical backfill below runs. (Previously realtime started only AFTER
        # backfill, so live capture stalled for hours behind a multi-thousand-chat backfill.)
        if os.getenv("TELEGRAM_REALTIME_ENABLED", "true").lower() == "true":
            try:
                await self._register_realtime_handlers()
            except Exception as e:
                logger.error("early realtime handler registration failed: %s", e)
        await self._record_history_baseline()

        # Auto-backfill new accounts (item 2.4).
        # For each connected worker, check if their account name has been seen
        # before. If not, run full collect_dialogs() to discover all their chats
        # and queue them for backfill.
        # Keep startup media/realtime-first. This path can be expensive because
        # collect_dialogs() iterates every connected worker; a weak "new account"
        # heuristic previously re-ran it for old accounts after each restart and
        # destabilized MTProto sessions. Hot-added accounts still use the explicit
        # _handle_new_account backfill path below.
        auto_backfill_enabled = (
            os.getenv("TELEGRAM_AUTO_BACKFILL_NEW_ACCOUNTS", "false").lower() == "true"
        )
        if auto_backfill_enabled and self.pool is not None:
            logger.info("[telegram.collect] starting _auto_backfill_new_accounts")
            await self._auto_backfill_new_accounts()
            logger.info("[telegram.collect] finished _auto_backfill_new_accounts")

        # HubNotifier + BotPool keyed off the primary client (first worker).
        self._hub_notifier.set_client(self._primary_client)
        await self._hub_notifier.start()
        await self._bot_pool.start_health_monitor()
        logger.info("[telegram.collect] HubNotifier + BotPool started")

        if not getattr(self, "_mention_backfill_task", None):
            self._mention_backfill_task = asyncio.create_task(self._mention_backfill_loop())

        self._hub_notifier.notify(
            NotifyCategory.COLLECTION_START,
            f"Starting collection of {len(targets)} targets across {len(self._workers)} accounts",
        )

        # Claim the initial bounded history window while realtime handlers are
        # active, before a long ordinary target sweep can delay it indefinitely.
        if os.getenv("TELEGRAM_SPIDER_ENABLED", "true").lower() == "true":
            try:
                configured_spider_workers = [
                    w for w in self._workers
                    if self._is_spider_allowed(w)
                ]
                spider_workers = [
                    w for w in configured_spider_workers
                    if self._worker_can_resolve(w)
                ]
                if self._spider_accounts and not configured_spider_workers:
                    logger.warning(
                        "Spider enabled but no connected workers match TELEGRAM_SPIDER_ACCOUNTS=%s; skipping spider queue",
                        ",".join(sorted(self._spider_accounts)),
                    )
                elif configured_spider_workers and not spider_workers:
                    logger.warning(
                        "Spider enabled but allowed Telegram accounts are cooling down; skipping spider queue"
                    )
                elif self._spider_accounts and len(spider_workers) < len(self._workers):
                    logger.info("Spider restricted to accounts: %s (%d/%d workers)",
                                ", ".join(sorted(self._spider_accounts)), len(spider_workers), len(self._workers))
                if spider_workers:
                    spider_tasks = [
                        asyncio.create_task(self._process_spider_queue(worker))
                        for worker in spider_workers
                    ]
                    # Give existing priority rows the first claim before the slow
                    # dialog enumeration starts in its own task.
                    await asyncio.sleep(0)
                    if self._priority_backfill_task is None or self._priority_backfill_task.done():
                        self._priority_backfill_task = asyncio.create_task(
                            self._queue_priority_account_backfills()
                        )
                    results = await asyncio.gather(*spider_tasks, return_exceptions=True)
                    for w, result in zip(spider_workers, results):
                        if isinstance(result, Exception):
                            logger.error("Spider queue worker=%d crashed: %s", w.worker_id, result)
            except Exception as e:
                logger.error("Spider queue processing failed: %s", e)

        # Check a small, priority-ordered channel batch after the initial
        # history claims have started. This discussion-only pass must not run
        # full channel history, or it could stall on the same work it follows.
        if os.getenv("TELEGRAM_SPIDER_ENABLED", "true").lower() == "true":
            spider_workers = [
                w for w in self._workers
                if self._is_spider_allowed(w) and self._worker_can_resolve(w)
            ]
            try:
                startup_channel_limit = min(
                    3,
                    max(0, int(os.getenv("TELEGRAM_DISCUSSION_STARTUP_CHANNELS_PER_ACCOUNT", "3"))),
                )
            except ValueError:
                startup_channel_limit = 3
            if spider_workers and startup_channel_limit:
                logger.info(
                    "[telegram.collect] prioritizing pending channel targets after initial history claims: workers=%d per_worker_limit=%d",
                    len(spider_workers), startup_channel_limit,
                )
                first_batch_visits = await self._prefetch_discussion_channels(
                    spider_workers, per_worker_limit=startup_channel_limit
                )
                if first_batch_visits == 0:
                    logger.info(
                        "[telegram.collect] first discussion batch found no linked groups; checking the next bounded batch"
                    )
                    await self._prefetch_discussion_channels(
                        spider_workers, per_worker_limit=startup_channel_limit
                    )

        # Dispatch targets to workers (hash-based, shared-chat aware).
        buckets = self._dispatch(targets, len(self._workers))
        for w, bucket in zip(self._workers, buckets):
            w._claimed_chats = set(bucket)

        drain_task = None
        if os.getenv("TELEGRAM_SPIDER_ENABLED", "true").lower() == "true":
            drain_task = asyncio.create_task(self._drain_history_during_target_sweep())
        try:
            # Run all workers concurrently — true parallelism.
            results = await asyncio.gather(
                *(w.run_targets(bucket) for w, bucket in zip(self._workers, buckets)),
                return_exceptions=True,
            )
        finally:
            if drain_task is not None:
                drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)
        for w, r in zip(self._workers, results):
            if isinstance(r, Exception):
                logger.error(
                    "[worker=%d account=%s] worker crashed: %s",
                    w.worker_id, w.account.name, r,
                )

        # Launch the resolve-only sweep as an INDEPENDENT task now that workers are
        # connected — BEFORE the blocking spider drain below (and collect_realtime),
        # which can sit for hours deep-backfilling large channels. As its own task it
        # runs on the event loop concurrently with those blocked gathers, so dead
        # chats get reclassified promptly instead of waiting for a worker to free up.
        if self._workers and not getattr(self, "_sweep_task", None):
            self._sweep_task = asyncio.create_task(self._resolve_sweep_loop())

        if self._group_join_enabled:
            try:
                await self._process_join_queue()
            except Exception as e:
                logger.error("Join queue failed: %s", e)

        if self._story_enabled:
            try:
                await self._scan_stories(self._workers[0], targets)
            except Exception as e:
                logger.error("Story scan failed: %s", e)

        # Tier 5: drain shared/live-location coords from message metadata into
        # telegram_message_locations (bounded per-cycle; reads existing data).
        if os.getenv("TELEGRAM_LOCATION_BACKFILL_ENABLED", "true").lower() == "true":
            try:
                await self._backfill_message_locations(
                    int(os.getenv("TELEGRAM_LOCATION_BACKFILL_BATCH", "500")))
            except Exception as e:
                logger.debug("location backfill failed: %s", e)

        # ── REALTIME LISTENER (the missing wire) ────────────────────────────
        # collect_realtime() was defined but NEVER called, so telegram only ever
        # ran the one-shot backfill/spider pass above and caught NO new messages
        # (root cause of the multi-day message gap). Registering the @client.on
        # NewMessage handlers + parking here makes collect() BLOCK as a true
        # realtime source (same model as whatsapp). Backfill/spider above run
        # once per (re)launch; from here the telethon update loop owns the
        # session uncontended, so get_difference can catch up the gap and live
        # messages stream in. Gated so it can be disabled if ever needed.
        if os.getenv("TELEGRAM_REALTIME_ENABLED", "true").lower() == "true":
            logger.info("[telegram.collect] entering realtime listener (parks until stop)")
            poll_vote_refresh_task = asyncio.create_task(
                self._poll_vote_refresh_loop(),
                name="telegram-poll-vote-refresh",
            )
            try:
                await self.collect_realtime()
            finally:
                poll_vote_refresh_task.cancel()
                await asyncio.gather(poll_vote_refresh_task, return_exceptions=True)
        else:
            await self._refresh_poll_vote_batch()

    def _start_maintenance_loops(self) -> None:
        tasks = getattr(self, "_maintenance_tasks", None) or []
        if any(not t.done() for t in tasks):
            return
        self._maintenance_tasks = [
            asyncio.create_task(self._location_backfill_loop(), name="telegram-location-backfill"),
            asyncio.create_task(self._join_queue_loop(), name="telegram-join-queue"),
        ]

    async def _join_queue_loop(self) -> None:
        """Re-run the invite-link join queue while parked in realtime mode.

        It only ran in the one-shot startup pass, where the allowed spider
        accounts were often still cooling down (debug-logged skip): no
        link_approvals row was ever written and telegram_invite_visits went
        stale on 2026-10-16 while 12k+ t.me links were discovered. Joins stay
        bounded by the hourly join budget and per-cycle cap.
        """
        interval = max(300, int(os.getenv("TELEGRAM_JOIN_QUEUE_INTERVAL", "1800")))
        first = True
        while True:
            # Short warmup on the first pass so workers have connected.
            await _maintenance_sleep(300 if first else interval)
            first = False
            if not self._group_join_enabled:
                continue
            try:
                await self._process_join_queue()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[telegram.join] join queue iteration failed", exc_info=True)

    async def _location_backfill_loop(self) -> None:
        """Keep extracting shared/live locations while parked in realtime mode.

        The startup-pass backfill runs at most once per launch (and was not
        reached at all on some launches), so geo messages arriving during the
        day sat unextracted until a restart. The query is index-backed (~50ms).
        """
        interval = max(60, int(os.getenv("TELEGRAM_LOCATION_BACKFILL_INTERVAL", "900")))
        batch = int(os.getenv("TELEGRAM_LOCATION_BACKFILL_BATCH", "500"))
        while True:
            if os.getenv("TELEGRAM_LOCATION_BACKFILL_ENABLED", "true").lower() == "true":
                try:
                    await self._backfill_message_locations(batch)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("[telegram.location] backfill loop iteration failed", exc_info=True)
            await _maintenance_sleep(interval)

    async def _poll_vote_refresh_loop(self) -> None:
        """Refresh a small, hourly batch of existing public group polls.

        Poll voter enumeration used to run only when a poll message was first
        ingested or changed. Older polls therefore never got voter rows unless
        Telegram emitted another update for them. Keep this pass deliberately
        small: one poll per connected account each hour, and only for
        non-anonymous group polls. Telegram forbids voter enumeration for
        broadcast-channel polls, and the collector never casts votes.
        """
        while True:
            try:
                refreshed = await self._refresh_poll_vote_batch()
                if refreshed:
                    logger.info(
                        "[telegram.poll] checked %d existing group poll(s)",
                        refreshed,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[telegram.poll] voter refresh batch failed", exc_info=True)
            await asyncio.sleep(3600)

    async def _refresh_poll_vote_batch(self) -> int:
        """Claim at most one stale group poll per available account and inspect it."""
        if self.pool is None or not self._workers:
            return 0
        workers = [worker for worker in self._workers if self._worker_can_resolve(worker)]
        if not workers:
            return 0

        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH candidates AS (
                    SELECT p.message_id, m.platform_message_id,
                           c.platform_chat_id, c.id AS chat_uuid
                      FROM telegram_polls p
                      JOIN telegram_messages m ON m.id = p.message_id
                      JOIN telegram_chats c ON c.id = m.chat_id
                     WHERE p.is_anonymous = FALSE
                       AND p.total_voters > 0
                       AND c.type IN ('group', 'supergroup')
                       AND (
                            p.voters_checked_at IS NULL
                            OR p.voters_checked_at <= NOW() - INTERVAL '24 hours'
                       )
                     ORDER BY p.voters_checked_at ASC NULLS FIRST,
                              p.refreshed_at ASC,
                              p.message_id
                     LIMIT $1
                     FOR UPDATE OF p SKIP LOCKED
                )
                UPDATE telegram_polls p
                   SET voters_checked_at = NOW()
                  FROM candidates c
                 WHERE p.message_id = c.message_id
                RETURNING c.message_id, c.platform_message_id,
                          c.platform_chat_id, c.chat_uuid
                """,
                len(workers),
            )

        checked = 0
        for index, row in enumerate(rows):
            preferred = workers[index % len(workers)]
            platform_message_id = str(row["platform_message_id"] or "")
            chat_message_ids = platform_message_id.split(":", 1)
            if len(chat_message_ids) != 2:
                logger.debug("[telegram.poll] skipped poll with malformed message reference")
                continue
            try:
                message_id = int(chat_message_ids[1])
                worker, entity = await self._resolve_entity_any_worker(
                    preferred, str(row["platform_chat_id"])
                )
                await self.wait_rate_limit("telegram.org")
                message = await worker.client.get_messages(entity, ids=message_id)
                if isinstance(message, (list, tuple)):
                    message = message[0] if message else None
                if message is None or getattr(message, "poll", None) is None:
                    continue
                voter_count = await self._enumerate_poll_votes_and_enqueue(
                    worker,
                    message,
                    str(row["platform_chat_id"]),
                    row["message_id"],
                    chat_uuid=row["chat_uuid"],
                )
                checked += 1
                if voter_count:
                    logger.info(
                        "[telegram.poll] processed %d voter record(s) for an existing group poll",
                        voter_count,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info(
                    "[telegram.poll] existing poll refresh deferred (%s)",
                    type(exc).__name__,
                )
        return checked

    async def _spider_enqueue(self, rows, source_tag: str, priority: int = 8) -> int:
        """P3-2: bounded enqueue into telegram_spider_queue with backpressure.

        Unbounded auto_backfill enqueue (1500+ pending) vs a single-worker drain
        cadence produced an ever-growing backlog that starved live collection.
        This caps the pending depth at TELEGRAM_SPIDER_QUEUE_MAX (default 2000):
        once the queue is at/over the cap we stop enqueueing new discovery work
        so collection of already-queued + realtime chats can catch up. ON CONFLICT
        DO NOTHING keeps it idempotent. Returns the number actually enqueued.
        """
        if self.pool is None:
            return 0
        cap = int(os.getenv("TELEGRAM_SPIDER_QUEUE_MAX", "2000"))
        shared_enabled = False
        shared_limit = 0
        shared_count = 0
        if self.pool is not None:
            from src.core.spider_graph_store import shared_spider_enabled, bounded_limit

            shared_enabled = shared_spider_enabled("telegram")
            if shared_enabled:
                shared_limit = bounded_limit(
                    "TELEGRAM_SHARED_DISCOVERY_MAX_PER_CYCLE", 25, maximum=100
                )
        async with self.pool.acquire() as conn:
            pending = await conn.fetchval(
                "SELECT COUNT(*) FROM telegram_spider_queue WHERE status = 'pending'"
            )
        budget = cap - int(pending or 0)
        if budget <= 0:
            logger.warning(
                "spider queue at cap (%d/%d pending) - skipping %s enqueue of %d "
                "chats (backpressure)", pending, cap, source_tag, len(rows),
            )
            return 0
        enqueued = 0
        for d in rows:
            if enqueued >= budget:
                logger.warning(
                    "spider queue cap reached mid-enqueue (%s); deferred %d chats",
                    source_tag, len(rows) - enqueued,
                )
                break
            pcid = d.get("platform_chat_id")
            if not pcid:
                continue
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO telegram_spider_queue
                        (platform_chat_id, title, source, priority, status, collected_at)
                    VALUES ($1, $2, $3, $4, 'pending', NOW())
                    ON CONFLICT (platform_chat_id) DO UPDATE
                    SET title = COALESCE(EXCLUDED.title, telegram_spider_queue.title),
                        source = CASE
                            WHEN EXCLUDED.priority < telegram_spider_queue.priority
                            THEN EXCLUDED.source ELSE telegram_spider_queue.source END,
                        priority = LEAST(telegram_spider_queue.priority, EXCLUDED.priority),
                        status = telegram_spider_queue.status,
                        attempts = telegram_spider_queue.attempts,
                        last_error = telegram_spider_queue.last_error,
                        collected_at = telegram_spider_queue.collected_at
                    """,
                    pcid, d.get("title"), source_tag, priority,
                )
                if shared_enabled and shared_count < shared_limit:
                    try:
                        from src.core.spider_discovery_store import persist_discovery_target
                        await persist_discovery_target(
                            conn,
                            "telegram",
                            str(pcid),
                            target_type="chat",
                            discovery_type="telegram_dialog_chat",
                            source_table="telegram_chats",
                            source_record_id=str(pcid),
                            confidence=0.9,
                            priority=priority,
                            source_metadata={
                                "source_tag": source_tag,
                                "title": d.get("title"),
                            },
                            max_pending=bounded_limit(
                                "TELEGRAM_SHARED_SPIDER_MAX_PENDING", 500, maximum=5000
                            ),
                        )
                        shared_count += 1
                    except Exception:
                        logger.debug(
                            "telegram shared dialog shadow write skipped for %s",
                            pcid,
                            exc_info=True,
                        )
            enqueued += 1
        return enqueued

    async def _prefetch_discussion_channels(
        self,
        workers: list["TelegramWorker"],
        *,
        per_worker_limit: int,
    ) -> int:
        """Visit linked discussions for a bounded batch without channel history."""
        if self.pool is None or not workers or per_worker_limit <= 0:
            return 0
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH candidates AS (
                    SELECT q.id
                      FROM telegram_spider_queue q
                      JOIN telegram_chats c ON c.platform_chat_id=q.platform_chat_id
                     WHERE q.status='pending'
                       AND c.type='channel'
                       AND (
                            q.discussion_checked_at IS NULL
                            OR q.discussion_checked_at <= now() - interval '24 hours'
                       )
                       AND NOT EXISTS (
                            SELECT 1 FROM telegram_discussion_visits v
                             WHERE v.channel_chat_id=c.id
                               AND v.joined_at > now() - interval '24 hours'
                       )
                     ORDER BY q.priority ASC,
                              q.discussion_checked_at ASC NULLS FIRST,
                              q.collected_at ASC,
                              q.id
                     LIMIT $1
                     FOR UPDATE OF q SKIP LOCKED
                )
                UPDATE telegram_spider_queue q
                   SET status='processing', discussion_checked_at=NOW()
                  FROM candidates c
                 WHERE q.id=c.id AND q.status='pending'
                RETURNING q.id, q.platform_chat_id
                """,
                per_worker_limit * len(workers),
            )
        queue_ids = [row["id"] for row in rows]
        targets = [str(row["platform_chat_id"]) for row in rows]
        queue_id_by_target = {
            str(row["platform_chat_id"]): row["id"] for row in rows
        }
        resolved_queue_ids: set[UUID] = set()
        if not targets:
            logger.info("[telegram.collect] startup discussion pass found no eligible channels")
            return 0

        buckets: list[list[str]] = [[] for _ in workers]
        for index, channel_id in enumerate(targets):
            buckets[index % len(workers)].append(channel_id)

        async def visit_bucket(worker: "TelegramWorker", channel_ids: list[str]) -> int:
            visits = 0
            for channel_id in channel_ids:
                try:
                    owner, entity = await self._resolve_entity_any_worker(worker, channel_id)
                    resolved_queue_ids.add(queue_id_by_target[channel_id])
                    if (
                        not self._is_spider_allowed(owner)
                        or not getattr(entity, "broadcast", False)
                    ):
                        continue
                    await self._upsert_chat(entity)
                    if await self._spider_discussion_group(
                        owner, entity, channel_id, startup_limits=True
                    ):
                        visits += 1
                        break
                except (EntityResolveDeferred, EntityUnresolvable):
                    continue
                except Exception as exc:  # noqa: BLE001 - keep the startup pass bounded to its targets.
                    logger.debug(
                        "startup discussion pass deferred for worker=%d (%s)",
                        worker.worker_id,
                        type(exc).__name__,
                    )
            return visits

        try:
            results = await asyncio.gather(
                *(visit_bucket(worker, bucket) for worker, bucket in zip(workers, buckets)),
                return_exceptions=True,
            )
        finally:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE telegram_spider_queue
                       SET status='pending',
                           resolve_checked_at=CASE
                               WHEN id = ANY($2::uuid[]) THEN NOW()
                               ELSE resolve_checked_at
                           END
                     WHERE id = ANY($1::uuid[]) AND status='processing'
                    """,
                    queue_ids,
                    list(resolved_queue_ids),
                )
        visits = sum(result for result in results if isinstance(result, int))
        errors = sum(isinstance(result, Exception) for result in results)
        logger.info(
            "[telegram.collect] startup discussion pass checked=%d recorded=%d worker_errors=%d",
            len(targets), visits, errors,
        )
        return visits

    async def _recover_pending_discussion_leaves(self) -> int:
        """Resume leave requests deferred by a startup FloodWait."""
        if self.pool is None or not self._workers:
            return 0
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT v.id, v.account_name, c.platform_chat_id
                  FROM telegram_discussion_visits v
                  JOIN telegram_chats c ON c.id=v.discussion_chat_id
                 WHERE v.left_at IS NULL
                   AND v.abort_reason='pending_leave'
                 ORDER BY v.joined_at ASC
                 LIMIT 100
                """
            )
        by_account = {
            str(worker.account.name).lower(): worker for worker in self._workers
        }
        scheduled = 0
        for row in rows:
            worker = by_account.get(str(row["account_name"]).lower())
            if worker is None:
                continue
            self._schedule_discussion_leave_retry(
                worker,
                str(row["platform_chat_id"]),
                row["id"],
            )
            scheduled += 1
        if scheduled:
            logger.info(
                "[telegram.collect] resuming %d pending discussion leave(s)",
                scheduled,
            )
        return scheduled

    def _schedule_discussion_leave_retry(
        self,
        worker: "TelegramWorker",
        discussion_platform_id: str,
        visit_id,
    ) -> None:
        visit_key = str(visit_id)
        if visit_key in self._discussion_leave_visit_ids:
            return
        self._discussion_leave_visit_ids.add(visit_key)
        task = asyncio.create_task(
            self._retry_discussion_leave_after_cooldown(
                worker, discussion_platform_id, visit_id
            )
        )
        self._discussion_leave_tasks.add(task)

        def clear_task(done_task: asyncio.Task) -> None:
            self._discussion_leave_tasks.discard(done_task)
            self._discussion_leave_visit_ids.discard(visit_key)

        task.add_done_callback(clear_task)

    @staticmethod
    def _is_not_participant_error(error: Exception) -> bool:
        error_name = type(error).__name__.lower()
        error_code = str(getattr(error, "message", "") or "").upper()
        error_text = str(error).strip().upper()
        return (
            error_name == "usernotparticipanterror"
            or error_code == "USER_NOT_PARTICIPANT"
            or error_text == "USER_NOT_PARTICIPANT"
        )

    async def _retry_discussion_leave_after_cooldown(
        self,
        worker: "TelegramWorker",
        discussion_platform_id: str,
        visit_id,
    ) -> None:
        """Close out a historical ``pending_leave`` row without a Telegram write.

        GAP-6 fail-closed membership guard: leaving is a membership write and
        is disabled. The account stays in the discussion; the row is
        relabelled so the recovery scan stops re-scheduling it, and the
        residual gap is logged instead of papered over with a leave that
        never ran.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE telegram_discussion_visits
                   SET abort_reason='membership_writes_disabled'
                 WHERE id=$1 AND abort_reason='pending_leave' AND left_at IS NULL
                """,
                visit_id,
            )
        logger.warning(
            "[telegram.collect] inaccessible content: membership writes disabled; "
            "deferred discussion leave for visit=%s chat=%s worker=%d was NOT sent",
            visit_id, discussion_platform_id, worker.worker_id,
        )

    async def _process_spider_queue(self, worker: "TelegramWorker"):
        """Process telegram_spider_queue jobs using the given worker's client."""
        from telethon.errors import FloodWaitError
        configured_max = int(os.getenv("TELEGRAM_SPIDER_MAX_PER_CYCLE", "50"))
        # Start at one claim per account. A clean completion earns a modest
        # extra claim in later drain windows; realtime is never budgeted here.
        claim_budget = self._history_scheduler.claim_budget(worker.account.name)
        if not self._worker_can_resolve(worker):
            logger.info(
                "[spider w=%d account=%s] skipped: account unavailable or cooling down",
                worker.worker_id,
                worker.account.name,
            )
            return 0
        await refresh_account_proximity_cache(self.pool)
        processed = 0
        attempted_chat_ids: set[str] = set()
        attempted = 0
        claims: list[tuple[str, str]] = []
        # Claim ownership before dispatch. SKIP LOCKED plus the durable
        # processing status prevents a second worker from owning the same chat.
        while not self._stop.is_set() and attempted < configured_max and len(claims) < claim_budget:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow("""
                    WITH owned_chats AS (
                        SELECT DISTINCT c.platform_chat_id
                        FROM telegram_user_accounts a
                        JOIN telegram_users u
                          ON regexp_replace(COALESCE(u.phone, ''), '[^0-9]', '', 'g')
                           = regexp_replace(COALESCE(a.phone, ''), '[^0-9]', '', 'g')
                        JOIN telegram_chat_members m ON m.user_id = u.id
                        JOIN telegram_chats c ON c.id = m.chat_id
                        WHERE a.status = 'active'
                    ), ranked AS (
                        SELECT q.id,
                               q.priority,
                               q.collected_at,
                               CASE WHEN q.platform_chat_id IN (SELECT platform_chat_id FROM owned_chats)
                                    THEN 1 ELSE 0 END AS owned_chat,
                               CASE WHEN EXISTS (
                                   SELECT 1 FROM telegram_chats c
                                   WHERE c.platform_chat_id = q.platform_chat_id
                               ) THEN 1 ELSE 0 END AS known_chat,
                               prox.proximity_tier
                        FROM telegram_spider_queue q
                        LEFT JOIN LATERAL (
                            SELECT MIN(ap.tier) AS proximity_tier
                            FROM telegram_chats c
                            JOIN telegram_chat_members m ON m.chat_id = c.id
                            JOIN telegram_users u ON u.id = m.user_id
                            JOIN account_proximity_cache ap
                              ON ap.platform = 'telegram'
                             AND ap.account_id = u.platform_user_id
                            WHERE c.platform_chat_id = q.platform_chat_id
                        ) prox ON TRUE
                        WHERE q.status = 'pending'
                          AND q.platform_chat_id <> '777000'
                          AND q.platform_chat_id <> ALL($1::text[])
                        ORDER BY
                            q.priority ASC,
                            owned_chat DESC,
                            known_chat DESC,
                            CASE
                                WHEN prox.proximity_tier IN (1, 2) THEN 2
                                WHEN prox.proximity_tier = 3 THEN 1
                                ELSE 0
                            END DESC,
                            q.priority ASC,
                            q.collected_at ASC
                        LIMIT 20
                    ),
                    candidate AS (
                        SELECT q.id
                        FROM telegram_spider_queue q
                        JOIN ranked r ON r.id = q.id
                        WHERE q.status = 'pending'
                        ORDER BY
                            r.priority ASC,
                            r.owned_chat DESC,
                            r.known_chat DESC,
                            CASE
                                WHEN r.proximity_tier IN (1, 2) THEN 2
                                WHEN r.proximity_tier = 3 THEN 1
                                ELSE 0
                            END DESC,
                            r.priority ASC,
                            r.collected_at ASC
                        LIMIT 1
                        FOR UPDATE OF q SKIP LOCKED
                    )
                    UPDATE telegram_spider_queue
                    SET status = 'processing'
                    WHERE id = (SELECT id FROM candidate)
                      AND status = 'pending'
                    RETURNING platform_chat_id, title
                """,
                    list(attempted_chat_ids),
                )
            if not row:
                break
            chat_id = row['platform_chat_id']
            attempted_chat_ids.add(str(chat_id))
            attempted += 1
            self._history_scheduler.claimed(worker.account.name)
            claims.append((str(chat_id), str(row['title'] or chat_id)))

        async def process_claim(chat_id: str, title: str, claim_number: int) -> int:
            claimed_at = time.monotonic()
            self._history_claim_accounts[chat_id] = worker.account.name
            self._history_window_limits[chat_id] = self._history_window_messages
            try:
                logger.info(
                    "[spider w=%d] processing chat %s (%s) [attempt %d/%d]",
                    worker.worker_id, chat_id, title, claim_number, claim_budget,
                )
                await self._collect_chat(worker, chat_id)
                partial = chat_id in self._history_windowed_chats
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        """UPDATE telegram_spider_queue
                              SET status = CASE WHEN $2 THEN 'pending' ELSE 'completed' END,
                                  collected_at = CASE WHEN $2 THEN NOW() ELSE collected_at END,
                                  last_error = CASE WHEN $2 THEN NULL ELSE last_error END
                            WHERE platform_chat_id = $1""",
                        chat_id,
                        partial,
                    )
                self._history_scheduler.completed(
                    worker.account.name, written=0, elapsed_seconds=time.monotonic() - claimed_at,
                )
                await self._record_history_throughput(worker.account.name)
                return 1
            except FloodWaitError as e:
                logger.warning(
                    "[spider w=%d] FloodWait %ds on chat %s — releasing back to pending",
                    worker.worker_id, e.seconds, chat_id,
                )
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE telegram_spider_queue SET status = 'pending' WHERE platform_chat_id = $1",
                        chat_id,
                    )
                await self._handle_flood_wait(worker, e)
                return 0
            except EntityResolveDeferred as exc:
                self._history_scheduler.state(worker.account.name).active_claims = max(0, self._history_scheduler.state(worker.account.name).active_claims - 1)
                logger.info(
                    "[spider w=%d] chat %s resolve deferred without attempt penalty: %s",
                    worker.worker_id, chat_id, exc,
                )
                await self._mark_spider_status(chat_id, "pending", f"resolve deferred: {exc}")
                await self._record_history_throughput(worker.account.name)
                return 0
            except EntityUnresolvable as exc:
                self._history_scheduler.state(worker.account.name).active_claims = max(0, self._history_scheduler.state(worker.account.name).active_claims - 1)
                # Every account was asked and none owns this chat (left / deleted /
                # private). Terminal — mark 'unresolvable' so it stops churning the
                # queue, distinct from a retryable 'failed'.
                logger.info(
                    "[spider w=%d] chat %s unresolvable by all %d accounts: %s",
                    worker.worker_id, chat_id, len(self._workers), exc,
                )
                await self._mark_spider_status(chat_id, "unresolvable", str(exc))
                await self._record_history_throughput(worker.account.name)
                return 0
            except Exception as exc:
                self._history_scheduler.state(worker.account.name).active_claims = max(0, self._history_scheduler.state(worker.account.name).active_claims - 1)
                # Transient (disconnect/timeout) or unknown — retry up to a cap so a
                # blip doesn't permanently kill a recoverable chat; then give up.
                await self._retry_or_fail_spider(chat_id, exc, worker.worker_id)
                await self._record_history_throughput(worker.account.name)
                return 0
            finally:
                self._history_claim_accounts.pop(chat_id, None)
                self._history_window_limits.pop(chat_id, None)
                self._history_windowed_chats.discard(chat_id)

        if claims:
            # A claim can run for a full history window. Persist it before
            # awaiting network work so /lanes shows actual in-flight load.
            await self._record_history_throughput(worker.account.name)
            results = await asyncio.gather(
                *(process_claim(chat_id, title, index) for index, (chat_id, title) in enumerate(claims, start=1)),
            )
            processed = sum(results)
        logger.info(
            "[spider w=%d] finished: processed %d chats in %d attempts",
            worker.worker_id,
            processed,
            attempted,
        )
        return processed

    async def _drain_history_during_target_sweep(self) -> None:
        """Keep bounded history windows moving before the parked realtime loop starts."""
        interval = max(1.0, float(os.getenv("TELEGRAM_BACKFILL_DRAIN_INTERVAL", "60")))
        while not self._stop.is_set():
            await asyncio.sleep(interval)
            if self._stop.is_set():
                break
            workers = [
                worker for worker in self._workers
                if self._is_spider_allowed(worker) and self._worker_can_resolve(worker)
            ]
            if not workers:
                continue
            results = await asyncio.gather(
                *(self._process_spider_queue(worker) for worker in workers),
                return_exceptions=True,
            )
            for worker, result in zip(workers, results):
                if isinstance(result, Exception):
                    logger.warning(
                        "target-sweep history drain worker=%d failed: %s",
                        worker.worker_id, type(result).__name__,
                    )

    async def _recover_interrupted_spider_queue(self) -> int:
        """Return abandoned processing jobs to pending once before workers start.

        The queue has no lease timestamp separate from its enqueue timestamp, so
        age-based reclamation can steal a long-running backfill from a live worker.
        This method runs before this collector spawns any workers; at that point
        any `processing` row belongs to a prior process that has stopped.
        """
        if self.pool is None or self._spider_queue_recovered:
            return 0
        self._spider_queue_recovered = True
        try:
            async with self.pool.acquire() as conn:
                recovered = await conn.fetchval(
                    """
                    WITH reset AS (
                        UPDATE telegram_spider_queue
                        SET status = 'pending'
                        WHERE status = 'processing'
                        RETURNING 1
                    )
                    SELECT count(*) FROM reset
                    """
                )
            count = int(recovered or 0)
            if count:
                logger.warning(
                    "[telegram.collect] recovered %d interrupted spider queue item(s)",
                    count,
                )
            return count
        except Exception as exc:
            logger.warning(
                "[telegram.collect] spider queue recovery failed: %s",
                type(exc).__name__,
            )
            return 0

    async def _mark_spider_status(self, chat_id: str, status: str, err: str):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE telegram_spider_queue SET status = $2, last_error = $3 "
                "WHERE platform_chat_id = $1",
                chat_id, status, (err or "")[:500],
            )

    async def _retry_or_fail_spider(self, chat_id: str, exc: Exception, worker_id: int):
        """Increment attempts; re-queue as 'pending' until the cap, then 'failed'."""
        max_attempts = int(os.getenv("TELEGRAM_SPIDER_MAX_ATTEMPTS", "5"))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE telegram_spider_queue "
                "SET attempts = COALESCE(attempts, 0) + 1, last_error = $2, "
                "    status = CASE WHEN COALESCE(attempts, 0) + 1 >= $3 THEN 'failed' "
                "                  ELSE 'pending' END "
                "WHERE platform_chat_id = $1 RETURNING attempts, status",
                chat_id, f"{type(exc).__name__}: {exc}"[:500], max_attempts,
            )
        attempts = row["attempts"] if row else 0
        if row and row["status"] == "failed":
            logger.warning(
                "[spider w=%d] chat %s failed after %d attempts: %s",
                worker_id, chat_id, attempts, exc,
            )
        else:
            logger.info(
                "[spider w=%d] chat %s transient (attempt %d/%d) — re-queued: %s",
                worker_id, chat_id, attempts, max_attempts, exc,
            )

    # ------------------------------------------------------------------
    # Resolve-only sweep: fast dead-chat cleanup, independent of the drain
    # ------------------------------------------------------------------

    async def _sweep_resolve_pending(self) -> dict:
        """Cheaply resolve pending chats against ALL accounts and mark the truly
        unresolvable ones terminal WITHOUT a full backfill.

        Rationale: the drain deep-backfills one chat per worker at a time, so a few
        huge channels monopolize all workers and dead chats (left/deleted/private)
        sit behind them un-reclassified. This pass only calls get_entity (no message
        pull), so it clears the dead ones in seconds each. Resolvable chats are left
        'pending' (marked resolve_checked_at) for the drain to backfill. Transient
        failures are left unchecked so the next sweep retries them.
        """
        out = {"checked": 0, "resolvable": 0, "unresolvable": 0, "transient": 0}
        if not self._workers:
            return out
        if not any(self._worker_can_resolve(w) for w in self._workers):
            logger.debug("[resolve-sweep] skipped: no account is currently available")
            return out
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT platform_chat_id FROM telegram_spider_queue "
                "WHERE status = 'pending' AND resolve_checked_at IS NULL "
                "ORDER BY priority ASC, collected_at ASC LIMIT $1",
                self._resolve_sweep_batch,
            )
        if not rows:
            return out
        for r in rows:
            if self._stop.is_set():
                break
            chat_id = r["platform_chat_id"]
            verdict = await self._resolves_on_any_worker(chat_id)
            if verdict == "ok":
                # Resolvable — mark checked, leave 'pending' for the drain.
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE telegram_spider_queue SET resolve_checked_at = now() "
                        "WHERE platform_chat_id = $1 AND status = 'pending'",
                        chat_id,
                    )
                out["resolvable"] += 1
            elif verdict == "dead":
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE telegram_spider_queue SET status = 'unresolvable', "
                        "resolve_checked_at = now(), "
                        "last_error = 'resolve-sweep: no account owns chat' "
                        "WHERE platform_chat_id = $1 AND status = 'pending'",
                        chat_id,
                    )
                out["unresolvable"] += 1
            else:  # transient — leave unchecked, retried next sweep
                out["transient"] += 1
                if verdict == "rate_limited":
                    out["checked"] += 1
                    logger.warning(
                        "[resolve-sweep] paused after Telegram rate limit while checking %s",
                        chat_id,
                    )
                    break
            out["checked"] += 1
        logger.info(
            "[resolve-sweep] checked=%d resolvable=%d unresolvable=%d transient=%d",
            out["checked"], out["resolvable"], out["unresolvable"], out["transient"],
        )
        return out

    async def _resolve_sweep_loop(self):
        """Run the resolve sweep on its own cadence, independent of the drain gather
        (which can be blocked for hours deep-backfilling a large channel)."""
        if not self._resolve_sweep_enabled:
            logger.info("[resolve-sweep] disabled; pending chats will resolve during backfill")
            return
        interval = self._resolve_sweep_interval
        logger.info(
            "[resolve-sweep] loop started (interval=%.0fs batch=%d network=%s)",
            interval,
            self._resolve_sweep_batch,
            self._resolve_sweep_allow_network,
        )
        while not self._stop.is_set():
            try:
                res = await self._sweep_resolve_pending()
                if res["checked"] == 0:
                    # Nothing unchecked left — idle longer until new chats enqueue.
                    await asyncio.sleep(interval * 5)
                    continue
            except Exception as exc:
                logger.debug("[resolve-sweep] loop error: %s", exc)
            await asyncio.sleep(interval)

    async def _handle_flood_wait(self, worker: "TelegramWorker", error, *, sleep: bool = True):
        wait_seconds = getattr(error, "seconds", 60)
        worker.state = SessionState.FLOOD_WAIT
        if sleep:
            logger.warning(
                "[worker=%d account=%s] FloodWait: sleeping %ds",
                worker.worker_id, worker.account.name, wait_seconds,
            )
        else:
            logger.warning(
                "[worker=%d account=%s] FloodWait: pinned account for %ds",
                worker.worker_id, worker.account.name, wait_seconds,
            )
        # record_flood_wait classifies the error AND sets cooldown.
        # Use the actual flood-wait seconds so the pool doesn't release the
        # account until Telegram lets us back in.
        self.account_pool.record_flood_wait(worker.account.name, float(wait_seconds))
        self._history_scheduler.flood_wait(worker.account.name, int(wait_seconds))
        await self._record_history_throughput(worker.account.name)
        await self._flush_account_pool_state()
        await record_rate_limit_event(
            self.pool,
            source="telegram",
            account=worker.account.name,
            scope="flood_wait",
            status_code=429,
            cooldown_seconds=int(wait_seconds),
            reason="Telegram FloodWaitError",
            metadata={
                "worker_id": worker.worker_id,
                "exception": type(error).__name__,
                "wait_seconds": wait_seconds,
            },
        )
        await self._record_flood_wait_health(worker.account.name, int(wait_seconds))
        if sleep:
            # Sleep at least until the flood-wait elapses (capped to 5min so we
            # don't block the worker on truly long bans — those are surfaced by
            # is_available() and the next cycle skips this acct).
            await asyncio.sleep(min(wait_seconds, 300))
            worker.state = SessionState.CONNECTED

    async def _record_flood_wait_health(self, account_name: str, wait_seconds: int) -> None:
        """Mirror the FloodWait class + next-retry instant into source_health.

        The account pool already enforces the server-provided wait (no reuse
        before cooldown expiry); this records it where operators already
        look — source_health.last_error/blocker — without touching status.
        """
        if self.pool is None:
            return
        until = datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
        detail = f"FloodWaitError {wait_seconds}s account={account_name}"
        blocker = f"flood_wait until {until.isoformat()}"
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO source_health (source, status, last_error, blocker, crash_count, updated_at)
                    VALUES ('telegram', 'running', $1, $2, 0, NOW())
                    ON CONFLICT (source) DO UPDATE
                    SET last_error = $1, blocker = $2, updated_at = NOW()
                    """,
                    detail,
                    blocker,
                )
        except Exception:
            logger.debug("source_health flood_wait record failed", exc_info=True)

    def _worker_can_resolve(self, worker: "TelegramWorker") -> bool:
        account_name = worker.account.name
        accounts = getattr(self.account_pool, "_accounts", [])
        known_to_pool = any(getattr(acct, "name", None) == account_name for acct in accounts)
        pool_available = self.account_pool.is_available(account_name) if known_to_pool else True
        if (
            getattr(worker, "state", None) == SessionState.FLOOD_WAIT
            and pool_available
        ):
            worker.state = SessionState.CONNECTED
        return (
            getattr(worker, "state", None) in (None, SessionState.CONNECTED)
            and pool_available
        )

    def _target_matches_connected_account_name(self, target: str) -> bool:
        normalized = str(target or "").strip().lstrip("@").lower()
        if not normalized:
            return False
        for worker in self._workers:
            if str(getattr(worker.account, "name", "")).strip().lstrip("@").lower() == normalized:
                return True
        for account in getattr(self.account_pool, "_accounts", []):
            if str(getattr(account, "name", "")).strip().lstrip("@").lower() == normalized:
                return True
        return False

    # ------------------------------------------------------------------
    # Per-chat collection (now takes a worker arg)
    # ------------------------------------------------------------------

    async def _resolve_entity_any_worker(self, preferred: "TelegramWorker", target: str):
        """Resolve a chat entity using whichever account is actually IN it.

        Each chat lives in exactly one of the N accounts. The spider queue hands a
        chat to whatever worker is free, so ~ (N-1)/N of the time the processing
        account isn't a member and Telethon raises "Cannot find any entity" — that
        was the real cause of the ~2k 'failed' backfills, not the sessions. Try the
        preferred worker first, then the others, and return (worker, entity) for the
        one that owns the chat so the backfill runs on the right account.
        """
        if (
            not self._allow_account_name_targets
            and self._target_matches_connected_account_name(target)
        ):
            raise EntityUnresolvable(
                f"target {target!r} matches a connected Telegram account name; "
                "dialogs for that account are auto-collected, so this is not "
                "treated as a chat/channel target"
            )
        order = [preferred] + [w for w in self._workers if w is not preferred]
        last_exc = None
        transient = False  # True if ANY account failed for a retryable reason
        # Bound EACH lookup: a half-dead connection (we see "Server closed the
        # connection" blips) must not wedge the whole backfill drain. On timeout we
        # just move to the next account.
        timeout = float(os.getenv("TELEGRAM_RESOLVE_TIMEOUT", "25"))
        for w in order:
            # A disconnected account can't answer now but MIGHT own the chat — treat
            # its unavailability as transient so we retry, not mark unresolvable.
            if not self._worker_can_resolve(w):
                transient = True
                continue
            # Queue rows persist bare IDs, while Telethon needs a marked channel
            # ID for chats that are not otherwise cached as users.
            bare_id = _as_int(target)
            forms = [bare_id, target]
            if bare_id is not None and bare_id > 0:
                forms.append(-1_000_000_000_000 - bare_id)
            # get_entity raises ValueError when this account is not in it.
            for form in forms:
                if form is None:
                    continue
                try:
                    return w, await asyncio.wait_for(w.client.get_entity(form), timeout)
                except (ValueError, TypeError) as ve:
                    last_exc = ve  # entity-not-found on this account — not transient
                    continue
                except Exception as exc:
                    last_exc = exc
                    if _is_flood_wait(exc):
                        transient = True
                        await self._handle_flood_wait(w, exc, sleep=False)
                        break
                    if _is_transient(exc):
                        transient = True
                    break  # move to the next account
        # Every account was tried. If any failure was transient, surface it so the
        # caller retries; only when ALL accounts cleanly said "not found" is the
        # chat genuinely unresolvable (left/deleted/private).
        if transient:
            raise EntityResolveDeferred(
                f"resolve deferred for {target!r}: {last_exc or 'account unavailable or in cooldown'}"
            )
        raise EntityUnresolvable(f"no connected account owns entity {target!r}")

    async def _download_any_message_media(
        self,
        worker: "TelegramWorker",
        message,
        chat_id: str,
        chat_name: str,
        chat_username: str | None,
        *,
        historical: bool = False,
    ) -> bool:
        """Download any file-backed Telegram message media we can safely fetch."""
        if not getattr(message, "media", None):
            return False
        if historical:
            storage = historical_media_storage_gate(_vault_root())
            if not storage.allowed:
                content_id = _telegram_message_content_id(chat_id, message.id)
                await self.send_to_dlq(
                    chat_id,
                    content_id,
                    f"historical media storage paused: {storage.reason}",
                )
                logger.warning("Telegram historical media paused: %s", storage.reason)
                return False

        from telethon.tl.types import MessageMediaPhoto, MessageMediaDocument

        if isinstance(message.media, MessageMediaPhoto):
            return bool(await self._handle_photo(worker, message, chat_id, chat_name, chat_username))

        if isinstance(message.media, MessageMediaDocument):
            doc = message.media.document
            size = getattr(doc, "size", 0) or 0
            if doc and (self._download_all_media or size <= self._max_media_size):
                mime = getattr(doc, "mime_type", "") or ""
                return await self._handle_document(
                    worker, message, chat_id, chat_name, mime, chat_username
                )
            if size > self._max_media_size:
                content_id = _telegram_message_content_id(chat_id, message.id)
                await self.send_to_dlq(
                    chat_id, content_id,
                    f"historical media exceeds configured size cap: {size} > {self._max_media_size}",
                )
                logger.debug(
                    "Telegram document skipped over size cap: chat=%s msg=%s size=%s cap=%s",
                    chat_id, getattr(message, "id", None), size, self._max_media_size,
                )
            return False

        # Realtime already used this generic path. Use it for historical sweeps too
        # so web previews/contacts/future Telethon media types get a best-effort
        # download instead of being silently ignored.
        return bool(await self.download_message_media(message, worker=worker, chat_id=chat_id))

    async def _resolves_on_any_worker(self, target: str) -> str:
        """Fast, cooldown-safe resolvability check for the resolve sweep.

        By default this consults Telethon's local session cache only. Calling the
        client-level get_input_entity can still perform network resolution when the
        cache is cold, which can burn all Telegram accounts with FloodWaits. Network
        fallback is therefore opt-in via TELEGRAM_RESOLVE_SWEEP_ALLOW_NETWORK=true.
        Returns 'ok' | 'dead' | 'transient' | 'rate_limited'.
        """
        cid = _as_int(target)
        transient = False
        for w in self._workers:
            if not self._worker_can_resolve(w):
                transient = True  # a disconnected account might own it — retry later
                continue
            key = cid if cid is not None else target
            try:
                session = getattr(w.client, "session", None)
                cached_lookup = getattr(session, "get_input_entity", None)
                if not callable(cached_lookup):
                    transient = True
                    continue
                cached_lookup(key)
                return "ok"
            except (ValueError, TypeError, KeyError):
                if not self._resolve_sweep_allow_network:
                    continue
            except Exception as exc:
                transient = True
                logger.debug("[resolve-sweep] local session lookup failed for %s: %s", target, exc)
                continue
            if not self._resolve_sweep_allow_network:
                continue  # this account doesn't know the chat — try the next
            try:
                await asyncio.wait_for(
                    w.client.get_input_entity(key),
                    float(os.getenv("TELEGRAM_RESOLVE_TIMEOUT", "25")),
                )
                return "ok"
            except (ValueError, TypeError):
                continue
            except Exception as exc:
                transient = True
                if _is_flood_wait(exc):
                    logger.debug("[resolve-sweep] FloodWait on network get_input_entity")
                    await self._handle_flood_wait(w, exc, sleep=False)
                    return "rate_limited"
                continue
        if transient or not self._resolve_sweep_allow_network:
            return "transient"
        return "dead"

    async def _resolve_chat_min_id(self, chat_id: str) -> int:
        """Resume min_id for one chat, seeded only from its own cursor.

        The chat-scoped row (``telegram:chat:<chat_id>``) always holds a
        numeric message id. The legacy service-level ``last_processed_id`` is
        chat-ambiguous and is never used as a seed: a non-numeric
        (target-string) value is ignored with a warning and a full safe
        backfill is scheduled for this chat instead of a silent min_id=0.
        """
        cursor = await self.checkpoint.load_chat_progress(chat_id)
        if cursor is not None:
            return cursor
        legacy = self.checkpoint.last_processed_id
        if legacy is not None and str(legacy) != "":
            logger.warning(
                "telegram/chat-%s: ignoring legacy non-chat cursor %r; "
                "scheduling full safe backfill for this chat",
                chat_id,
                str(legacy)[:50],
            )
        else:
            logger.info(
                "telegram/chat-%s: no chat cursor yet; "
                "scheduling full safe backfill for this chat",
                chat_id,
            )
        return 0

    async def _collect_chat(self, worker: "TelegramWorker", target: str):
        # Use whichever account is actually in this chat (cross-account routing).
        worker, entity = await self._resolve_entity_any_worker(worker, target)
        client = worker.client

        chat_id = str(entity.id)
        chat_name = getattr(entity, "title", None) or getattr(entity, "username", None) or chat_id
        chat_username = getattr(entity, "username", None)  # for source_url deep-links
        self.checkpoint.set_chat_account_identity(chat_id, worker.account.name)

        await self._upsert_chat(entity)
        await self._collect_profile_photo(worker, entity, chat_id, chat_name)

        # Discussion visits should not wait for a full channel-history sweep.
        # Process the linked group first, then resume the channel backfill.
        if getattr(entity, "broadcast", False):
            if not self._is_spider_allowed(worker):
                logger.debug(
                    "[worker=%d] skipping discussion spider for channel; account is outside the configured spider set",
                    worker.worker_id,
                )
            else:
                try:
                    await self._spider_discussion_group(worker, entity, chat_id)
                except Exception as exc:
                    logger.debug(
                        "_spider_discussion_group failed for channel (%s)",
                        type(exc).__name__,
                    )

        min_id = await self._resolve_chat_min_id(chat_id)
        count = 0
        seen_count = 0
        last_seen_message_id: int | None = None

        # Full-history traversal contract (GAP-4): oldest→newest via
        # ``reverse=True``, bounded below by the chat-scoped cursor. Telethon
        # defaults to newest-first; paired with a rising ``min_id`` checkpoint
        # that order permanently skips every id below the last save after an
        # interruption (the iterator's range is (min_id, ∞), so descending
        # order strands the tail). Ascending order keeps the saved id
        # monotonic: resume yields exactly the ids above the cursor — no
        # gaps, no duplicates (``min_id`` is exclusive). ``offset_id`` is
        # deliberately unused: it is redundant once ``min_id`` bounds the
        # stream and interacts with the paging direction. ``limit`` stays
        # unset because the cursor is the bound; a cursor-less chat performs
        # one full ascending backfill by design and never rescans on later
        # cycles.
        message_timeout = float(os.getenv("TELEGRAM_HISTORY_MESSAGE_TIMEOUT", "60"))
        history_limit = self._history_window_limits.get(chat_id)
        pending_message = getattr(worker, "_history_message_task", None)
        if pending_message is not None and not pending_message.done():
            raise EntityResolveDeferred("previous history iterator is still pending")
        message_iterator = client.iter_messages(
            entity, min_id=min_id, reverse=True, limit=None
        ).__aiter__()
        while not self._stop.is_set():
            message_task = asyncio.create_task(anext(message_iterator))
            worker._history_message_task = message_task
            try:
                done, _ = await asyncio.wait({message_task}, timeout=message_timeout)
                if not done:
                    # Telethon can absorb cancellation while an RPC is stuck. Keep
                    # one task per worker so a retry cannot pile up requests.
                    message_task.cancel()
                    message_task.add_done_callback(
                        lambda task: setattr(worker, "_history_message_task", None)
                        if getattr(worker, "_history_message_task", None) is task else None
                    )
                    raise asyncio.TimeoutError
                worker._history_message_task = None
                message = message_task.result()
            except StopAsyncIteration:
                worker._history_message_task = None
                break
            except asyncio.TimeoutError as exc:
                if last_seen_message_id is not None:
                    await self.checkpoint.save_chat_progress(chat_id, last_seen_message_id)
                raise EntityResolveDeferred(
                    f"history iterator timed out after {message_timeout:.0f}s"
                ) from exc
            if self._stop.is_set():
                break

            await self.wait_rate_limit("telegram.org")
            seen_count += 1
            last_seen_message_id = int(message.id)

            sender_uuid = None
            if message.sender_id:
                sender_uuid = await self._upsert_sender(worker, message.sender_id)
            await self._upsert_message(message, chat_id, sender_uuid, worker=worker)
            history_account = self._history_claim_accounts.get(chat_id)
            if history_account:
                self._history_scheduler.wrote(history_account)
                if seen_count == 1 or seen_count % self._batch_size == 0:
                    await self._record_history_throughput(history_account)

            # Forward extraction → spider queue (item 1.10).
            # When a message is forwarded from another chat or user, that source
            # is a discovery edge: we want to enqueue it for spidering.
            try:
                await self._enqueue_forward_edges(message, parent_chat_platform_id=chat_id)
            except Exception as exc:
                logger.debug("_enqueue_forward_edges failed: %s", exc)

            # Reactor enumeration (item 2.2) — enumerate who reacted and enqueue
            # them as spider seeds. Called during backfill for every message with
            # reactions. Expensive (1 API call per emoji), so rate-limited.
            if getattr(message, "reactions", None) is not None:
                try:
                    await self._enumerate_reactors_and_enqueue(worker, message, chat_id)
                except Exception as exc:
                    logger.debug("_enumerate_reactors_and_enqueue failed: %s", exc)

            if getattr(message, "media", None):
                if await self._download_any_message_media(
                    worker, message, chat_id, chat_name, chat_username, historical=True
                ):
                    count += 1

            if seen_count % self._batch_size == 0 and seen_count > 0:
                await self.checkpoint.save_chat_progress(chat_id, last_seen_message_id)
            if history_limit and seen_count >= history_limit:
                self._history_windowed_chats.add(chat_id)
                break

        # P3-6: flush the final partial batch. The per-batch save above only
        # fires on exact _batch_size multiples, so the trailing remainder
        # (up to _batch_size-1 messages) was never checkpointed — a SIGTERM or
        # normal completion mid-remainder lost that cursor progress and forced
        # re-collection on restart. Persist the last seen id unconditionally.
        if last_seen_message_id is not None:
            try:
                await self.checkpoint.save_chat_progress(chat_id, last_seen_message_id)
            except Exception:
                logger.warning("telegram/%s: final checkpoint flush failed",
                               chat_name, exc_info=True)

        if count > 0:
            logger.info(
                "[worker=%d account=%s] telegram/%s: finished processing %d media items",
                worker.worker_id, worker.account.name, chat_name, count,
            )

        if chat_id in self._history_windowed_chats:
            return seen_count

        async with self.pool.acquire() as conn:
            pending_media = await conn.fetchval(
                "SELECT COUNT(*) FROM dead_letter_queue "
                "WHERE source = 'telegram' AND status = 'pending' AND entity_id = $1",
                chat_id,
            )
        if pending_media:
            raise RuntimeError(f"media downloads pending in DLQ: {pending_media}")

        # Per-chat membership snapshot (item 1.9) — only meaningful for groups
        # where we have visibility. Channels with broadcast=True don't expose
        # iter_participants for non-admins; the call will return 0 silently.
        if getattr(entity, "megagroup", False) or not getattr(entity, "broadcast", False):
            try:
                await self.collect_chat_members(entity.id, worker=worker)
            except Exception as exc:
                logger.debug(
                    "collect_chat_members deferred-call failed for chat=%s: %s",
                    chat_id, exc,
                )

        if self._admin_log_enabled and (
            getattr(entity, "megagroup", False)
            or getattr(entity, "broadcast", False)
        ):
            try:
                await self._poll_admin_logs(worker, entity)
            except Exception as exc:
                logger.debug("admin log pass failed for chat=%s: %s", chat_id, exc)

        # Mark this target as collected in collection_targets
        logger.info("[_collect_chat] completed target=%s, calling mark_target_collected", target)
        await self.mark_target_collected(target)
        return seen_count

    async def _resolve_linked_discussion_entity(
        self,
        worker: "TelegramWorker",
        channel_entity,
        channel_platform_id: str,
        *,
        startup_limits: bool = False,
    ):
        """Fetch the linked discussion peer from Telethon's full-channel response."""
        from telethon.tl.functions.channels import GetFullChannelRequest

        client = worker.client
        timeout = float(os.getenv("TELEGRAM_RESOLVE_TIMEOUT", "25"))
        cache_key = (int(getattr(worker, "worker_id", -1)), str(channel_platform_id))
        cached = self._discussion_link_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 24 * 60 * 60:
            linked_chat_id, discussion_entity = cached[1], cached[2]
            if not linked_chat_id or discussion_entity is not None:
                return linked_chat_id, discussion_entity
        else:
            cached = None
            linked_chat_id = getattr(channel_entity, "linked_chat_id", None)
        related_chats = []
        if not linked_chat_id:
            try:
                await self.wait_rate_limit("telegram.org")
                full = await asyncio.wait_for(
                    client(GetFullChannelRequest(channel=channel_entity)), timeout
                )
                full_channel = getattr(full, "full_chat", None)
                linked_chat_id = getattr(full_channel, "linked_chat_id", None)
                related_chats = getattr(full, "chats", None) or []
            except Exception as exc:
                if _is_flood_wait(exc):
                    await self._handle_flood_wait(worker, exc, sleep=not startup_limits)
                else:
                    logger.debug(
                        "Cannot load full channel metadata for discussion lookup channel=%s: %s",
                        channel_platform_id,
                        type(exc).__name__,
                    )
                return None, None
        if not linked_chat_id:
            self._discussion_link_cache[cache_key] = (time.monotonic(), None, None)
            return None, None

        discussion_platform_id = str(linked_chat_id)
        discussion_entity = cached[2] if cached and cached[1] else next(
            (
                entity for entity in related_chats
                if str(getattr(entity, "id", "")) == discussion_platform_id
            ),
            None,
        )
        if discussion_entity is None:
            try:
                await self.wait_rate_limit("telegram.org")
                discussion_entity = await asyncio.wait_for(
                    client.get_entity(int(linked_chat_id)), timeout
                )
            except Exception as exc:
                if _is_flood_wait(exc):
                    await self._handle_flood_wait(worker, exc, sleep=not startup_limits)
                else:
                    logger.debug(
                        "Cannot resolve discussion group %s: %s",
                        linked_chat_id,
                        type(exc).__name__,
                    )
                return None, None
        self._discussion_link_cache[cache_key] = (
            time.monotonic(),
            int(linked_chat_id),
            discussion_entity,
        )
        return linked_chat_id, discussion_entity

    async def _spider_discussion_group(
        self,
        worker: "TelegramWorker",
        channel_entity,
        channel_platform_id: str,
        *,
        startup_limits: bool = False,
    ) -> bool:
        """Spider the discussion group linked to a channel (item 2.1).

        In startup mode, member and message scans are capped so the direct
        target workers are not held behind a full discussion history.

        Flow:
          1. Check if channel has `linked_chat_id`; if not, return early.
          2. Check if we've already visited this discussion group recently
             (within 24h) — if so, skip to avoid churn.
          3. If the account is not already a member, record an explicit
             residual gap (``membership_writes_disabled``) — joining is a
             membership write and is disabled; the content stays inaccessible.
          4. Run `collect_chat_members()` + a bounded recent message window
             using the membership the account already holds.
          5. Record the visit in `telegram_discussion_visits`.
        """
        client = worker.client

        # Resolve channel UUID for FK.
        async with self.pool.acquire() as conn:
            channel_row = await conn.fetchrow(
                "SELECT id FROM telegram_chats WHERE platform_chat_id = $1",
                channel_platform_id,
            )
            if channel_row is None:
                return False
            channel_uuid = channel_row["id"]

            # Check recent visits — skip if visited within 24h.
            recent = await conn.fetchval(
                """
                SELECT 1 FROM telegram_discussion_visits
                WHERE channel_chat_id = $1 AND joined_at > NOW() - INTERVAL '24 hours'
                LIMIT 1
                """,
                channel_uuid,
            )
            if recent:
                logger.debug(
                    "Skipping discussion spider for channel=%s — visited <24h ago",
                    channel_platform_id,
                )
                return False

        linked_chat_id, discussion_entity = await self._resolve_linked_discussion_entity(
            worker,
            channel_entity,
            channel_platform_id,
            startup_limits=startup_limits,
        )
        if not linked_chat_id or discussion_entity is None:
            return False
        discussion_platform_id = str(linked_chat_id)

        await self._upsert_chat(discussion_entity)
        discussion_title = (
            getattr(discussion_entity, "title", None)
            or getattr(discussion_entity, "username", None)
            or discussion_platform_id
        )

        # Resolve discussion UUID.
        async with self.pool.acquire() as conn:
            disc_row = await conn.fetchrow(
                "SELECT id FROM telegram_chats WHERE platform_chat_id = $1",
                discussion_platform_id,
            )
            discussion_uuid = disc_row["id"] if disc_row else None

        # Check if we're already a member; scraping only ever uses membership
        # the account already holds — joining is disabled (GAP-6).
        already_member = False
        try:
            # `get_participants` returns an empty iterator if not a member (for
            # supergroups you can't read). Alternatively, check left/banned flags.
            me = await client.get_me()
            me_participant = await client.get_permissions(discussion_entity, me)
            already_member = not getattr(me_participant, "left", True)
        except Exception:
            pass

        abort_reason: str | None = None
        members_collected = 0
        messages_collected = 0
        record_visit = True
        visit_recorded = False
        message_limit = self._discussion_message_limit
        if startup_limits:
            startup_message_limit = 50
            message_limit = (
                startup_message_limit
                if message_limit is None
                else min(message_limit, startup_message_limit)
            )

        if not already_member:
            # GAP-6 fail-closed membership guard: joining is a membership
            # write and is disabled. The linked discussion of a channel the
            # account has not joined is inaccessible content; log the
            # residual gap and record the visit (the 24h gate then keeps
            # this from warning every cycle). Never send JoinChannelRequest.
            abort_reason = "membership_writes_disabled"
            logger.warning(
                "[worker=%d] inaccessible content: membership writes disabled; "
                "cannot join discussion group %s (%s) for channel %s — "
                "recorded as residual gap, no join attempted",
                worker.worker_id, discussion_title, discussion_platform_id,
                channel_platform_id,
            )
        else:
            logger.debug(
                "[worker=%d] Keeping existing discussion membership for %s",
                worker.worker_id, discussion_title,
            )
            try:
                # Scrape members.
                members_collected = await self.collect_chat_members(
                    discussion_entity.id,
                    worker=worker,
                    max_participants=100 if startup_limits else None,
                    sleep_on_flood_wait=not startup_limits,
                )
                if startup_limits and not self._worker_can_resolve(worker):
                    abort_reason = "flood_wait"
                else:
                    if self._admin_log_enabled and not startup_limits:
                        try:
                            await self._poll_admin_logs(worker, discussion_entity)
                        except Exception as exc:
                            logger.debug("discussion admin log pass failed: %s", exc)

                    # Scrape discussion messages. None means all available history.
                    msg_count = 0
                    async for message in client.iter_messages(
                        discussion_entity,
                        limit=message_limit,
                    ):
                        if self._stop.is_set():
                            abort_reason = "stop_signal"
                            break
                        sender_uuid = None
                        if message.sender_id:
                            sender_uuid = await self._upsert_sender(worker, message.sender_id)
                        await self._upsert_message(message, discussion_platform_id, sender_uuid, worker=worker)
                        try:
                            await self._enqueue_forward_edges(message, discussion_platform_id)
                        except Exception:
                            pass
                        try:
                            await self._download_any_message_media(
                                worker,
                                message,
                                discussion_platform_id,
                                discussion_title,
                                getattr(discussion_entity, "username", None),
                                historical=True,
                            )
                        except Exception as exc:
                            logger.debug("discussion media download failed: %s", exc)
                        msg_count += 1
                    messages_collected = msg_count

            except Exception as exc:
                if _is_flood_wait(exc):
                    await self._handle_flood_wait(worker, exc, sleep=not startup_limits)
                    abort_reason = "flood_wait"
                else:
                    logger.error("Discussion spider failed for %s: %s", discussion_platform_id, exc)
                    abort_reason = str(type(exc).__name__)[:64]

        # Record the visit. ``left_at`` stays NULL: without membership writes
        # the collector never joins, so it never leaves either.
        if discussion_uuid is not None and record_visit:
            async with self.pool.acquire() as conn:
                await conn.fetchval(
                    """
                    INSERT INTO telegram_discussion_visits (
                        channel_chat_id, discussion_chat_id,
                        account_name, joined_at, left_at,
                        members_collected, messages_collected, abort_reason
                    ) VALUES ($1, $2, $3, NOW(), $4, $5, $6, $7)
                    RETURNING id
                    """,
                    channel_uuid,
                    discussion_uuid,
                    worker.account.name,
                    None,
                    members_collected,
                    messages_collected,
                    abort_reason,
                )
            visit_recorded = True

        logger.info(
            "[worker=%d] Discussion spider done: channel=%s discussion=%s members=%d msgs=%d limit=%s membership_writes=disabled abort=%s",
            worker.worker_id, channel_platform_id, discussion_platform_id,
            members_collected, messages_collected,
            "all" if message_limit is None else message_limit,
            abort_reason,
        )
        return visit_recorded

    async def _upsert_chat(self, entity):
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO telegram_chats (platform_chat_id, title, username, type, description, members_count, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, NOW())
                ON CONFLICT (platform_chat_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    username = EXCLUDED.username,
                    type = EXCLUDED.type,
                    description = EXCLUDED.description,
                    members_count = COALESCE(EXCLUDED.members_count, telegram_chats.members_count),
                    updated_at = NOW()
            """,
            str(entity.id),
            getattr(entity, 'title', None),
            getattr(entity, 'username', None),
            'channel' if getattr(entity, 'broadcast', False) else 'group',
            getattr(entity, 'about', None),
            getattr(entity, 'participants_count', None)
            )
        self._archive_raw_payload(
            artifact_id=f"chats/{getattr(entity, 'id', 'unknown')}",
            payload=_telethon_payload(entity),
            target_tables=["telegram_chats"],
            metadata={
                "platform_chat_id": str(getattr(entity, "id", "")),
                "username": getattr(entity, "username", None),
                "ingest_path": self.INGEST_PATH,
                "raw_payload_kind": "chat",
            },
        )

    def _archive_raw_payload(
        self,
        *,
        artifact_id: str,
        payload: dict,
        target_tables: list[str],
        metadata: dict | None = None,
    ) -> None:
        if not _tier1_raw_archives_enabled():
            return
        try:
            result = _write_raw_payload(
                source=self.SOURCE_NAME,
                artifact_id=artifact_id,
                payload=payload,
                metadata=metadata or {},
                target_tables=target_tables,
                root=_vault_root(),
            )
            report_raw_archive_result(
                self.pool,
                source=self.SOURCE_NAME,
                artifact_id=artifact_id,
                result=result,
                metadata=metadata,
                log=logger,
            )
        except Exception as exc:
            logger.debug("telegram raw archive failed for %s: %s", artifact_id, exc)
            report_raw_archive_result(
                self.pool,
                source=self.SOURCE_NAME,
                artifact_id=artifact_id,
                result=None,
                metadata=metadata,
                log=logger,
                error=str(exc),
            )

    async def _enqueue_forward_edges(self, message, parent_chat_platform_id: str) -> None:
        """If a message is a forward, enqueue its source as a spider seed.

        Telethon exposes the forward source via ``message.fwd_from`` (raw API).
        We extract:
          - ``from_id``: a Peer object for the original sender (User/Channel/Chat)
          - ``channel_post``: present when forwarded from a channel post

        For each source we enqueue ONE row into ``telegram_spider_queue``:
          - source = 'forward'
          - priority = 6 (forward signals are weak compared to direct seeds)
          - title = best-effort label (we do not fetch the entity here — that
            costs an API roundtrip; the spider worker resolves later)

        Idempotent: ON CONFLICT DO NOTHING via the unique platform_chat_id index.
        """
        fwd = getattr(message, "fwd_from", None)
        if fwd is None:
            return

        # Resolve the forward source to a platform chat/user ID string.
        from_id = getattr(fwd, "from_id", None)
        source_platform_id: str | None = None
        target_type = "chat"
        if from_id is not None:
            # PeerChannel / PeerChat / PeerUser carry channel_id / chat_id / user_id.
            for attr in ("channel_id", "chat_id", "user_id"):
                v = getattr(from_id, attr, None)
                if v is not None:
                    source_platform_id = str(v)
                    target_type = "member" if attr == "user_id" else "chat"
                    break

        # Don't enqueue self-forwards or empty sources.
        if not source_platform_id or source_platform_id == parent_chat_platform_id:
            return

        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO telegram_spider_queue
                    (platform_chat_id, source, priority, status, collected_at)
                VALUES ($1, 'forward', 6, 'pending', NOW())
                ON CONFLICT (platform_chat_id) DO NOTHING
                """,
                source_platform_id,
            )
            try:
                from src.core.spider_discovery_store import persist_discovery_target
                from src.core.spider_graph_store import shared_spider_enabled, bounded_limit

                if shared_spider_enabled("telegram"):
                    message_id = getattr(message, "id", None)
                    await persist_discovery_target(
                        conn,
                        "telegram",
                        source_platform_id,
                        target_type=target_type,
                        discovery_type="telegram_forward_source",
                        source_table="telegram_messages",
                        source_record_id=(
                            f"{parent_chat_platform_id}:{message_id}"
                            if message_id is not None
                            else f"{parent_chat_platform_id}:{source_platform_id}"
                        ),
                        confidence=0.6,
                        priority=6,
                        source_metadata={
                            "parent_chat_id": str(parent_chat_platform_id),
                            "target_type": target_type,
                        },
                        max_pending=bounded_limit(
                            "TELEGRAM_SHARED_SPIDER_MAX_PENDING", 500, maximum=5000
                        ),
                    )
            except Exception:
                logger.debug("telegram forward discovery shadow write skipped", exc_info=True)

    async def _upsert_sender(self, worker: "TelegramWorker", platform_user_id) -> str | None:
        pending_lookup = getattr(worker, "_sender_lookup_task", None)
        if pending_lookup is not None and not pending_lookup.done():
            return None
        try:
            lookup = asyncio.create_task(worker.client.get_entity(platform_user_id))
            worker._sender_lookup_task = lookup
            timeout = float(os.getenv("TELEGRAM_RESOLVE_TIMEOUT", "25"))
            done, _ = await asyncio.wait({lookup}, timeout=timeout)
            if not done:
                # Sender enrichment is optional; do not let one RPC stall history.
                lookup.cancel()
                lookup.add_done_callback(
                    lambda task: setattr(worker, "_sender_lookup_task", None)
                    if getattr(worker, "_sender_lookup_task", None) is task else None
                )
                return None
            worker._sender_lookup_task = None
            user = lookup.result()
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow("""
                    INSERT INTO telegram_users (platform_user_id, username, first_name, last_name, phone, is_bot, is_deleted, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                    ON CONFLICT (platform_user_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        first_name = EXCLUDED.first_name,
                        last_name = EXCLUDED.last_name,
                        phone = COALESCE(EXCLUDED.phone, telegram_users.phone),
                        is_bot = COALESCE(EXCLUDED.is_bot, telegram_users.is_bot),
                        is_deleted = EXCLUDED.is_deleted,
                        updated_at = NOW()
                    RETURNING id
                """,
                str(user.id), user.username, user.first_name, user.last_name,
                getattr(user, "phone", None),
                getattr(user, "bot", None),  # SYNC #40: Telethon User.bot
                getattr(user, "deleted", False),
                )
                self._archive_raw_payload(
                    artifact_id=f"users/{user.id}",
                    payload=_telethon_payload(user),
                    target_tables=["telegram_users"],
                    metadata={
                        "platform_user_id": str(user.id),
                        "username": getattr(user, "username", None),
                        "collection_account": getattr(worker.account, "name", None),
                        "ingest_path": self.INGEST_PATH,
                        "raw_payload_kind": "user",
                    },
                )
                return row['id']
        except Exception:
            try:
                async with self.pool.acquire() as conn:
                    row = await conn.fetchrow("""
                        INSERT INTO telegram_users (platform_user_id, is_deleted, updated_at)
                        VALUES ($1, TRUE, NOW())
                        ON CONFLICT (platform_user_id) DO UPDATE SET
                            is_deleted = TRUE, updated_at = NOW()
                        RETURNING id
                    """, str(platform_user_id))
                    return row['id'] if row else None
            except Exception:
                return None

    @staticmethod
    def _msg_refs(message):
        """Extract (reply_to, fwd_chat, fwd_msg, via_bot) as strings for the
        conversation-threading / forward-chain columns (were 0% populated)."""
        def _s(v):
            return str(v) if v not in (None, 0) else None
        reply_to = _s(getattr(message, "reply_to_msg_id", None))
        via_bot = _s(getattr(message, "via_bot_id", None))
        fwd_chat = fwd_msg = None
        fwd = getattr(message, "fwd_from", None)
        if fwd is not None:
            from_id = getattr(fwd, "from_id", None)
            if from_id is not None:
                for attr in ("channel_id", "chat_id", "user_id"):
                    v = getattr(from_id, attr, None)
                    if v is not None:
                        fwd_chat = _s(v)
                        break
            fwd_msg = _s(getattr(fwd, "channel_post", None) or getattr(fwd, "saved_from_msg_id", None))
        return reply_to, fwd_chat, fwd_msg, via_bot

    async def _upsert_message(self, message, chat_id, sender_uuid, worker: "TelegramWorker | None" = None):
        async with self.pool.acquire() as conn:
            chat_row = await conn.fetchrow("SELECT id FROM telegram_chats WHERE platform_chat_id = $1", str(chat_id))
            chat_uuid = chat_row['id'] if chat_row else None

            media_type = None
            if message.photo: media_type = 'photo'
            elif message.video: media_type = 'video'
            elif message.voice: media_type = 'voice'

            # Namespace message ID by chat to avoid global unique-constraint collisions
            # (different Telegram chats reuse low message IDs starting from 1).
            platform_msg_id = f"{chat_id}:{message.id}"
            reply_to, fwd_chat, fwd_msg, via_bot = self._msg_refs(message)
            payload = _telethon_payload(message)
            row = await conn.fetchrow("""
                INSERT INTO telegram_messages (
                    platform_message_id, chat_id, sender_id, text, caption,
                    media_type, platform_created_at, metadata,
                    reply_to_message_id, forward_from_chat_id, forward_from_message_id, via_bot_id,
                    is_pinned, collection_surface
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 'message_stream')
                ON CONFLICT (platform_message_id) DO NOTHING
                RETURNING id
            """,
            platform_msg_id, chat_uuid, sender_uuid, message.message, getattr(message, 'caption', None),
            media_type, message.date, json.dumps(payload, default=_tg_json),
            reply_to, fwd_chat, fwd_msg, via_bot,
            bool(getattr(message, 'pinned', False) or False)
            )

            message_uuid = row["id"] if row is not None else await conn.fetchval(
                "SELECT id FROM telegram_messages WHERE platform_message_id = $1",
                platform_msg_id,
            )
            # Capture reaction counts at backfill time (item 1.11 — historical
            # messages already carry reactions in message.reactions).
            if message_uuid is not None:
                await self._capture_message_reaction_counts(conn, message_uuid, message)
                # Capture poll state if this message is a poll (item 1.12).
                await self._capture_poll(conn, message_uuid, message)
                if worker is not None:
                    await self._enumerate_poll_votes_and_enqueue(
                        worker, message, str(chat_id), message_uuid, conn=conn, chat_uuid=chat_uuid
                    )
            # Tier 6: venue/event extraction (best effort — never breaks flow).
            await self._extract_message_event(message, chat_uuid, platform_msg_id, conn=conn)
            await self._record_message_membership_signals(
                conn,
                message,
                chat_uuid,
                sender_uuid,
                message_uuid=message_uuid,
                platform_chat_id=str(chat_id),
                platform_message_id=platform_msg_id,
            )
            await self._record_message_mentions(
                conn,
                message,
                message_uuid,
                chat_platform_id=str(chat_id),
                sender_platform_id=getattr(message, "sender_id", None),
            )
            await persist_discovered_links(
                conn,
                source="telegram",
                source_table="telegram_messages",
                source_record_id=platform_msg_id,
                context_id=str(chat_id),
                entity_id=str(getattr(message, "sender_id", "") or ""),
                text=" ".join(
                    v for v in (
                        getattr(message, "message", None),
                        getattr(message, "caption", None),
                    )
                    if v
                ),
                metadata={
                    "platform_message_id": platform_msg_id,
                    "platform_chat_id": str(chat_id),
                    "platform_sender_id": str(getattr(message, "sender_id", "") or ""),
                    "ingest_path": self.INGEST_PATH,
                },
            )
            try:
                from src.core.spider_discovery_store import persist_discovery_target
                from src.core.spider_graph_store import shared_spider_enabled, bounded_limit

                if shared_spider_enabled("telegram"):
                    link_cap = bounded_limit(
                        "TELEGRAM_SHARED_LINKS_PER_MESSAGE", 10, maximum=25
                    )
                    link_rows = await conn.fetch(
                        """
                        SELECT id, url, domain
                          FROM discovered_links
                         WHERE source = 'telegram'
                           AND source_table = 'telegram_messages'
                           AND source_record_id = $1
                           AND domain IN ('t.me', 'telegram.me', 'telegram.dog')
                         ORDER BY id
                         LIMIT $2
                        """,
                        platform_msg_id,
                        link_cap,
                    )
                    for link_row in link_rows:
                        parsed_link = self._parse_telegram_link_target(link_row["url"])
                        if parsed_link is None:
                            continue
                        await persist_discovery_target(
                            conn,
                            "telegram",
                            str(link_row["id"]),
                            target_type="link",
                            discovery_type=(
                                "telegram_invite_link"
                                if parsed_link.get("kind") == "invite"
                                else "telegram_public_link"
                            ),
                            source_table="discovered_links",
                            source_record_id=str(link_row["id"]),
                            confidence=0.65,
                            priority=6,
                            source_metadata={
                                "message_platform_id": platform_msg_id,
                                "domain": link_row["domain"],
                                "kind": parsed_link.get("kind"),
                                "username": parsed_link.get("username"),
                            },
                            max_pending=bounded_limit(
                                "TELEGRAM_SHARED_SPIDER_MAX_PENDING", 500, maximum=5000
                            ),
                        )
            except Exception:
                logger.debug("telegram message link discovery shadow write skipped", exc_info=True)
        if row is not None:
            self._progress_count += 1
        self._archive_raw_payload(
            artifact_id=f"messages/{platform_msg_id}",
            payload=payload,
            target_tables=["telegram_messages"],
            metadata={
                "platform_message_id": platform_msg_id,
                "platform_chat_id": str(chat_id),
                "platform_sender_id": str(getattr(message, "sender_id", "") or ""),
                "ingest_path": self.INGEST_PATH,
                "raw_payload_kind": "message",
            },
        )

    async def _capture_message_reaction_counts(self, conn, message_uuid, message) -> None:
        """Extract message.reactions.results → write telegram_reaction_counts.

        Used by both backfill (synchronous via _upsert_message) and Phase 2.2
        reactor enumeration. Safe to call when message.reactions is None.
        """
        try:
            reactions = getattr(message, "reactions", None)
            if reactions is None:
                return
            from telethon.tl.types import ReactionEmoji, ReactionCustomEmoji

            counts: dict[str, int] = {}
            total = 0
            for rc in (getattr(reactions, "results", None) or []):
                emoji_obj = getattr(rc, "reaction", None)
                count = int(getattr(rc, "count", 0) or 0)
                if count <= 0:
                    continue
                if isinstance(emoji_obj, ReactionEmoji):
                    key = emoji_obj.emoticon
                elif isinstance(emoji_obj, ReactionCustomEmoji):
                    key = f"custom:{emoji_obj.document_id}"
                else:
                    key = str(emoji_obj)
                counts[key] = count
                total += count

            if not counts:
                return

            await conn.execute(
                """
                INSERT INTO telegram_reaction_counts
                    (message_id, counts, total_reactions, refreshed_at)
                VALUES ($1, $2::jsonb, $3, NOW())
                ON CONFLICT (message_id) DO UPDATE SET
                    counts = EXCLUDED.counts,
                    total_reactions = EXCLUDED.total_reactions,
                    refreshed_at = NOW()
                """,
                message_uuid,
                _tg_jsonb(counts),
                total,
            )
        except Exception as exc:
            logger.debug("_capture_message_reaction_counts failed: %s", exc)

    async def _enumerate_reactors_and_enqueue(
        self, worker: "TelegramWorker", message, chat_platform_id: str
    ) -> int:
        """Fetch per-user reactors via GetMessageReactionsListRequest and enqueue as seeds.

        Phase 2.2: for any message with reactions, we call the Telegram API to
        get the list of users who reacted (up to `_reaction_user_cap` per emoji).
        Each reactor is written to `telegram_reactions` and enqueued as a USER
        spider seed.

        Returns the number of reactors discovered.
        """
        from telethon.tl.functions.messages import GetMessageReactionsListRequest

        reactions = getattr(message, "reactions", None)
        if reactions is None:
            return 0

        results = getattr(reactions, "results", None) or []
        if not results:
            return 0

        client = worker.client
        total_discovered = 0

        # Resolve message UUID for FK.
        platform_message_id = f"{chat_platform_id}:{message.id}"
        async with self.pool.acquire() as conn:
            msg_row = await conn.fetchrow(
                "SELECT id FROM telegram_messages WHERE platform_message_id = $1",
                platform_message_id,
            )
            if msg_row is None:
                return 0
            message_uuid = msg_row["id"]

        # Iterate each emoji type and fetch reactor list.
        for rc in results:
            emoji_obj = getattr(rc, "reaction", None)
            if emoji_obj is None:
                continue

            try:
                resp = await client(GetMessageReactionsListRequest(
                    peer=message.peer_id,
                    id=message.id,
                    reaction=emoji_obj,
                    limit=self._reaction_user_cap,
                ))
            except Exception as exc:
                logger.debug(
                    "GetMessageReactionsListRequest failed for msg=%s emoji=%s: %s",
                    message.id, emoji_obj, exc,
                )
                continue

            from telethon.tl.types import ReactionEmoji, ReactionCustomEmoji
            if isinstance(emoji_obj, ReactionEmoji):
                emoji_key = emoji_obj.emoticon
            elif isinstance(emoji_obj, ReactionCustomEmoji):
                emoji_key = f"custom:{emoji_obj.document_id}"
            else:
                emoji_key = str(emoji_obj)

            # resp.reactions is a list of MessagePeerReaction objects.
            for mpr in (getattr(resp, "reactions", None) or []):
                peer_id_obj = getattr(mpr, "peer_id", None)
                user_id = None
                if peer_id_obj is not None:
                    user_id = getattr(peer_id_obj, "user_id", None)
                if user_id is None:
                    continue

                user_platform_id = str(user_id)

                # Upsert user (best effort).
                try:
                    user_entity = await client.get_entity(user_id)
                    await self._upsert_user_full(user_entity)
                except Exception:
                    pass

                # Resolve user UUID.
                async with self.pool.acquire() as conn:
                    user_row = await conn.fetchrow(
                        "SELECT id FROM telegram_users WHERE platform_user_id = $1",
                        user_platform_id,
                    )
                    user_uuid = user_row["id"] if user_row else None

                    # Insert into telegram_reactions.
                    if user_uuid is not None:
                        is_big = bool(getattr(mpr, "big", False))
                        added_at = getattr(mpr, "date", None)
                        await conn.execute(
                            """
                            INSERT INTO telegram_reactions
                                (message_id, user_id, emoji, is_big, added_at, refreshed_at)
                            VALUES ($1, $2, $3, $4, $5, NOW())
                            ON CONFLICT (message_id, user_id, emoji) DO UPDATE SET
                                is_big = EXCLUDED.is_big,
                                added_at = COALESCE(EXCLUDED.added_at, telegram_reactions.added_at),
                                refreshed_at = NOW()
                            """,
                            message_uuid,
                            user_uuid,
                            emoji_key,
                            is_big,
                            added_at,
                        )

                    # Enqueue user as spider seed.
                    await conn.execute(
                        """
                        INSERT INTO telegram_spider_queue
                            (platform_chat_id, title, source, priority, status, collected_at)
                        VALUES ($1, $2, 'reactor', 7, 'pending', NOW())
                        ON CONFLICT (platform_chat_id) DO NOTHING
                        """,
                        user_platform_id,
                        None,  # title — we don't know it yet
                    )

                total_discovered += 1

        return total_discovered

    async def _enumerate_poll_votes_and_enqueue(
        self,
        worker: "TelegramWorker",
        message,
        chat_platform_id: str,
        message_uuid,
        *,
        conn=None,
        chat_uuid=None,
    ) -> int:
        """Fetch public/non-anonymous poll voters and store them as evidence."""
        poll_media = getattr(message, "poll", None)
        if poll_media is None or message_uuid is None:
            return 0
        poll = getattr(poll_media, "poll", None)
        if poll is None:
            return 0
        # Anonymous polls do not expose voter identities through Telegram.
        if not bool(getattr(poll, "public_voters", False)):
            return 0

        from telethon.tl.functions.messages import GetPollVotesRequest
        from telethon.tl.types import (
            MessagePeerVote,
            MessagePeerVoteInputOption,
            MessagePeerVoteMultiple,
        )

        option_hex_to_index: dict[str, int] = {}
        for idx, ans in enumerate(getattr(poll, "answers", None) or []):
            data = getattr(ans, "option", None)
            if isinstance(data, (bytes, bytearray)):
                option_hex_to_index[data.hex()] = idx

        users_seen = 0
        offset = ""
        client = worker.client
        owns_conn = conn is None
        if owns_conn:
            conn = await self.pool.acquire()
        try:
            while users_seen < self._poll_vote_user_cap:
                limit = min(100, self._poll_vote_user_cap - users_seen)
                try:
                    await self.wait_rate_limit("telegram.org")
                    resp = await client(GetPollVotesRequest(
                        peer=message.peer_id,
                        id=message.id,
                        limit=limit,
                        offset=offset or None,
                    ))
                except Exception as exc:
                    if _is_flood_wait(exc):
                        await self._handle_flood_wait(worker, exc)
                    else:
                        error_name = type(exc).__name__
                        error_code = str(
                            getattr(exc, "message", "") or exc
                        ).upper()
                        if (
                            error_name in {"PollVoteRequiredError", "BroadcastForbiddenError"}
                            or "POLL_VOTE_REQUIRED" in error_code
                            or "BROADCAST_FORBIDDEN" in error_code
                        ):
                            logger.info(
                                "Telegram does not expose voters for poll msg=%s (%s); no votes were cast",
                                getattr(message, "id", "?"),
                                error_name,
                            )
                        else:
                            logger.debug(
                                "GetPollVotesRequest failed for msg=%s: %s",
                                getattr(message, "id", "?"),
                                error_name,
                            )
                    break

                votes = getattr(resp, "votes", None) or []
                if not votes:
                    break
                user_entities = {
                    str(getattr(user, "id", "")): user
                    for user in (getattr(resp, "users", None) or [])
                    if getattr(user, "id", None) is not None
                }

                for vote in votes:
                    peer = getattr(vote, "peer", None)
                    user_id = getattr(peer, "user_id", None)
                    if user_id is None:
                        continue
                    user_platform_id = str(user_id)

                    user_entity = user_entities.get(user_platform_id)
                    if user_entity is not None:
                        await self._upsert_user_full(user_entity)
                    user_uuid = await self._ensure_telegram_user_stub(conn, user_platform_id)
                    if user_uuid is None:
                        continue

                    option_hexes: list[str] = []
                    if isinstance(vote, MessagePeerVoteMultiple):
                        for option in getattr(vote, "options", None) or []:
                            if isinstance(option, (bytes, bytearray)):
                                option_hexes.append(option.hex())
                    elif isinstance(vote, MessagePeerVote):
                        option = getattr(vote, "option", None)
                        if isinstance(option, (bytes, bytearray)):
                            option_hexes.append(option.hex())
                    elif isinstance(vote, MessagePeerVoteInputOption):
                        option = getattr(vote, "option", None)
                        if isinstance(option, (bytes, bytearray)):
                            option_hexes.append(option.hex())

                    option_indices = [
                        option_hex_to_index[hex_value]
                        for hex_value in option_hexes
                        if hex_value in option_hex_to_index
                    ]
                    voted_at = getattr(vote, "date", None)
                    await conn.execute(
                        """
                        INSERT INTO telegram_poll_votes
                            (message_id, user_id, option_indices, option_data, voted_at, refreshed_at)
                        VALUES ($1, $2, $3::jsonb, $4::jsonb, $5, NOW())
                        ON CONFLICT (message_id, user_id) DO UPDATE SET
                            option_indices = EXCLUDED.option_indices,
                            option_data = EXCLUDED.option_data,
                            voted_at = COALESCE(EXCLUDED.voted_at, telegram_poll_votes.voted_at),
                            refreshed_at = NOW()
                        """,
                        message_uuid,
                        user_uuid,
                        _tg_jsonb(option_indices),
                        _tg_jsonb(option_hexes),
                        voted_at,
                    )
                    await conn.execute(
                        """
                        INSERT INTO telegram_spider_queue
                            (platform_chat_id, title, source, priority, status, collected_at)
                        VALUES ($1, $2, 'poll_voter', 7, 'pending', NOW())
                        ON CONFLICT (platform_chat_id) DO NOTHING
                        """,
                        user_platform_id,
                        None,
                    )

                    if chat_uuid is None:
                        chat_row = await conn.fetchrow(
                            "SELECT id FROM telegram_chats WHERE platform_chat_id = $1",
                            str(chat_platform_id),
                        )
                        resolved_chat_uuid = chat_row["id"] if chat_row else None
                    else:
                        resolved_chat_uuid = chat_uuid
                    if resolved_chat_uuid is not None:
                        await self._upsert_chat_member_observation(
                            conn,
                            resolved_chat_uuid,
                            user_uuid,
                            role="member",
                            last_seen_at=voted_at,
                        )
                    users_seen += 1
                    if users_seen >= self._poll_vote_user_cap:
                        break

                next_offset = getattr(resp, "next_offset", None)
                if not next_offset:
                    break
                offset = next_offset
        finally:
            if owns_conn:
                await self.pool.release(conn)
        return users_seen

    async def _capture_poll(self, conn, message_uuid, message) -> None:
        """Extract a Telegram poll into telegram_polls.

        Telethon shape: ``message.poll`` is a ``MessageMediaPoll`` carrying
        ``.poll`` (the question + options) and ``.results`` (vote counts).
        Quiz polls carry ``correct_answers`` in results.

        Telegram delivers poll *results* asynchronously after voting; full
        tallies are fetched on demand via ``GetPollResultsRequest``. We do the
        cheap read-from-message-payload here; the periodic monitor cron can
        re-call this with a fetched fresh poll.
        """
        try:
            poll_media = getattr(message, "poll", None)
            if poll_media is None:
                return
            poll = getattr(poll_media, "poll", None)
            results = getattr(poll_media, "results", None)
            if poll is None:
                return

            poll_id = str(getattr(poll, "id", ""))
            question_obj = getattr(poll, "question", None)
            # Telethon may return question as a TextWithEntities-like object;
            # extract .text or fall back to str().
            question_text = (
                getattr(question_obj, "text", None)
                if question_obj is not None else None
            ) or (str(question_obj) if question_obj is not None else None)

            options = []
            for ans in (getattr(poll, "answers", None) or []):
                a_text_obj = getattr(ans, "text", None)
                a_text = (
                    getattr(a_text_obj, "text", None)
                    if a_text_obj is not None else None
                ) or (str(a_text_obj) if a_text_obj is not None else None)
                a_data = getattr(ans, "option", None)
                # bytes → hex str so JSON encoder doesn't choke
                if isinstance(a_data, (bytes, bytearray)):
                    a_data = a_data.hex()
                options.append({"text": a_text, "data": a_data})

            vote_counts = []
            total_voters = 0
            quiz_correct_idx = None
            if results is not None:
                total_voters = int(getattr(results, "total_voters", 0) or 0)
                vote_results = getattr(results, "results", None) or []
                for idx, rr in enumerate(vote_results):
                    voters = int(getattr(rr, "voters", 0) or 0)
                    correct = bool(getattr(rr, "correct", False))
                    vote_counts.append({"option": idx, "voters": voters, "correct": correct})
                    if correct:
                        quiz_correct_idx = idx

            await conn.execute(
                """
                INSERT INTO telegram_polls (
                    message_id, poll_id, question, options,
                    total_voters, vote_counts,
                    is_closed, is_anonymous, allows_multiple, quiz_correct_idx, refreshed_at
                ) VALUES ($1, $2, $3, $4::jsonb, $5, $6::jsonb, $7, $8, $9, $10, NOW())
                ON CONFLICT (message_id) DO UPDATE SET
                    poll_id = EXCLUDED.poll_id,
                    question = EXCLUDED.question,
                    options = EXCLUDED.options,
                    total_voters = EXCLUDED.total_voters,
                    vote_counts = EXCLUDED.vote_counts,
                    is_closed = EXCLUDED.is_closed,
                    is_anonymous = EXCLUDED.is_anonymous,
                    allows_multiple = EXCLUDED.allows_multiple,
                    quiz_correct_idx = EXCLUDED.quiz_correct_idx,
                    refreshed_at = NOW()
                """,
                message_uuid,
                poll_id,
                question_text,
                _tg_jsonb(options),
                total_voters,
                _tg_jsonb(vote_counts),
                bool(getattr(poll, "closed", False)),
                bool(getattr(poll, "public_voters", False)) is False,  # is_anonymous = NOT public_voters
                bool(getattr(poll, "multiple_choice", False)),
                quiz_correct_idx,
            )
        except Exception as exc:
            logger.debug("_capture_poll failed: %s", exc)

    async def _collect_profile_photo(self, worker: "TelegramWorker", entity, chat_id: str, chat_name: str):
        cid = f"profile_{chat_id}"
        if self.is_known(cid):
            return
        try:
            photo = await self._bounded_telethon_download(
                worker.client.download_profile_photo, entity, bytes
            )
            if photo:
                await self.download_media({
                    "entity_id": chat_id,
                    "entity_name": chat_name,
                    "content_type": "profile_photo",
                    "content_id": cid,
                    "data": photo,
                    "extension": "jpg",
                    # source_url for the profile page — only well-defined for
                    # public entities (with a username). Private chats have no
                    # web-openable profile page, so leave None there.
                    "chat_username": getattr(entity, "username", None),
                }, worker=worker)
        except Exception as e:
            logger.debug("Profile photo download failed for %s: %s", chat_name, e)

    @staticmethod
    def _build_telegram_source_url(item: dict) -> str | None:
        """Deep-link URL that opens this media's originating message OR the
        entity's profile page. Populates media_items.source_url so downstream
        consumers can trace a stored file back to the exact source message.

        Callers with a fully-formed URL (e.g. stories, which use a different
        path than regular messages) can bypass this helper by setting
        ``item['source_url_override']``.

        Format rules for the default derivation:
          - profile_photo, chat_username set     -> https://t.me/<username>
          - profile_photo, positive numeric user -> tg://user?id=<uid>
                                                     (stable URI, not
                                                     web-openable)
          - profile_photo, otherwise             -> None
          - regular media, chat_username set     -> https://t.me/<username>/<msg_id>
          - regular media, supergroup / group    -> https://t.me/c/<chat_id>/<msg_id>
                                                     (member-openable)
          - regular media, positive user chat    -> tg://openmessage?user_id=X
                                                                      &message_id=Y
                                                     (stable URI mirror of
                                                     the whatsapp:// scheme
                                                     used for WA media —
                                                     preserves lineage
                                                     downstream even though
                                                     not web-openable)

        Callers must set ``item['chat_username']`` (may be None) and, for
        non-profile media, ``item['message_id']``. Both are cheap to add at
        the call sites where the message + chat entity are already in scope.
        """
        override = item.get("source_url_override")
        if override:
            return override
        chat_username = item.get("chat_username")
        chat_id = item.get("entity_id")
        # profile_photo and user_profile_photo both map to the entity page,
        # not a specific message. They share the /<username> shape.
        if item.get("content_type") in ("profile_photo", "user_profile_photo"):
            if chat_username:
                return f"https://t.me/{chat_username}"
            # No public URL for a private user's profile page. Fall back to
            # tg://user?id=<uid> — clients understand it, and it's a stable
            # identifier for downstream unifiedanalyzer joins even though
            # it isn't a web-openable link. Only emit when we have a
            # positive numeric user id (chat_ids that could be groups
            # aren't valid tg://user targets).
            try:
                raw = str(chat_id) if chat_id is not None else ""
            except Exception:
                raw = ""
            if raw.isdigit() and int(raw) > 0:
                return f"tg://user?id={raw}"
            return None
        message_id = item.get("message_id")
        if message_id is None:
            return None
        if chat_username:
            return f"https://t.me/{chat_username}/{message_id}"
        # Private/no-username fallback. Supergroup chat_ids look like
        # "-1001234567890"; the /c/ deep-link format wants just the numeric
        # portion after the -100. Regular groups have -<pos_int> and use the
        # positive value. Users (positive chat_ids) have no /c/ URL form —
        # we emit tg://openmessage?user_id=<uid>&message_id=<mid> instead,
        # mirroring the whatsapp:// URI scheme convention: not publicly
        # openable but preserves message lineage as a stable identifier.
        try:
            raw = str(chat_id)
        except Exception:
            return None
        if not raw or raw.startswith("+"):
            return None
        if raw.startswith("-100"):
            raw = raw[4:]
        elif raw.startswith("-"):
            raw = raw[1:]
        else:
            # Positive chat_id = private user DM. tg:// URI keeps the
            # (user_id, message_id) tuple identifiable downstream.
            if raw.isdigit():
                return f"tg://openmessage?user_id={raw}&message_id={message_id}"
            return None
        if not raw.isdigit():
            return None
        return f"https://t.me/c/{raw}/{message_id}"

    async def download_media(self, item: dict, worker: "TelegramWorker | None" = None) -> bool:
        cid = item["content_id"]
        if self.is_known(cid):
            return True

        filename = self.build_filename(
            item["entity_id"], item["entity_name"],
            item["content_type"], cid, extension=item.get("extension", "jpg")
        )

        try:
            if "data" in item:
                data = item["data"]
            else:
                client = worker.client if worker else self._primary_client
                data = await self._download_media_bytes(client, item)

            if not data:
                await self.send_to_dlq(item["entity_id"], cid, "empty media download")
                return False

            source_url = self._build_telegram_source_url(item)
            metadata = {
                "entity_id": item["entity_id"],
                "entity_name": item["entity_name"],
                "content_type": item["content_type"],
                "content_id": cid,
                "filename": filename,
                "source_url": source_url,
                "collected_at": datetime.now(timezone.utc).isoformat(),
                "raw": item.get("raw", {}),
                "rebuild_target_tables": ["media_items", "telegram_messages"],
            }
            artifact = write_atomic_artifact(
                source=self.SOURCE_NAME,
                artifact_id=f"{item['entity_id']}:{cid}",
                artifact_kind="media_blob",
                data=data,
                extension=item.get("extension", "jpg"),
                metadata=metadata,
                root=_vault_root(),
            )
            if not artifact.path:
                raise RuntimeError(f"vault artifact write failed: {artifact.error}")
            metadata["vault_artifact"] = {
                "ok": artifact.ok,
                "partial": artifact.partial,
                "path": artifact.relative_path,
                "blob_path": artifact.blob_relative_path,
                "sidecar_path": artifact.sidecar.relative_path if artifact.sidecar else None,
                "duplicate_blob": artifact.duplicate_blob,
                "error": artifact.error,
            }

            await self.insert_media_item(
                entity_id=item["entity_id"], entity_name=item["entity_name"],
                content_type=item["content_type"], content_id=cid,
                filename=filename, file_path=str(artifact.path),
                file_size=artifact.file_size, sha256=artifact.sha256, metadata=metadata,
                source_url=source_url,
                kind=item.get("kind"),
            )
            if artifact.partial:
                await self.send_to_dlq(
                    item["entity_id"],
                    cid,
                    f"vault artifact partial: {artifact.error}",
                )
                return False
            self._known_ids.add(cid)
            return True
        except Exception as e:
            if _is_flood_wait(e):
                raise
            error_text = _format_exception(e)
            logger.error("Download failed %s: %s", cid, error_text)
            await self.send_to_dlq(item["entity_id"], cid, error_text)
            return False

    async def _bounded_telethon_download(self, download, *args, **kwargs):
        """Serialize the network download itself, not the surrounding DB/vault work."""
        async with self._sem:
            return await download(*args, **kwargs)

    async def _download_media_bytes(self, client, item: dict):
        """Download Telegram media, refreshing expired file references once."""
        try:
            return await self._bounded_telethon_download(
                client.download_media, item["media"], bytes
            )
        except Exception as exc:
            if not _is_file_reference_expired(exc):
                raise
            refreshed_media = await self._refetch_message_media(client, item)
            if refreshed_media is None:
                raise
            logger.info(
                "Telegram media file reference refreshed for %s chat=%s msg=%s",
                item.get("content_id"),
                item.get("entity_id") or item.get("chat_id"),
                item.get("message_id"),
            )
            return await self._bounded_telethon_download(
                client.download_media, refreshed_media, bytes
            )

    async def _refetch_message_media(self, client, item: dict):
        chat_id = item.get("chat_id") or item.get("entity_id")
        message_id = item.get("message_id")
        if chat_id is None or message_id is None:
            logger.debug(
                "Telegram media file reference expired for %s but no chat/message ref is available",
                item.get("content_id"),
            )
            return None
        try:
            message = await client.get_messages(int(chat_id), ids=int(message_id))
        except Exception as exc:
            logger.warning(
                "Telegram media refresh failed for %s chat=%s msg=%s: %s",
                item.get("content_id"),
                chat_id,
                message_id,
                _format_exception(exc),
            )
            return None
        if isinstance(message, (list, tuple)):
            message = message[0] if message else None
        media = getattr(message, "media", None)
        if media is None:
            return None
        if hasattr(message, "to_dict"):
            try:
                item["raw"] = message.to_dict()
            except Exception:
                pass
        if item.get("content_type") == "photo" and getattr(media, "photo", None) is not None:
            return media.photo
        if getattr(media, "document", None) is not None:
            return media.document
        return media

    async def _handle_photo(self, worker: "TelegramWorker", message, chat_id: str,
                            chat_name: str, chat_username: str | None = None) -> bool:
        return await self.download_media({
            "entity_id": chat_id,
            "entity_name": chat_name,
            "content_type": "photo",
            "content_id": _telegram_message_content_id(chat_id, message.id),
            "media": message.media.photo,
            "raw": message.to_dict(),
            # Deep-link URL population (media_items.source_url) — see
            # _build_telegram_source_url. chat_username is None for private
            # chats; that falls back to https://t.me/c/<numeric>/<msg_id>.
            "chat_username": chat_username,
            "message_id": message.id,
        }, worker=worker)

    async def _handle_document(self, worker: "TelegramWorker", message, chat_id: str,
                               chat_name: str, mime: str,
                               chat_username: str | None = None) -> bool:
        """Classify + download a document attachment per Tier 3 spec.

        Returns True if the document was downloaded, False if it was skipped
        (executable/code/unknown type, or an animated sticker).
        """
        from telethon.tl.types import (
            DocumentAttributeFilename,
            DocumentAttributeSticker,
            DocumentAttributeAnimated,
            DocumentAttributeAudio,
            DocumentAttributeVideo,
        )
        from src.core.document_filter import classify_document

        doc = message.media.document
        attrs = getattr(doc, "attributes", []) or []
        filename = None
        is_sticker = is_animated = is_audio = is_video = False
        for a in attrs:
            if isinstance(a, DocumentAttributeFilename):
                filename = a.file_name
            elif isinstance(a, DocumentAttributeSticker):
                is_sticker = True
            elif isinstance(a, DocumentAttributeAnimated):
                is_animated = True
            elif isinstance(a, DocumentAttributeAudio):
                is_audio = True
            elif isinstance(a, DocumentAttributeVideo):
                is_video = True

        decision = classify_document(
            mime, filename,
            is_sticker=is_sticker, is_animated=is_animated,
            is_audio=is_audio, is_video=is_video,
        )
        if not decision.download and not self._download_all_media:
            logger.debug("Telegram doc skipped (%s): chat=%s msg=%s",
                         decision.reason, chat_name, message.id)
            return False

        # Extension: prefer the real filename, else derive from MIME.
        if filename and "." in filename:
            ext = filename.rsplit(".", 1)[-1].lower()[:12]
        else:
            ext = _ext_from_mime(mime) or (mime.split("/")[-1] if "/" in mime else "bin")

        return await self.download_media({
            "entity_id": chat_id,
            "entity_name": chat_name,
            "content_type": decision.content_type,
            "content_id": _telegram_message_content_id(chat_id, message.id),
            "media": message.media.document,
            "extension": ext,
            "raw": message.to_dict(),
            # Deep-link population — see _build_telegram_source_url.
            "chat_username": chat_username,
            "message_id": message.id,
        }, worker=worker)

    @staticmethod
    def _entity_from_peer(peer, umap: dict, cmap: dict):
        """Resolve a Telethon Peer to its entity using the users/chats maps that
        come back inside a stories response (avoids an extra get_entity call)."""
        if peer is None:
            return None
        uid = getattr(peer, "user_id", None)
        if uid is not None:
            return umap.get(uid)
        cid = getattr(peer, "channel_id", None)
        if cid is not None:
            return cmap.get(cid)
        chid = getattr(peer, "chat_id", None)
        if chid is not None:
            return cmap.get(chid)
        return None

    async def _download_story_items(self, worker, ent_id, ent_name, ent_username, story_items):
        """Download a peer's active story media into media_items (kind='story')."""
        for story in story_items or []:
            if self._stop.is_set():
                break
            story_id = getattr(story, "id", None)
            if not story_id:
                continue
            cid = f"story_{ent_id}_{story_id}"
            if self.is_known(cid):
                continue
            media = getattr(story, "media", None)
            if not media:
                continue
            is_video = hasattr(media, "video")
            story_url = f"https://t.me/{ent_username}/s/{story_id}" if ent_username else None
            try:
                await self.download_media({
                    "entity_id": str(ent_id),
                    "entity_name": ent_name,
                    "content_type": "story_video" if is_video else "story",
                    # Normalize ephemeral onto media_items.kind='story' (same
                    # convention as Instagram) so the dashboard surfaces it.
                    "kind": "story",
                    "content_id": cid,
                    "media": media,
                    "extension": "mp4" if is_video else "jpg",
                    "raw": story.to_dict(),
                    "source_url_override": story_url,
                }, worker=worker)
            except Exception as e:
                logger.debug("story download failed %s: %s", cid, e)

    async def _known_user_ids_for_stories(self, limit: int) -> list[str]:
        """A bounded, cheaply-sampled batch of discovered user ids to probe for
        PUBLIC stories (users we've come across but may not follow). TABLESAMPLE
        keeps it cheap on a large table; best-effort."""
        if not self.pool or limit <= 0:
            return []
        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT platform_user_id FROM telegram_users "
                    "TABLESAMPLE SYSTEM (2) "
                    "WHERE platform_user_id ~ '^[0-9]+$' LIMIT $1",
                    limit,
                )
            return [r["platform_user_id"] for r in rows]
        except Exception:
            return []

    async def _backfill_message_locations(self, batch: int = 500) -> int:
        """Tier 5: extract shared/live-location coordinates out of message
        metadata into telegram_message_locations (structured + queryable).

        Reads EXISTING metadata only (the raw geo was already stored) — never
        touches the hot message INSERT path. Bounded batch per cycle; the partial
        idx_tg_messages_geo makes "find geo messages not yet extracted" cheap.
        Covers MessageMediaGeo / GeoLive / Venue.
        """
        if not self.pool:
            return 0
        try:
            async with self.pool.acquire() as conn:
                res = await conn.execute(
                    """
                    INSERT INTO telegram_message_locations
                        (platform_message_id, chat_id, latitude, longitude,
                         is_live, venue_title, venue_address)
                    SELECT m.platform_message_id, m.chat_id,
                           (m.metadata->'media'->'geo'->>'lat')::double precision,
                           (m.metadata->'media'->'geo'->>'long')::double precision,
                           (m.metadata->'media'->>'_') = 'MessageMediaGeoLive',
                           m.metadata->'media'->>'title',
                           m.metadata->'media'->>'address'
                    FROM telegram_messages m
                    WHERE (m.metadata->'media'->'geo'->>'lat') IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM telegram_message_locations l
                          WHERE l.platform_message_id = m.platform_message_id)
                    -- ORDER BY the partial index key so the planner walks
                    -- idx_tg_messages_geo. Without it, it misestimated the
                    -- predicate as all 2.3M rows and seq-scanned (~98s), which
                    -- always hit the pool's 60s command_timeout: no location
                    -- was extracted after 2026-10-16. Now ~50ms.
                    ORDER BY m.collected_at DESC
                    LIMIT $1
                    ON CONFLICT (platform_message_id) DO NOTHING
                    """,
                    batch,
                )
            try:
                n = int(res.split()[-1])
            except (ValueError, IndexError):
                n = 0
            if n:
                logger.info("telegram: backfilled %d shared-location message(s)", n)
            return n
        except Exception as e:
            logger.warning("_backfill_message_locations failed: %s: %s", type(e).__name__, e)
            return 0

    async def _backfill_message_mentions(self, batch: int | None = None) -> dict:
        """Normalize historical Telegram mentions in bounded cursor batches."""
        if not self.pool:
            return {"scanned": 0, "mentions": 0, "has_more": False}
        limit = max(1, int(batch or self._mention_backfill_batch))
        service = "telegram_message_mentions_backfill"
        scanned = 0
        mentions = 0
        has_more = False
        last_id = None
        last_at = None
        try:
            async with self.pool.acquire() as conn:
                cursor = await conn.fetchrow(
                    """
                    INSERT INTO service_cursors
                        (service, last_processed_id, last_processed_at, status)
                    VALUES ($1, NULL, NULL, 'running')
                    ON CONFLICT (service) DO UPDATE SET status = 'running'
                    RETURNING last_processed_id, last_processed_at
                    """,
                    service,
                )
                last_id = cursor["last_processed_id"] if cursor else None
                last_at = cursor["last_processed_at"] if cursor else None
                rows = await conn.fetch(
                    """
                    SELECT
                        m.id,
                        m.platform_message_id,
                        m.text,
                        m.caption,
                        m.metadata,
                        m.collected_at,
                        COALESCE(c.platform_chat_id, split_part(m.platform_message_id, ':', 1)) AS platform_chat_id,
                        u.platform_user_id AS platform_sender_id
                    FROM telegram_messages m
                    LEFT JOIN telegram_chats c ON c.id = m.chat_id
                    LEFT JOIN telegram_users u ON u.id = m.sender_id
                    WHERE (
                            $1::timestamptz IS NULL
                            OR (m.collected_at, m.platform_message_id) >
                               ($1::timestamptz, COALESCE($2, ''))
                          )
                    ORDER BY m.collected_at ASC, m.platform_message_id ASC
                    LIMIT $3
                    """,
                    last_at,
                    last_id,
                    limit,
                    timeout=30,
                )
                scanned = len(rows)
                has_more = scanned >= limit
                for idx, row in enumerate(rows, start=1):
                    metadata = row["metadata"] or {}
                    if isinstance(metadata, str):
                        try:
                            metadata = json.loads(metadata)
                        except json.JSONDecodeError:
                            metadata = {}
                    message_id = str(row["platform_message_id"]).split(":")[-1]
                    try:
                        message_id_value = int(message_id)
                    except ValueError:
                        message_id_value = message_id
                    msg = SimpleNamespace(
                        id=message_id_value,
                        sender_id=row["platform_sender_id"],
                        message=row["text"],
                        caption=row["caption"],
                        entities=(metadata or {}).get("entities") or [],
                        caption_entities=(metadata or {}).get("caption_entities") or [],
                    )
                    mentions += await self._record_message_mentions(
                        conn,
                        msg,
                        row["id"],
                        chat_platform_id=str(row["platform_chat_id"] or ""),
                        sender_platform_id=row["platform_sender_id"],
                    )
                    last_id = row["platform_message_id"]
                    last_at = row["collected_at"]
                    if idx % 100 == 0:
                        await conn.execute(
                            """
                            UPDATE service_cursors
                            SET last_processed_id = $2,
                                last_processed_at = $3,
                                status = 'running'
                            WHERE service = $1
                            """,
                            service,
                            last_id,
                            last_at,
                        )
                await conn.execute(
                    """
                    UPDATE service_cursors
                    SET last_processed_id = $2,
                        last_processed_at = $3,
                        status = 'idle'
                    WHERE service = $1
                    """,
                    service,
                    last_id,
                    last_at,
                )
        except asyncio.CancelledError:
            try:
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE service_cursors
                        SET last_processed_id = COALESCE($2::text, last_processed_id),
                            last_processed_at = COALESCE($3::timestamptz, last_processed_at),
                            status = 'cancelled'
                        WHERE service = $1
                        """,
                        service,
                        last_id,
                        last_at,
                    )
            except Exception:
                pass
            raise
        except Exception as exc:
            logger.debug("_backfill_message_mentions failed: %s", exc)
            try:
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE service_cursors SET status = 'error' WHERE service = $1",
                        service,
                    )
            except Exception:
                pass
        if scanned or mentions:
            logger.info(
                "telegram mention backfill: scanned=%d mentions=%d has_more=%s",
                scanned, mentions, has_more,
            )
        return {"scanned": scanned, "mentions": mentions, "has_more": has_more}

    async def _mention_backfill_loop(self) -> None:
        if os.getenv("TELEGRAM_MENTION_BACKFILL_ENABLED", "true").lower() != "true":
            return
        logger.info(
            "telegram mention backfill loop started (batch=%d interval=%.0fs)",
            self._mention_backfill_batch,
            self._mention_backfill_interval,
        )
        while not self._stop.is_set():
            try:
                result = await self._backfill_message_mentions(self._mention_backfill_batch)
                sleep_for = self._mention_backfill_interval if result.get("has_more") else self._mention_backfill_interval * 5
            except Exception as exc:
                logger.debug("telegram mention backfill loop error: %s", exc)
                sleep_for = self._mention_backfill_interval * 5
            await asyncio.sleep(max(5.0, sleep_for))

    async def _scan_stories(self, worker: "TelegramWorker", targets: list[str]):
        try:
            from telethon.tl.functions.stories import GetPeerStoriesRequest
        except ImportError:
            return
        # GetAllStoriesRequest (the whole "tray") is newer — import defensively so
        # an older Telethon still runs the per-target path below.
        try:
            from telethon.tl.functions.stories import GetAllStoriesRequest
        except ImportError:
            GetAllStoriesRequest = None

        # 1) PRIMARY: the whole story tray for EACH account = every followed
        #    CONTACT's active stories. Telegram stories come from users you
        #    follow (the collector's `targets` are channels), so this is where
        #    the volume is. One call per account covers all its contacts.
        for w in (self._workers if GetAllStoriesRequest is not None else []):
            if self._stop.is_set():
                break
            if not self._worker_can_resolve(w):
                continue
            try:
                res = await w.client(GetAllStoriesRequest())
            except Exception as e:
                logger.debug("GetAllStories failed on w=%s: %s",
                             getattr(w, "worker_id", "?"), e)
                continue
            umap = {u.id: u for u in (getattr(res, "users", None) or [])}
            cmap = {c.id: c for c in (getattr(res, "chats", None) or [])}
            for ps in (getattr(res, "peer_stories", None) or []):
                ent = self._entity_from_peer(getattr(ps, "peer", None), umap, cmap)
                if ent is None:
                    continue
                ent_id = getattr(ent, "id", None)
                ent_name = (getattr(ent, "title", None) or getattr(ent, "username", None)
                            or getattr(ent, "first_name", None) or str(ent_id))
                ent_username = getattr(ent, "username", None)
                await self._download_story_items(
                    w, ent_id, ent_name, ent_username, getattr(ps, "stories", None) or [])

        # 2) SECONDARY: explicit configured targets + a sampled batch of
        #    discovered users — catches PUBLIC stories from users we've come
        #    across but don't follow. Cross-account resolved (owning account).
        extra = list(targets or [])
        extra += await self._known_user_ids_for_stories(
            int(os.getenv("TELEGRAM_STORY_USER_BATCH", "60")))
        seen: set[str] = set()
        for target in extra:
            if self._stop.is_set():
                break
            t = str(target)
            if not t or t in seen:
                continue
            seen.add(t)
            try:
                owner_w, entity = await self._resolve_entity_any_worker(worker, t)
            except EntityUnresolvable:
                continue
            except Exception:
                continue
            ent_id = getattr(entity, "id", None)
            ent_name = (getattr(entity, "title", None) or getattr(entity, "username", None)
                        or getattr(entity, "first_name", None) or str(ent_id))
            ent_username = getattr(entity, "username", None)
            try:
                result = await owner_w.client(GetPeerStoriesRequest(peer=entity))
                stories = getattr(result, "stories", None)
                if not stories:
                    continue
                await self._download_story_items(
                    owner_w, ent_id, ent_name, ent_username,
                    getattr(stories, "stories", None) or [])
            except Exception as e:
                logger.debug("Story fetch failed for %s: %s", ent_name, e)

    async def _poll_admin_logs(self, worker: "TelegramWorker", entity) -> int:
        """Persist Telegram admin-log events when this account has access."""
        if not self.pool or not self._admin_log_enabled:
            return 0
        client = worker.client
        chat_platform_id = str(getattr(entity, "id", ""))
        if not chat_platform_id:
            return 0

        async with self.pool.acquire() as conn:
            chat_uuid = await conn.fetchval(
                "SELECT id FROM telegram_chats WHERE platform_chat_id = $1",
                chat_platform_id,
            )
        if chat_uuid is None:
            return 0

        written = 0
        try:
            async for event in client.iter_admin_log(entity, limit=self._admin_log_limit):
                if self._stop.is_set():
                    break
                action = getattr(event, "action", None)
                action_type = type(action).__name__ if action is not None else type(event).__name__
                event_at = getattr(event, "date", None)
                actor_platform_id = getattr(event, "user_id", None)

                target_ids: list[int] = []
                for attr in ("user_id", "participant", "prev_participant", "new_participant"):
                    target_ids.extend(self._coerce_telegram_user_ids(_obj_get(action, attr)))
                admin_message = _obj_get(action, "message")
                target_ids.extend(self._coerce_telegram_user_ids(_obj_get(admin_message, "sender_id")))
                target_ids = list(dict.fromkeys(target_ids))
                target_platform_id = str(target_ids[0]) if target_ids else None

                message_platform_id = None
                admin_message_id = _obj_get(admin_message, "id")
                if admin_message_id is not None:
                    message_platform_id = f"{chat_platform_id}:{admin_message_id}"

                async with self.pool.acquire() as conn:
                    actor_uuid = await self._ensure_telegram_user_stub(conn, actor_platform_id)
                    target_uuid = await self._ensure_telegram_user_stub(conn, target_platform_id)
                    platform_event_id = str(
                        getattr(event, "id", None)
                        or f"{chat_platform_id}:{event_at}:{action_type}:{actor_platform_id}:{target_platform_id}"
                    )
                    await conn.execute(
                        """
                        INSERT INTO telegram_admin_events (
                            chat_id, platform_event_id, actor_user_id, target_user_id,
                            action_type, event_at, message_platform_id, metadata, collected_at
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, NOW())
                        ON CONFLICT (chat_id, platform_event_id) DO UPDATE SET
                            actor_user_id = COALESCE(EXCLUDED.actor_user_id, telegram_admin_events.actor_user_id),
                            target_user_id = COALESCE(EXCLUDED.target_user_id, telegram_admin_events.target_user_id),
                            action_type = EXCLUDED.action_type,
                            event_at = COALESCE(EXCLUDED.event_at, telegram_admin_events.event_at),
                            message_platform_id = COALESCE(EXCLUDED.message_platform_id, telegram_admin_events.message_platform_id),
                            metadata = EXCLUDED.metadata,
                            collected_at = NOW()
                        """,
                        chat_uuid,
                        platform_event_id,
                        actor_uuid,
                        target_uuid,
                        action_type,
                        event_at,
                        message_platform_id,
                        _tg_jsonb(_telethon_payload(event)),
                    )

                    role = None
                    joined_at = None
                    if "ParticipantJoin" in action_type or "ParticipantInvite" in action_type:
                        role = "member"
                        joined_at = event_at
                    elif "ParticipantLeave" in action_type:
                        role = "left"
                    elif "ParticipantToggleBan" in action_type:
                        new_participant = _obj_get(action, "new_participant")
                        participant_type = _obj_get(new_participant, "_") or type(new_participant).__name__
                        role = "banned" if "Banned" in participant_type else "member"
                    elif "ParticipantToggleAdmin" in action_type:
                        new_participant = _obj_get(action, "new_participant")
                        participant_type = _obj_get(new_participant, "_") or type(new_participant).__name__
                        role = "admin" if "Admin" in participant_type else "member"

                    if target_uuid is not None and role is not None:
                        await self._upsert_chat_member_observation(
                            conn,
                            chat_uuid,
                            target_uuid,
                            role=role,
                            joined_at=joined_at,
                            last_seen_at=event_at,
                        )
                written += 1
        except Exception as exc:
            if _is_flood_wait(exc):
                await self._handle_flood_wait(worker, exc)
            else:
                logger.debug(
                    "admin log unavailable for chat=%s account=%s: %s",
                    chat_platform_id,
                    getattr(worker.account, "name", "?"),
                    exc,
                )
        if written:
            logger.info(
                "telegram admin log: chat=%s account=%s events=%d",
                chat_platform_id,
                getattr(worker.account, "name", "?"),
                written,
            )
        return written

    @staticmethod
    def _parse_telegram_link_target(url: str) -> dict | None:
        try:
            parsed = urlparse(url)
        except Exception:
            return None
        host = (parsed.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host not in {"t.me", "telegram.me", "telegram.dog"}:
            return None
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if not parts:
            return None
        first = parts[0].strip()
        first_lower = first.lower()
        if first_lower == "joinchat" and len(parts) > 1:
            return {"kind": "invite", "invite_hash": parts[1].strip()}
        if first.startswith("+") and len(first) > 1:
            return {"kind": "invite", "invite_hash": first[1:].strip()}
        if first_lower == "s" and len(parts) > 1:
            username = _normalize_telegram_username(parts[1])
            return {"kind": "public", "username": username} if username else None
        if first_lower in {"c", "addstickers", "addlist", "share"}:
            return None
        username = _normalize_telegram_username(first)
        if username:
            return {"kind": "public", "username": username}
        return None

    async def _consume_join_budget(self) -> bool:
        now_ts = datetime.now(timezone.utc).timestamp()
        while self._join_timestamps and now_ts - self._join_timestamps[0] > 3600:
            self._join_timestamps.popleft()
        if len(self._join_timestamps) >= self._max_joins_per_hour:
            logger.warning(
                "telegram join budget exhausted: %d/%d joins in the last hour",
                len(self._join_timestamps),
                self._max_joins_per_hour,
            )
            return False
        if self._join_timestamps:
            wait_for = self._join_min_delay + random.uniform(0, self._join_jitter) - (now_ts - self._join_timestamps[-1])
            if wait_for > 0:
                await asyncio.sleep(wait_for)
        self._join_timestamps.append(datetime.now(timezone.utc).timestamp())
        return True

    @staticmethod
    def _is_auto_join_account(account) -> bool:
        return str(getattr(account, "name", "")).strip().lower() not in _LINK_JOIN_EXCLUDED_ACCOUNTS

    async def _record_invite_visit(
        self,
        *,
        source_link_id,
        url: str,
        parsed: dict | None,
        account_name: str | None,
        resolved_chat_uuid=None,
        joined_this_pass: bool = False,
        joined_at=None,
        left_at=None,
        members_collected: int = 0,
        messages_collected: int = 0,
        status: str,
        error: str | None = None,
    ) -> None:
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO telegram_invite_visits (
                        source_link_id, url, invite_hash, username, resolved_chat_id,
                        account_name, joined_this_pass, joined_at, left_at,
                        members_collected, messages_collected, status, error, collected_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, NOW())
                    """,
                    source_link_id,
                    url,
                    (parsed or {}).get("invite_hash"),
                    (parsed or {}).get("username"),
                    resolved_chat_uuid,
                    account_name,
                    joined_this_pass,
                    joined_at,
                    left_at,
                    members_collected,
                    messages_collected,
                    status,
                    (error or "")[:500] if error else None,
                )
        except Exception as exc:
            logger.debug("telegram invite visit audit insert failed: %s", exc)

    @staticmethod
    def _joined_chat_from_result(result):
        chats = getattr(result, "chats", None) or []
        if chats:
            return chats[0]
        chat = getattr(result, "chat", None)
        if chat is not None:
            return chat
        return None

    async def _is_member_of_chat(self, worker: "TelegramWorker", entity) -> bool:
        try:
            me = await worker.client.get_me()
            permissions = await worker.client.get_permissions(entity, me)
            return not bool(getattr(permissions, "left", False))
        except Exception:
            return False

    async def _scrape_joined_entity(
        self,
        worker: "TelegramWorker",
        entity,
        *,
        message_limit: int | None,
    ) -> tuple[object | None, int, int]:
        await self._upsert_chat(entity)
        chat_platform_id = str(getattr(entity, "id", ""))
        chat_name = (
            getattr(entity, "title", None)
            or getattr(entity, "username", None)
            or chat_platform_id
        )
        chat_username = getattr(entity, "username", None)
        async with self.pool.acquire() as conn:
            chat_uuid = await conn.fetchval(
                "SELECT id FROM telegram_chats WHERE platform_chat_id = $1",
                chat_platform_id,
            )

        members_collected = await self.collect_chat_members(
            getattr(entity, "id"), worker=worker
        )
        if self._admin_log_enabled:
            try:
                await self._poll_admin_logs(worker, entity)
            except Exception as exc:
                logger.debug("joined entity admin log pass failed: %s", exc)

        messages_collected = 0
        async for message in worker.client.iter_messages(entity, limit=message_limit):
            if self._stop.is_set():
                break
            sender_uuid = None
            if getattr(message, "sender_id", None):
                sender_uuid = await self._upsert_sender(worker, message.sender_id)
            await self._upsert_message(
                message, chat_platform_id, sender_uuid, worker=worker
            )
            try:
                await self._enqueue_forward_edges(message, chat_platform_id)
            except Exception:
                pass
            try:
                await self._download_any_message_media(
                    worker, message, chat_platform_id, chat_name, chat_username, historical=True
                )
            except Exception as exc:
                logger.debug("joined entity media download failed: %s", exc)
            messages_collected += 1
        return chat_uuid, members_collected, messages_collected

    async def _visit_telegram_link(self, worker: "TelegramWorker", row, parsed: dict) -> None:
        from telethon.tl.functions.messages import CheckChatInviteRequest

        url = row["url"]
        source_link_id = row["id"]
        account_name = getattr(worker.account, "name", None)
        entity = None
        resolved_chat_uuid = None
        members_collected = 0
        messages_collected = 0
        status = "failed"
        error = None
        joined_this_pass = False

        try:
            if parsed.get("kind") == "invite":
                invite_hash = parsed.get("invite_hash")
                try:
                    # Read-only probe: CheckChatInviteRequest reveals whether
                    # the account already holds this membership.
                    checked = await worker.client(CheckChatInviteRequest(invite_hash))
                    entity = self._joined_chat_from_result(checked)
                except Exception:
                    entity = None
                if entity is None:
                    if not await self._consume_join_budget():
                        status, error = "cooldown_deferred", "telegram join budget exhausted"
                        return
                    from telethon.tl.functions.messages import ImportChatInviteRequest
                    joined = await worker.client(ImportChatInviteRequest(invite_hash))
                    entity = self._joined_chat_from_result(joined)
                    joined_this_pass = entity is not None
            else:
                username = parsed.get("username")
                entity = await worker.client.get_entity(username)
                if type(entity).__name__ == "User":
                    await self._upsert_user_full(entity)
                    status = "user_profile"
                    return
                already_member = await self._is_member_of_chat(worker, entity)
                if not already_member:
                    if not await self._consume_join_budget():
                        status, error = "cooldown_deferred", "telegram join budget exhausted"
                        return
                    from telethon.tl.functions.channels import JoinChannelRequest
                    await worker.client(JoinChannelRequest(entity))
                    joined_this_pass = True

            if entity is None:
                status = "unresolved"
                return

            resolved_chat_uuid, members_collected, messages_collected = await self._scrape_joined_entity(
                worker,
                entity,
                message_limit=self._join_message_limit,
            )
            status = "completed"
        except asyncio.CancelledError:
            status = "cancelled" if self._stop.is_set() else "timeout"
            error = "telegram link visit timed out or was cancelled"
            raise
        except Exception as exc:
            if _is_flood_wait(exc):
                await self._handle_flood_wait(worker, exc)
                status = "flood_wait"
            else:
                error = f"{type(exc).__name__}: {exc}"
                logger.debug("telegram link visit failed for %s: %s", url, error)
        finally:
            # ``joined_this_pass`` is always False now: without membership
            # writes there is nothing to undo, so no LeaveChannelRequest.
            await self._record_invite_visit(
                source_link_id=source_link_id,
                url=url,
                parsed=parsed,
                account_name=account_name,
                resolved_chat_uuid=resolved_chat_uuid,
                joined_this_pass=joined_this_pass,
                members_collected=members_collected,
                messages_collected=messages_collected,
                status=status,
                error=error,
            )

    async def _process_join_queue(self) -> int:
        """Join/scrape/leave Telegram links discovered in message text."""
        if not self.pool or not self._group_join_enabled or self._join_links_max_per_cycle <= 0:
            return 0
        configured_workers = [
            w for w in self._workers
            if self._is_spider_allowed(w) and self._is_auto_join_account(w.account)
        ]
        workers = [
            w for w in configured_workers
            if self._worker_can_resolve(w)
        ]
        if not workers:
            if configured_workers:
                logger.info("telegram join queue skipped: allowed spider accounts are cooling down")
            elif self._spider_accounts:
                logger.info("telegram join queue skipped: no allowed spider workers connected")
            return 0

        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                WITH candidates AS (
                    SELECT id, url
                    FROM discovered_links
                    WHERE source = 'telegram'
                      AND domain IN ('t.me', 'telegram.me', 'telegram.dog')
                    ORDER BY discovered_at DESC
                    LIMIT $1
                )
                INSERT INTO link_approvals(source, source_link_id, target_url, account_name, state, approved_at, metadata)
                SELECT 'telegram', candidates.id, candidates.url, account_name, 'approved', now(),
                       '{"join_policy":"automatic"}'::jsonb
                FROM candidates CROSS JOIN unnest($2::text[]) AS account_name
                ON CONFLICT (source, source_link_id, account_name) DO NOTHING
                """,
                self._join_links_max_per_cycle * 4,
                [str(getattr(w.account, "name", "")) for w in workers],
            )
            await conn.execute(
                """UPDATE link_approvals SET state='approved', approved_at=now(), updated_at=now(),
                       metadata=metadata || '{"join_policy":"automatic"}'::jsonb
                   WHERE source='telegram' AND state='pending' AND expires_at > now()
                     AND account_name = ANY($1::text[])""",
                [str(getattr(w.account, "name", "")) for w in workers],
            )
            await conn.execute(
                """UPDATE link_approvals SET state='expired', completed_at=now(), updated_at=now()
                   WHERE source='telegram' AND state IN ('pending', 'approved') AND expires_at <= now()"""
            )
            rows = await conn.fetch(
                """
                SELECT dl.id, dl.url, approval.id AS approval_id, approval.account_name
                FROM link_approvals approval
                JOIN discovered_links dl ON dl.id = approval.source_link_id
                WHERE approval.source = 'telegram'
                  AND approval.state = 'approved'
                  AND approval.expires_at > now()
                  AND approval.account_name = ANY($2::text[])
                  AND NOT EXISTS (
                      SELECT 1
                      FROM telegram_invite_visits v
                      WHERE v.source_link_id = dl.id
                        AND v.collected_at > NOW() - INTERVAL '7 days'
                  )
                ORDER BY dl.discovered_at DESC
                LIMIT $1
                """,
                self._join_links_max_per_cycle * 4,
                [str(getattr(w.account, "name", "")) for w in workers],
            )
        processed = 0
        for row in rows:
            if self._stop.is_set() or processed >= self._join_links_max_per_cycle:
                break
            parsed = self._parse_telegram_link_target(row["url"])
            if parsed is None:
                await self._record_invite_visit(
                    source_link_id=row["id"],
                    url=row["url"],
                    parsed=None,
                    account_name=None,
                    status="skipped",
                    error="unsupported telegram link shape",
                )
                continue
            try:
                from src.core.spider_discovery_store import persist_discovery_target
                from src.core.spider_graph_store import shared_spider_enabled, bounded_limit

                if shared_spider_enabled("telegram"):
                    async with self.pool.acquire() as conn:
                        await persist_discovery_target(
                            conn,
                            "telegram",
                            str(row["id"]),
                            target_type="link",
                            discovery_type=(
                                "telegram_invite_link"
                                if parsed.get("kind") == "invite"
                                else "telegram_public_link"
                            ),
                            source_table="discovered_links",
                            source_record_id=str(row["id"]),
                            confidence=0.65,
                            priority=6,
                            source_metadata={
                                "kind": parsed.get("kind"),
                                "domain": urlparse(row["url"]).netloc.lower(),
                                "username": parsed.get("username"),
                            },
                            max_pending=bounded_limit(
                                "TELEGRAM_SHARED_SPIDER_MAX_PENDING", 500, maximum=5000
                            ),
                        )
            except Exception:
                logger.debug("telegram link discovery shadow write skipped", exc_info=True)
            worker = next(
                (w for w in workers if str(getattr(w.account, "name", "")) == row["account_name"]),
                None,
            )
            if worker is None:
                continue
            try:
                async with self.pool.acquire() as conn:
                    claimed = await conn.fetchval(
                        """UPDATE link_approvals SET state='joining', started_at=now(), updated_at=now()
                           WHERE id=$1 AND state='approved' RETURNING id""",
                        row["approval_id"],
                    )
                if claimed is None:
                    continue
                await asyncio.wait_for(
                    self._visit_telegram_link(worker, row, parsed),
                    timeout=self._join_link_timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "telegram link visit timed out after %.0fs: %s",
                    self._join_link_timeout,
                    row["url"],
                )
            except Exception as exc:
                logger.debug("telegram link visit task failed for %s: %s", row["url"], exc)
            finally:
                async with self.pool.acquire() as conn:
                    visit = await conn.fetchrow(
                        """SELECT status, error FROM telegram_invite_visits
                           WHERE source_link_id=$1 AND account_name=$2
                           ORDER BY collected_at DESC LIMIT 1""",
                        row["id"], str(getattr(worker.account, "name", "")),
                    )
                    status = str((visit or {}).get("status") or "failed")
                    state = {
                        "completed": "collection_active",
                        "flood_wait": "cooldown_deferred",
                        "cooldown_deferred": "cooldown_deferred",
                    }.get(status, "failed")
                    await conn.execute(
                        """UPDATE link_approvals SET state=$2, completed_at=now(), updated_at=now(), last_error=$3
                           WHERE id=$1""",
                        row["approval_id"], state, (visit or {}).get("error"),
                    )
                processed += 1
        if processed:
            logger.info("telegram join queue processed %d link(s)", processed)
        return processed

    @staticmethod
    def _coerce_telegram_user_ids(value) -> list[int]:
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            values = value
        else:
            values = [value]
        out: list[int] = []
        for item in values:
            user_id = (
                getattr(item, "user_id", None)
                or getattr(item, "id", None)
                or item
            )
            try:
                out.append(int(user_id))
            except (TypeError, ValueError):
                continue
        return out

    async def _ensure_telegram_user_stub(self, conn, platform_user_id) -> str | None:
        if platform_user_id is None:
            return None
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO telegram_users (platform_user_id, updated_at)
                VALUES ($1, NOW())
                ON CONFLICT (platform_user_id) DO NOTHING
                RETURNING id
                """,
                str(platform_user_id),
            )
            if row is not None:
                return row["id"]
            return await conn.fetchval(
                "SELECT id FROM telegram_users WHERE platform_user_id = $1",
                str(platform_user_id),
            )
        except Exception as exc:
            logger.debug("telegram user stub upsert failed for %s: %s", platform_user_id, exc)
            return None

    @staticmethod
    def _entity_text_slice(text: str, entity) -> str:
        try:
            offset = int(_obj_get(entity, "offset", 0) or 0)
            length = int(_obj_get(entity, "length", 0) or 0)
        except (TypeError, ValueError):
            return ""
        if offset < 0 or length <= 0:
            return ""
        return text[offset:offset + length]

    def _extract_message_mentions(self, message) -> list[dict]:
        """Extract Telegram mention targets from entities, text, and captions."""
        text = _message_text_for_mentions(message)
        mentions: list[dict] = []
        seen: set[tuple[str, str, int, int]] = set()

        def add_mention(
            *,
            username=None,
            user_id=None,
            source: str,
            offset_start=None,
            length=None,
            raw_text=None,
        ) -> None:
            username_norm = _normalize_telegram_username(username)
            user_id_str = str(user_id) if user_id is not None else None
            if username_norm is None and user_id_str is None:
                return
            try:
                offset_val = int(offset_start) if offset_start is not None else -1
            except (TypeError, ValueError):
                offset_val = -1
            try:
                length_val = int(length) if length is not None else -1
            except (TypeError, ValueError):
                length_val = -1
            key = (user_id_str or "", username_norm or "", offset_val, length_val)
            if key in seen:
                return
            seen.add(key)
            mentions.append({
                "username": username_norm,
                "user_id": user_id_str,
                "source": source,
                "offset_start": None if offset_val < 0 else offset_val,
                "length": None if length_val < 0 else length_val,
                "raw_text": raw_text,
            })

        entity_sources = (
            ("entities", str(getattr(message, "message", None) or "")),
            ("caption_entities", str(getattr(message, "caption", None) or "")),
        )
        for attr, entity_text in entity_sources:
            for ent in (getattr(message, attr, None) or []):
                ent_name = _obj_get(ent, "_") or type(ent).__name__
                offset = _obj_get(ent, "offset")
                length = _obj_get(ent, "length")
                raw_text = self._entity_text_slice(entity_text, ent)
                if ent_name == "MessageEntityMention":
                    add_mention(
                        username=raw_text,
                        source=f"{attr}:entity_mention",
                        offset_start=offset,
                        length=length,
                        raw_text=raw_text,
                    )
                elif ent_name in {"MessageEntityMentionName", "InputMessageEntityMentionName"}:
                    add_mention(
                        user_id=_obj_get(ent, "user_id"),
                        source=f"{attr}:entity_mention_name",
                        offset_start=offset,
                        length=length,
                        raw_text=raw_text,
                    )
                elif ent_name == "MessageEntityTextUrl":
                    linked = self._parse_telegram_link_target(str(_obj_get(ent, "url", "") or ""))
                    if linked and linked.get("username"):
                        add_mention(
                            username=linked["username"],
                            source=f"{attr}:entity_text_url",
                            offset_start=offset,
                            length=length,
                            raw_text=raw_text,
                        )

        for match in _TELEGRAM_USERNAME_RE.finditer(text):
            add_mention(
                username=match.group("username"),
                source="regex_at_username",
                offset_start=match.start(),
                length=match.end() - match.start(),
                raw_text=match.group(0),
            )

        for match in _TELEGRAM_LINK_USERNAME_RE.finditer(text):
            add_mention(
                username=match.group("username"),
                source="regex_tme_username",
                offset_start=match.start(),
                length=match.end() - match.start(),
                raw_text=match.group(0),
            )

        return mentions

    async def _record_message_mentions(
        self,
        conn,
        message,
        message_uuid,
        *,
        chat_platform_id: str,
        sender_platform_id=None,
    ) -> int:
        if message_uuid is None:
            return 0
        try:
            mentions = self._extract_message_mentions(message)
            if not mentions:
                return 0

            sender_key = str(sender_platform_id) if sender_platform_id else str(chat_platform_id)
            edge_targets: set[str] = set()
            written = 0
            from src.core.spider_graph_store import shared_spider_enabled, bounded_limit
            shared_enabled = shared_spider_enabled("telegram")
            shared_limit = bounded_limit(
                "TELEGRAM_SHARED_DISCOVERY_MAX_PER_MESSAGE", 20, maximum=50
            ) if shared_enabled else 0
            shared_count = 0
            for mention in mentions:
                mentioned_user_uuid = None
                target_key = mention.get("user_id") or mention.get("username")
                if not target_key:
                    continue

                if mention.get("user_id"):
                    mentioned_user_uuid = await self._ensure_telegram_user_stub(
                        conn, mention["user_id"]
                    )
                if mention.get("username"):
                    await conn.execute(
                        """
                        INSERT INTO telegram_spider_queue
                            (platform_chat_id, title, source, priority, status, collected_at)
                        VALUES ($1, $2, 'mention', 6, 'pending', NOW())
                        ON CONFLICT (platform_chat_id) DO NOTHING
                        """,
                        mention["username"],
                        None,
                    )
                if shared_enabled and shared_count < shared_limit:
                    try:
                        from src.core.spider_discovery_store import persist_discovery_target
                        await persist_discovery_target(
                            conn,
                            "telegram",
                            str(mention.get("user_id") or mention.get("username")),
                            target_type="member",
                            discovery_type="telegram_message_mention",
                            source_table="telegram_messages",
                            source_record_id=str(message_uuid),
                            confidence=0.7,
                            priority=6,
                            source_metadata={
                                "chat_id": str(chat_platform_id),
                                "message_id": getattr(message, "id", None),
                                "mention_source": mention.get("source"),
                                "username": mention.get("username"),
                            },
                            max_pending=bounded_limit(
                                "TELEGRAM_SHARED_SPIDER_MAX_PENDING", 500, maximum=5000
                            ),
                        )
                        shared_count += 1
                    except Exception:
                        logger.debug(
                            "telegram mention discovery shadow write skipped",
                            exc_info=True,
                        )

                await conn.execute(
                    """
                    INSERT INTO telegram_message_mentions (
                        message_id, mentioned_user_id, mention_username,
                        mention_source, offset_start, length, raw_text, refreshed_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                    ON CONFLICT DO NOTHING
                    """,
                    message_uuid,
                    mentioned_user_uuid,
                    mention.get("username"),
                    mention.get("source"),
                    mention.get("offset_start"),
                    mention.get("length"),
                    mention.get("raw_text"),
                )

                social_uid = mention.get("user_id") or mention.get("username")
                if social_uid:
                    await conn.execute(
                        """
                        INSERT INTO social_users (
                            platform, uid, platform_user_id, username,
                            contexts, metadata, first_seen, last_seen, times_seen
                        ) VALUES (
                            'telegram', $1, $2, $3,
                            ARRAY['mentioned'], $4::jsonb, NOW(), NOW(), 1
                        )
                        ON CONFLICT (platform, uid) DO UPDATE SET
                            platform_user_id = COALESCE(
                                social_users.platform_user_id,
                                EXCLUDED.platform_user_id
                            ),
                            username = COALESCE(social_users.username, EXCLUDED.username),
                            contexts = (
                                SELECT ARRAY(
                                    SELECT DISTINCT v
                                    FROM unnest(social_users.contexts || EXCLUDED.contexts) AS v
                                )
                            ),
                            metadata = COALESCE(social_users.metadata, '{}'::jsonb)
                                       || EXCLUDED.metadata,
                            last_seen = NOW(),
                            times_seen = social_users.times_seen + 1
                        """,
                        social_uid,
                        mention.get("user_id"),
                        mention.get("username"),
                        _tg_jsonb({
                            "context": "telegram_message_mention",
                            "chat_id": str(chat_platform_id),
                            "message_id": getattr(message, "id", None),
                            "mention_source": mention.get("source"),
                        }),
                    )

                if sender_key and target_key and sender_key != target_key:
                    edge_targets.add(str(target_key))
                written += 1

            for target_key in edge_targets:
                await conn.execute(
                    """
                    INSERT INTO graph_edges (
                        source, source_user, target_user, edge_type,
                        weight, first_seen_at, last_seen_at
                    ) VALUES ('telegram', $1, $2, 'mentions', 1, NOW(), NOW())
                    ON CONFLICT (source, source_user, target_user, edge_type)
                    DO UPDATE SET
                        weight = graph_edges.weight + 1,
                        last_seen_at = NOW()
                    """,
                    sender_key,
                    target_key,
                )

            return written
        except Exception as exc:
            logger.debug("_record_message_mentions failed: %s", exc)
            return 0

    async def _upsert_chat_member_observation(
        self,
        conn,
        chat_uuid,
        user_uuid,
        *,
        role: str = "member",
        joined_at=None,
        last_seen_at=None,
    ) -> None:
        if chat_uuid is None or user_uuid is None:
            return
        await conn.execute(
            """
            INSERT INTO telegram_chat_members
                (chat_id, user_id, role, joined_at, last_seen_at, refreshed_at)
            VALUES ($1, $2, $3, $4, COALESCE($5, NOW()), NOW())
            ON CONFLICT (chat_id, user_id) DO UPDATE SET
                role = CASE
                    WHEN COALESCE(EXCLUDED.last_seen_at, NOW())
                       < COALESCE(telegram_chat_members.last_seen_at, '-infinity'::timestamptz)
                        THEN telegram_chat_members.role
                    WHEN EXCLUDED.role = 'member'
                     AND telegram_chat_members.role IN ('creator', 'admin')
                        THEN telegram_chat_members.role
                    ELSE EXCLUDED.role
                END,
                joined_at = COALESCE(telegram_chat_members.joined_at, EXCLUDED.joined_at),
                last_seen_at = GREATEST(
                    COALESCE(telegram_chat_members.last_seen_at, '-infinity'::timestamptz),
                    COALESCE(EXCLUDED.last_seen_at, NOW())
                ),
                refreshed_at = NOW()
            """,
            chat_uuid,
            user_uuid,
            role,
            joined_at,
            last_seen_at,
        )

    def _message_membership_event_specs(self, action, sender_id) -> list[tuple[str, int, int | None]]:
        """Return normalized join/leave events represented by one service action."""
        action_name = type(action).__name__
        sender_ids = self._coerce_telegram_user_ids(sender_id)
        member_ids = self._coerce_telegram_user_ids(getattr(action, "users", None))
        member_ids.extend(self._coerce_telegram_user_ids(getattr(action, "user_id", None)))

        if action_name == "MessageActionChatAddUser":
            event_type = "join"
            targets = member_ids
            actors = sender_ids or self._coerce_telegram_user_ids(getattr(action, "inviter_id", None))
        elif action_name == "MessageActionChatDeleteUser":
            event_type = "leave"
            targets = member_ids
            actors = sender_ids or self._coerce_telegram_user_ids(getattr(action, "from_id", None))
        elif action_name in {
            "MessageActionChatJoinedByLink",
            "MessageActionChatJoinedByRequest",
        }:
            event_type = "join"
            targets = sender_ids
            actors = (
                self._coerce_telegram_user_ids(getattr(action, "inviter_id", None))
                or self._coerce_telegram_user_ids(getattr(action, "from_id", None))
            )
        elif action_name == "MessageActionChatCreate":
            event_type = "join"
            targets = sender_ids
            actors = []
        else:
            return []

        actor_id = actors[0] if actors else None
        return [(event_type, user_id, actor_id) for user_id in dict.fromkeys(targets)]

    async def _record_message_membership_signals(
        self,
        conn,
        message,
        chat_uuid,
        sender_uuid,
        *,
        message_uuid=None,
        platform_chat_id: str | None = None,
        platform_message_id: str | None = None,
    ) -> None:
        """Normalize weak member evidence from messages and service actions."""
        if chat_uuid is None:
            return
        try:
            message_at = getattr(message, "date", None)
            sender_id = getattr(message, "sender_id", None)
            if sender_uuid is None and sender_id is not None:
                sender_uuid = await self._ensure_telegram_user_stub(conn, sender_id)
            if sender_uuid is not None:
                await self._upsert_chat_member_observation(
                    conn,
                    chat_uuid,
                    sender_uuid,
                    role="member",
                    last_seen_at=message_at,
                )

            action = getattr(message, "action", None)
            if action is None:
                return

            action_name = type(action).__name__
            member_ids: list[int] = []
            left_ids: list[int] = []
            member_ids.extend(self._coerce_telegram_user_ids(getattr(action, "users", None)))
            member_ids.extend(self._coerce_telegram_user_ids(getattr(action, "user_id", None)))

            if action_name == "MessageActionChatDeleteUser":
                left_ids.extend(member_ids)
                member_ids = []
            elif action_name in {
                "MessageActionChatJoinedByLink",
                "MessageActionChatJoinedByRequest",
            }:
                member_ids.extend(self._coerce_telegram_user_ids(sender_id))
            elif action_name == "MessageActionChatCreate":
                member_ids.extend(self._coerce_telegram_user_ids(sender_id))

            actor_ids = self._coerce_telegram_user_ids(getattr(action, "inviter_id", None))
            actor_ids.extend(self._coerce_telegram_user_ids(getattr(action, "from_id", None)))

            for user_id in dict.fromkeys(member_ids):
                user_uuid = await self._ensure_telegram_user_stub(conn, user_id)
                await self._upsert_chat_member_observation(
                    conn,
                    chat_uuid,
                    user_uuid,
                    role="member",
                    joined_at=message_at,
                    last_seen_at=message_at,
                )
            for user_id in dict.fromkeys(actor_ids):
                user_uuid = await self._ensure_telegram_user_stub(conn, user_id)
                await self._upsert_chat_member_observation(
                    conn,
                    chat_uuid,
                    user_uuid,
                    role="member",
                    last_seen_at=message_at,
                )
            for user_id in dict.fromkeys(left_ids):
                user_uuid = await self._ensure_telegram_user_stub(conn, user_id)
                await self._upsert_chat_member_observation(
                    conn,
                    chat_uuid,
                    user_uuid,
                    role="left",
                    last_seen_at=message_at,
                )

            if message_uuid is not None and platform_message_id:
                action_payload = _tg_jsonb({
                    "service_action": action_name,
                    "message_sender_platform_id": str(sender_id) if sender_id is not None else None,
                })
                for event_type, user_id, actor_platform_id in self._message_membership_event_specs(
                    action, sender_id
                ):
                    user_uuid = await self._ensure_telegram_user_stub(conn, user_id)
                    if user_uuid is None:
                        continue
                    if actor_platform_id is None:
                        actor_uuid = None
                    elif actor_platform_id == sender_id and sender_uuid is not None:
                        actor_uuid = sender_uuid
                    else:
                        actor_uuid = await self._ensure_telegram_user_stub(conn, actor_platform_id)
                    await conn.execute(
                        """
                        INSERT INTO telegram_join_leave_events (
                            chat_id, message_id, platform_chat_id, platform_message_id,
                            user_id, actor_user_id, event_type, action_type, event_at, metadata
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
                        ON CONFLICT (message_id, user_id, event_type) DO UPDATE SET
                            actor_user_id = COALESCE(EXCLUDED.actor_user_id, telegram_join_leave_events.actor_user_id),
                            action_type = EXCLUDED.action_type,
                            event_at = COALESCE(EXCLUDED.event_at, telegram_join_leave_events.event_at),
                            metadata = telegram_join_leave_events.metadata || EXCLUDED.metadata,
                            collected_at = NOW()
                        """,
                        chat_uuid,
                        message_uuid,
                        platform_chat_id,
                        platform_message_id,
                        user_uuid,
                        actor_uuid,
                        event_type,
                        action_name,
                        message_at,
                        action_payload,
                    )
        except Exception as exc:
            logger.debug("_record_message_membership_signals failed: %s", exc)

    async def _upsert_user_full(self, user):
        """Upsert with full Telethon user attributes (bot/verified/premium/etc).

        Also detects field-level changes vs the previous DB row and writes them
        to telegram_user_changes (UserChangeTracker). This is non-fatal — if
        change-tracking fails, the upsert still proceeds.
        """
        try:
            new_row = {
                "username": getattr(user, "username", None),
                "first_name": getattr(user, "first_name", None),
                "last_name": getattr(user, "last_name", None),
                "phone": getattr(user, "phone", None),
                "bio": getattr(user, "bio", None) or getattr(user, "about", None),
                "is_bot": getattr(user, "bot", None),  # SYNC #40
            }
            async with self.pool.acquire() as conn:
                # Read current row BEFORE upserting so diff is honest.
                current = await conn.fetchrow(
                    "SELECT username, first_name, last_name, phone, bio "
                    "FROM telegram_users WHERE platform_user_id = $1",
                    str(user.id),
                )
                # Detect-and-log changes (best effort — never break ingestion).
                if self._user_change_tracker is not None and current is not None:
                    try:
                        await self._user_change_tracker.detect_and_log(
                            table="telegram_user_changes",
                            pk_col="user_id",
                            pk_val=int(user.id),
                            current_row=dict(current),
                            new_row=new_row,
                            fields=("username", "first_name", "last_name", "phone", "bio"),
                        )
                    except Exception as exc:
                        logger.debug("user_change_tracker.detect_and_log failed: %s", exc)
                # Upsert full row.
                await conn.execute("""
                    INSERT INTO telegram_users (
                        platform_user_id, username, first_name, last_name, phone, bio, is_bot, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                    ON CONFLICT (platform_user_id) DO UPDATE SET
                        username = COALESCE(EXCLUDED.username, telegram_users.username),
                        first_name = COALESCE(EXCLUDED.first_name, telegram_users.first_name),
                        last_name = COALESCE(EXCLUDED.last_name, telegram_users.last_name),
                        phone = COALESCE(EXCLUDED.phone, telegram_users.phone),
                        bio = COALESCE(EXCLUDED.bio, telegram_users.bio),
                        is_bot = COALESCE(EXCLUDED.is_bot, telegram_users.is_bot),
                        updated_at = NOW()
                """,
                str(user.id),
                new_row["username"],
                new_row["first_name"],
                new_row["last_name"],
                new_row["phone"],
                new_row["bio"],
                new_row["is_bot"],
                )
            self._archive_raw_payload(
                artifact_id=f"users/{user.id}",
                payload=_telethon_payload(user),
                target_tables=["telegram_users"],
                metadata={
                    "platform_user_id": str(user.id),
                    "username": getattr(user, "username", None),
                    "ingest_path": self.INGEST_PATH,
                    "raw_payload_kind": "user_profile",
                },
            )
        except Exception as exc:
            logger.debug("_upsert_user_full failed for %s: %s", getattr(user, "id", "?"), exc)

    def _detect_message_type(self, message) -> str:
        """Return message_type string — ported from realtime_worker."""
        return _parse_detect_message_type(message)

    def _extract_file_info(self, message) -> tuple:
        """Return (file_unique_id, None, ext) — ported from realtime_worker.

        file_unique_id derives from the Telethon-native object ID
        (photo.id or document.id), which is stable + unique across
        Telegram. Returns (None, None, None) if the message has no
        downloadable media.
        """
        return _parse_extract_file_info(message)

    # ==================================================================
    # Cleanup
    # ==================================================================

    async def cleanup(self):
        self._stop.set()
        self._realtime_running = False
        await self._flush_account_pool_state()
        try:
            await self._hub_notifier.stop()
        except Exception:
            pass
        try:
            await self._bot_pool.stop_health_monitor()
        except Exception:
            pass
        if self._mention_backfill_task is not None:
            self._mention_backfill_task.cancel()
            try:
                await self._mention_backfill_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._mention_backfill_task = None
        if self._priority_backfill_task is not None:
            self._priority_backfill_task.cancel()
            try:
                await self._priority_backfill_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._priority_backfill_task = None
        if self._hot_reload_task is not None:
            self._hot_reload_task.cancel()
            try:
                await self._hot_reload_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._hot_reload_task = None
        pending_leave_tasks = tuple(self._discussion_leave_tasks)
        for task in pending_leave_tasks:
            task.cancel()
        if pending_leave_tasks:
            await asyncio.gather(*pending_leave_tasks, return_exceptions=True)
        self._discussion_leave_tasks.clear()
        self._discussion_leave_visit_ids.clear()
        for w in self._workers:
            await w.disconnect()
        self._workers = []
        self._primary_client = None
