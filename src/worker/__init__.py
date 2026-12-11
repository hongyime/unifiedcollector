import asyncio
import collections
from collections.abc import Awaitable
import html
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from typing import Any

from src.collectors import get_collector
from src.core.collection_priority import proximity_priority_score_sql
from src.core.drive_check import check_drive, wait_for_drive
from src.core.dlq_consumer import DeferredError
from src.core.priority_hints import refresh_collector_priority_hints
from src.core.proximity import ensure_account_proximity_cache, refresh_account_proximity_cache
from src.core.vault import VAULT_ROOT, assert_media_write_allowed, historical_media_storage_gate
from src.core.source_controls import automatic_cooldown_seconds
from src.core.source_states import clear_automatic_source_state, record_provider_block
from src.db.connection import get_pool, close_pool

logger = logging.getLogger(__name__)


def _format_exception(exc: BaseException) -> str:
    detail = str(exc).strip()
    name = exc.__class__.__name__
    return f"{name}: {detail}" if detail else name


async def _await_cleanup(awaitable: Awaitable[Any]) -> Any:
    """Finish releasing a pooled lock connection even if its caller is cancelled."""
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class _FatalSpinLogWatcher(logging.Handler):
    """Self-healing trigger for unrecoverable in-process error FLOODS.

    Some wedges never crash, hang, or register as zero-progress, so the watchdog's
    other self-heal triggers miss them — most notably the Telethon MTProto desync
    ("Too many messages had to be ignored consecutively"), where the broken state
    lives in the session/process and a soft collector relaunch can't clear it.
    Also covers SQLite "database is locked" OS-level locks.

    Telethon can also emit recoverable "wrong session ID" warnings during
    reconnect/session churn while collection continues to make progress. Those
    warnings are deliberately excluded from the fatal restart counter.

    Attached to the root logger; when a known-fatal pattern floods past a rate
    threshold it hard-exits (os._exit 42) so Docker's restart:unless-stopped
    restarts the container with a clean slate. Gated by COLLECTOR_SELF_HEAL_RESTART.
    """

    FATAL_PATTERNS = (
        "too many messages had to be ignored consecutively",
        "server sent a very new message",   # telethon message-id desync
        "database is locked",               # sqlite OS-level lock
    )
    RECOVERABLE_PATTERNS = (
        "server replied with a wrong session id",
        "server closed the connection: 0 bytes read",
    )
    PATTERNS = FATAL_PATTERNS

    def __init__(self, sources: list[str] | None = None):
        super().__init__(level=logging.WARNING)
        self._window = float(os.getenv("COLLECTOR_SELFHEAL_LOG_WINDOW", "120"))
        self._threshold = int(os.getenv("COLLECTOR_SELFHEAL_LOG_THRESHOLD", "25"))
        self._persist_timeout = float(os.getenv("COLLECTOR_SELFHEAL_PERSIST_TIMEOUT", "3"))
        names = [str(s).strip().lower() for s in (sources or []) if str(s).strip()]
        self._source_hint = names[0] if len(names) == 1 else None
        self._hits: "collections.deque[float]" = collections.deque()
        self._lock = threading.Lock()

    def _infer_source(self, record: logging.LogRecord, msg: str) -> str:
        if self._source_hint:
            return self._source_hint
        logger_name = str(getattr(record, "name", "") or "").lower()
        if "telethon" in logger_name or "mtproto" in msg or "telegram" in msg:
            return "telegram"
        return "worker"

    def _persist_self_heal_event(self, source: str, reason: str, count: int) -> None:
        dsn = os.getenv("DATABASE_URL", "").strip()
        if not dsn:
            return
        metadata = json.dumps({
            "hit_count": count,
            "window_seconds": self._window,
            "threshold": self._threshold,
            "exit_code": 42,
            "trigger": "fatal_log_flood",
        })

        async def _write() -> None:
            import asyncpg
            conn = await asyncpg.connect(dsn, command_timeout=max(1, self._persist_timeout))
            try:
                await conn.execute(
                    """
                    INSERT INTO source_health
                      (source, status, last_error, crash_count, updated_at)
                    VALUES ($1, 'degraded', $2, 1, NOW())
                    ON CONFLICT (source) DO UPDATE
                    SET status='degraded',
                        last_error=$2,
                        crash_count=COALESCE(source_health.crash_count, 0) + 1,
                        updated_at=NOW()
                    """,
                    source,
                    reason[:2000],
                )
                try:
                    await conn.execute(
                        """
                        INSERT INTO collector_operational_events
                          (source, event_type, severity, summary, metadata)
                        VALUES ($1, 'self_heal_restart', 'warning', $2, $3::jsonb)
                        """,
                        source,
                        reason[:2000],
                        metadata,
                    )
                except Exception:
                    pass
            finally:
                await conn.close()

        def _runner() -> None:
            try:
                asyncio.run(_write())
            except Exception:
                pass

        thread = threading.Thread(target=_runner, name="selfheal-event-writer", daemon=True)
        thread.start()
        thread.join(timeout=self._persist_timeout)

    def _notify_self_heal(self, source: str, reason: str, count: int) -> None:
        token = os.getenv("NOTIFY_TELEGRAM_BOT_TOKEN", "").strip() or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            return
        try:
            import urllib.request
            payload = {
                "chat_id": chat_id,
                "text": (
                    f"🔄 <b>Collector self-heal restart</b>\n"
                    f"Source: <b>{html.escape(source)}</b>\n"
                    f"Reason: <code>{html.escape(reason[:500])}</code>\n"
                    f"Seen {count} fatal log events in {int(self._window)}s; exiting so Docker restarts it cleanly."
                ),
                "parse_mode": "HTML",
            }
            thread_id = os.getenv("NOTIFY_TELEGRAM_THREAD_ID", "").strip() or os.getenv("TELEGRAM_THREAD_ID", "").strip()
            if thread_id:
                payload["message_thread_id"] = thread_id
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=5)
        except Exception:
            pass

    def emit(self, record):
        if os.getenv("COLLECTOR_SELF_HEAL_RESTART", "true").lower() != "true":
            return
        try:
            msg = record.getMessage().lower()
        except Exception:
            return
        if any(p in msg for p in self.RECOVERABLE_PATTERNS):
            return
        if not any(p in msg for p in self.FATAL_PATTERNS):
            return
        now = time.monotonic()
        with self._lock:
            self._hits.append(now)
            while self._hits and now - self._hits[0] > self._window:
                self._hits.popleft()
            count = len(self._hits)
        if count >= self._threshold:
            source = self._infer_source(record, msg)
            reason = (
                f"{source}: fatal log pattern flooded "
                f"({count} hits in {self._window:.0f}s): {record.getMessage()[:500]}"
            )
            # "selfheal" logger name avoids re-matching our own message here.
            logging.getLogger("selfheal").critical(
                "SELF-HEAL: fatal log pattern flooded (%d hits in %.0fs) — exiting "
                "for clean container restart", count, self._window,
            )
            self._persist_self_heal_event(source, reason, count)
            self._notify_self_heal(source, reason, count)
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(42)


class _RecoverableTelethonWarningFilter(logging.Filter):
    """Drop known-noisy Telethon warnings that are recoverable by design."""

    RECOVERABLE_PATTERNS = _FatalSpinLogWatcher.RECOVERABLE_PATTERNS

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage().lower()
        except Exception:
            return True
        return not any(p in msg for p in self.RECOVERABLE_PATTERNS)


def _install_recoverable_telethon_warning_filter() -> bool:
    if os.getenv("COLLECTOR_SUPPRESS_RECOVERABLE_TELETHON_WARNINGS", "true").lower() != "true":
        return False
    installed = False
    for logger_name in (
        "telethon.network.mtprotosender",
        "telethon.network.connection.connection",
    ):
        target = logging.getLogger(logger_name)
        if any(isinstance(f, _RecoverableTelethonWarningFilter) for f in target.filters):
            continue
        target.addFilter(_RecoverableTelethonWarningFilter())
        installed = True
    return installed


class WorkerService:
    """Runs collectors as supervised background tasks with watchdog restart."""

    # Realtime / push sources collect from a broker or live socket, NOT from a
    # DB target list. They MUST run even with zero collection_targets -- otherwise
    # the run loop's `if not targets: continue` skips collector.run() forever, the
    # broker consumer never starts, and pushed events are dropped (this was the
    # whatsapp empty-tables bug). They are also exempt from zero-progress
    # escalation: a realtime source with no messages arriving is legitimately
    # idle, not wedged.
    REALTIME_SOURCES = frozenset({"whatsapp", "beeper", "telegram"})
    # These scrapers share public egress and must not overlap platform requests.
    SOURCE_MUTEX_GROUPS = {
        "search": "search_engine",
        "exposure": "search_engine",
        "lemon8": "shared_social",
        "tiktok": "shared_social",
        "instagram": "shared_social",
    }
    # Search and Exposure issue long provider calls under this shared session
    # lock. Queueing at PostgreSQL preserves their one-at-a-time limit while
    # preventing a polling collector from repeatedly reacquiring ahead of an
    # existing waiter.
    FAIR_SOURCE_MUTEX_GROUPS = frozenset({"search_engine"})
    FAIR_SOURCE_MUTEX_WAIT_TIMEOUT_SECONDS = 900

    def __init__(self):
        self.pool = None
        self._stop = asyncio.Event()
        self._tasks: dict[str, asyncio.Task] = {}
        self._crash_counts: dict[str, int] = {}
        self._started_at: float = 0
        self.watchdog_interval = 30
        self.max_restarts = 5
        self._dlq = None
        # AUTO-HEAL: per-source liveness heartbeat. _heartbeat[source] is the
        # monotonic time of the last observed progress (cycle start/finish). The
        # watchdog cancels+relaunches any task whose heartbeat is older than
        # hang_timeout even though the task is NOT done() -- this is the ONLY thing
        # that recovers a HUNG collector (frozen inside collector.run with no
        # exception). Crash-restart already handled the exception case; this closes
        # the silent-hang gap that froze tiktok/youtube/whatsapp.
        self._heartbeat: dict[str, float] = {}
        # Last collector.progress_count the watchdog observed per source. Used to
        # treat IN-FLIGHT progress as liveness: a collector.run() that legitimately
        # runs longer than hang_timeout (e.g. lemon8 fetching 50 note-details +
        # media serially) still advances progress_count, so it is NOT hung. Without
        # this the heartbeat (only beat before/after run()) goes stale mid-cycle
        # and the watchdog kills a productive collector.
        self._hang_progress_seen: dict[str, int] = {}
        # Last progress_count for which we wrote a source_health success heartbeat.
        # Lets the watchdog mark a source healthy on observed progress, not just on
        # full-cycle completion (covers slow/realtime collectors).
        self._last_success_progress: dict[str, int] = {}
        # A hung cycle is one that hasn't beat in this many seconds. Generous default
        # (collectors with big subprocess downloads can legitimately run minutes);
        # override per-deployment via COLLECTOR_HANG_TIMEOUT_SECONDS.
        self.hang_timeout = float(os.getenv("COLLECTOR_HANG_TIMEOUT_SECONDS", "1800"))
        # ZERO-PROGRESS AUTO-HEAL (the third failure mode). A cycle can finish
        # cleanly and quickly yet persist NOTHING because the wedge is in the
        # DB/session layer (write stall, SQLite lock, exhausted pool). Heartbeat
        # stays fresh (so hang-detection never fires) and no exception is raised
        # (so crash-restart never fires) -- the source loops finish->relaunch
        # forever producing zero output, invisible to both other paths. We track
        # a per-source streak of cycles that HAD targets but did not advance the
        # collector's media_items progress counter. At the soft limit we relaunch
        # with a FRESH collector (clears wedged pool/session handles); at the hard
        # limit we mark the source dead (alertable).
        self._collectors: dict[str, object] = {}
        self._progress_baseline: dict[str, int] = {}
        self._zero_progress_streak: dict[str, int] = {}
        self.zero_progress_limit = int(os.getenv("COLLECTOR_ZERO_PROGRESS_LIMIT", "5"))
        self.zero_progress_hard_limit = int(os.getenv("COLLECTOR_ZERO_PROGRESS_HARD_LIMIT", "12"))
        self._auth_paused: dict[str, bool] = {}
        self._auth_pause_since: dict[str, float] = {}
        self._provider_failures: dict[str, int] = {}
        self.auth_retry_interval = float(os.getenv("COLLECTOR_AUTH_RETRY_INTERVAL_SECONDS", "1800"))
        # Hang kills use a separate counter so repeated hang-and-recover cycles
        # do not consume the crash budget. Reset to 0 on a successful cycle.
        # Only permanently kills a source that hangs every single cycle with no
        # successful completion in between.
        self._hang_counts: dict[str, int] = {}
        self.max_hang_cycles = int(os.getenv("COLLECTOR_MAX_HANG_CYCLES", "10"))
        self._tg_bot_token = os.getenv("NOTIFY_TELEGRAM_BOT_TOKEN", "")
        self._tg_chat_id = os.getenv("NOTIFY_TELEGRAM_CHAT_ID", "")
        self._tg_thread_id = os.getenv("NOTIFY_TELEGRAM_THREAD_ID", "")
        self._last_net_notify: float = 0  # dedup network-down alerts (5 min cooldown)
        self._last_health_report_failure_log_at: float | None = None
        self._health_report_failure_count: int = 0

    async def start(self, sources: list[str]):
        logger.info("Worker service starting with sources: %s", sources)
        self._started_at = time.monotonic()

        if not sources:
            logger.warning("worker: no enabled sources; parking idle until stopped")
            self._install_signal_handlers()
            await self._stop.wait()
            logger.info("Worker service stopped")
            return

        # Self-heal trigger for in-process error floods (e.g. Telethon MTProto
        # desync) that don't crash/hang/zero-progress. Attached to root so it
        # sees telethon's own logger too.
        try:
            logging.getLogger().addHandler(_FatalSpinLogWatcher(sources))
            logger.info("worker: fatal-spin log watcher installed (self-heal on error flood)")
        except Exception:
            logger.warning("worker: could not install fatal-spin log watcher", exc_info=True)
        try:
            if _install_recoverable_telethon_warning_filter():
                logger.info("worker: recoverable Telethon warning filter installed")
        except Exception:
            logger.warning("worker: could not install recoverable Telethon warning filter", exc_info=True)

        # Silence asyncio's "Future exception was never retrieved" for known-
        # noise reconnect-churn errors. Telethon spawns internal tasks whose
        # exceptions bubble to asyncio's default handler when the task is
        # discarded — for connection_lost / ConnectionResetError variants that
        # the recoverable-warning filter already covers, log at DEBUG instead
        # of ERROR. Preserves upstream handler for everything else.
        try:
            _loop = asyncio.get_running_loop()
            _prior_handler = _loop.get_exception_handler()

            def _suppress_reconnect_noise(loop, context):
                exc = context.get("exception")
                msg = str(context.get("message") or "")
                exc_msg = str(exc) if exc else ""
                if "Future exception was never retrieved" in msg or "connection_lost() call" in exc_msg:
                    logger.debug(
                        "asyncio suppressed reconnect noise: %s", exc_msg or msg,
                    )
                    return
                if _prior_handler is not None:
                    _prior_handler(loop, context)
                else:
                    loop.default_exception_handler(context)

            _loop.set_exception_handler(_suppress_reconnect_noise)
            logger.info("worker: asyncio reconnect-noise filter installed")
        except Exception:
            logger.warning(
                "worker: could not install asyncio reconnect-noise filter",
                exc_info=True,
            )

        if not check_drive():
            logger.warning("Drive not available, waiting...")
            ok = await asyncio.get_event_loop().run_in_executor(
                None, wait_for_drive,
            )
            if not ok:
                logger.error("Drive never appeared, exiting")
                return

        # Wait for DB (may not be ready on cold boot).
        db_poll = 5.0
        while not self._stop.is_set():
            try:
                self.pool = await get_pool()
                await self._init_db()
                break
            except Exception as e:
                logger.warning("worker: DB not ready — retrying in %.0fs: %s", db_poll, e)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=db_poll)
                    return
                except asyncio.TimeoutError:
                    pass
                db_poll = min(db_poll * 1.5, 60.0)

        # File-based per-source config (Option A: files authoritative). Reads
        # config/sources/<source>.targets + <source>.env and syncs them into the DB /
        # process env BEFORE any collector launches, so an operator edits a text file
        # + `docker restart` and the new targets/tunables take effect. No-op for any
        # source without a config file. Never fatal -- a bad file logs + is skipped.
        try:
            from src.core.source_config import sync_source_configs
            await sync_source_configs(self.pool, sources=sources)
        except Exception:
            logger.warning("source_config sync failed (non-fatal)", exc_info=True)

        # Wait for internet before launching collectors. On cold boot or
        # network outage this blocks patiently instead of spamming errors.
        await self._wait_for_internet("startup")

        self._install_signal_handlers()

        await self._notify_telegram(
            f"🟢 <b>UnifiedCollector ONLINE</b>\n"
            f"Sources: {', '.join(sources)}"
        )

        for i, source in enumerate(sources):
            self._launch(source, startup_delay=self._source_startup_delay(i))

        watchdog = asyncio.create_task(self._watchdog_loop())
        reporter = asyncio.create_task(self._health_reporter())

        # P3-4: start the DLQ consumer (previously dead code — dlq_consumer.py
        # existed but was never instantiated, so dead_letter_queue grew forever
        # with no retries). A generic handler re-enqueues the failed entity as a
        # pending collection_target so the normal worker loop re-attempts it.
        dlq_task = None
        if os.getenv("DLQ_CONSUMER_ENABLED", "true").lower() == "true":
            try:
                from src.core.dlq_consumer import DLQConsumer
                self._dlq = DLQConsumer(
                    self.pool,
                    max_retries=10,
                    scan_interval_seconds=120.0,
                    batch_size=max(1, int(os.getenv("DLQ_CONSUMER_BATCH_SIZE", "16"))),
                    base_backoff_seconds=max(1.0, float(os.getenv("DLQ_CONSUMER_BASE_BACKOFF_SECONDS", "30"))),
                    max_backoff_seconds=max(1.0, float(os.getenv("DLQ_CONSUMER_MAX_BACKOFF_SECONDS", "3600"))),
                )
                for source in sources:
                    self._dlq.register(source, self._make_dlq_handler(source))
                dlq_task = asyncio.create_task(self._dlq.run_forever())
                logger.info("DLQ consumer started for sources: %s", sources)
            except Exception:
                logger.warning("DLQ consumer failed to start", exc_info=True)
        else:
            logger.info("DLQ consumer disabled via DLQ_CONSUMER_ENABLED=false")

        await self._stop.wait()

        watchdog.cancel()
        reporter.cancel()
        if self._dlq is not None:
            self._dlq.stop()
        if dlq_task is not None:
            dlq_task.cancel()
        for t in self._tasks.values():
            t.cancel()
        all_tasks = [watchdog, reporter, *self._tasks.values()]
        if dlq_task is not None:
            all_tasks.append(dlq_task)
        await asyncio.gather(*all_tasks, return_exceptions=True)

        await self._report_health("stopped")
        await close_pool()
        logger.info("Worker service stopped")

    async def _init_db(self):
        # P0-1/P0-2: ledger-backed runner applies schemas/ + migrations/.
        from src.db.migrate import apply_all_with_retry
        from src.core.maintenance import run_collector_maintenance
        await apply_all_with_retry(self.pool)
        await run_collector_maintenance(self.pool)

    _NETWORK_ERRORS = (
        ConnectionError, ConnectionRefusedError, ConnectionResetError,
        OSError, TimeoutError, asyncio.TimeoutError,
    )

    @staticmethod
    def _is_network_error(exc: Exception) -> bool:
        """Return True if *exc* looks like an internet-connectivity failure."""
        if isinstance(exc, WorkerService._NETWORK_ERRORS):
            return True
        name = type(exc).__name__
        if name in ("ConnectError", "ReadTimeout", "PoolTimeout",
                     "NetworkError", "ClientConnectorError"):
            return True
        msg = str(exc).lower()
        return any(kw in msg for kw in (
            "connect", "unreachable", "name resolution",
            "no route", "network is down", "temporary failure",
            "getaddrinfo", "errno 11001", "dns",
        ))

    async def _check_internet(self) -> bool:
        """Quick non-blocking internet probe via a thread."""
        import urllib.request, concurrent.futures
        def _probe():
            try:
                r = urllib.request.urlopen(
                    "http://connectivitycheck.gstatic.com/generate_204", timeout=15
                )
                return r.status == 204 or r.status == 200
            except Exception:
                return False
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            try:
                return await asyncio.wait_for(
                    loop.run_in_executor(pool, _probe), timeout=20.0
                )
            except (asyncio.TimeoutError, Exception):
                return False

    async def _wait_for_internet(self, context: str = "startup"):
        """Block until internet is reachable, polling with backoff. Logs once on loss, once on recovery."""
        if await self._check_internet():
            logger.info("worker: internet available (%s)", context)
            return
        logger.warning("worker: no internet (%s) — waiting patiently...", context)
        poll = 10.0
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=poll)
                return
            except asyncio.TimeoutError:
                pass
            if await self._check_internet():
                logger.info("worker: internet restored (%s)", context)
                return
            poll = min(poll * 1.5, 120.0)

    _AUTH_ERROR_CLASS_NAMES = frozenset({
        "AuthKeyError", "AuthKeyUnregisteredError", "SessionRevokedError",
        "UserDeactivatedError", "UserDeactivatedBanError",
        "TwoFactorAuthRequiredException", "LoginRequiredException",
        "RefreshError",
    })

    @staticmethod
    def _is_auth_error(exc: Exception) -> bool:
        """Return True if *exc* looks like an authentication/session failure."""
        cls_name = type(exc).__name__
        if cls_name in WorkerService._AUTH_ERROR_CLASS_NAMES:
            return True
        for klass in type(exc).__mro__:
            if klass.__name__ in WorkerService._AUTH_ERROR_CLASS_NAMES:
                return True
        if cls_name == "BeeperAPIError":
            msg = str(exc).lower()
            if any(kw in msg for kw in ("401", "403", "unauthorized", "token")):
                return True
        if cls_name == "HTTPStatusError":
            response = getattr(exc, "response", None)
            if response is not None and getattr(response, "status_code", 0) == 401:
                return True
        if isinstance(exc, RuntimeError):
            msg = str(exc).lower()
            if "not authorized" in msg and "session" in msg:
                return True
        msg = str(exc).lower()
        auth_keywords = (
            "login_required", "challenge_required", "session revoked",
            "auth key unregistered", "user deactivated",
            "invalid_grant", "token has been expired or revoked",
            "session not authorized",
        )
        return any(kw in msg for kw in auth_keywords)

    async def _notify_telegram(self, message: str):
        """Best-effort Telegram bot notification."""
        if not self._tg_bot_token or not self._tg_chat_id:
            return
        import urllib.request, json as _json, concurrent.futures
        def _send():
            try:
                params = {
                    "chat_id": self._tg_chat_id,
                    "text": message,
                    "parse_mode": "HTML",
                }
                if self._tg_thread_id:
                    params["message_thread_id"] = self._tg_thread_id
                data = _json.dumps(params).encode("utf-8")
                url = f"https://api.telegram.org/bot{self._tg_bot_token}/sendMessage"
                req = urllib.request.Request(url, data, headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=15)
            except Exception:
                pass
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            try:
                await asyncio.wait_for(loop.run_in_executor(pool, _send), timeout=20.0)
            except Exception:
                pass

    async def _mark_source_auth_paused(self, source: str, error: str):
        self._auth_paused[source] = True
        self._auth_pause_since.setdefault(source, time.monotonic())
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO source_health "
                    "  (source, status, last_error, crash_count, updated_at) "
                    "VALUES ($1, 'auth_paused', $2, $3, NOW()) "
                    "ON CONFLICT (source) DO UPDATE "
                    "SET status='auth_paused', last_error=$2, updated_at=NOW()",
                    source, error[:2000], self._crash_counts.get(source, 0),
                )
        except Exception:
            logger.warning("Failed to persist auth-pause for %s", source, exc_info=True)
        await self._notify_telegram(
            f"🔑 <b>AUTH FAILURE: {source}</b>\n"
            f"Credentials/session broken — source paused.\n"
            f"Retrying every {int(self.auth_retry_interval)}s.\n"
            f"<code>{error[:300]}</code>"
        )

    async def _clear_auth_pause(self, source: str):
        if not self._auth_paused.get(source):
            return
        self._auth_paused[source] = False
        self._auth_pause_since.pop(source, None)
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE source_health SET status='running', "
                    "  last_error=NULL, updated_at=NOW() "
                    "WHERE source=$1 AND status='auth_paused'",
                    source,
                )
            logger.info("AUTH RECOVERED: %s credentials working again", source)
        except Exception:
            logger.warning("Failed to clear auth-pause for %s", source, exc_info=True)
        await self._notify_telegram(
            f"✅ <b>AUTH RECOVERED: {source}</b>\n"
            f"Credentials working again — collection resumed."
        )

    async def _mark_source_healthy(self, source: str, verified: bool = True, content: bool = False, **kwargs) -> bool:
        """Heartbeat a successful cycle into source_health.

        Without this, last_success_at was NEVER written (only auth-pause/dead/
        clear-auth touched the table), so the health monitor saw every source as
        "no run in <forever>" and fired false alarms. This also auto-clears a
        stale 'dead' status when a previously-dead source starts working again
        (e.g. lemon8 after the hang fix).

        Bounded acquire: an unbounded wait here stalls the watchdog loop
        itself under pool pressure (telegram realtime bursts), freezing
        source_health until the pool drains. Returns False on timeout so
        callers can retry next tick instead of wedging.
        """
        conn = None
        try:
            conn = await asyncio.wait_for(self.pool.acquire(), timeout=30)
            await conn.execute(
                "INSERT INTO source_health "
                "  (source, status, last_error, last_success_at, last_checked_at, last_content_at, "
                "   freshness_state, blocker, crash_count, updated_at) "
                "VALUES ($1, $2, NULL, CASE WHEN $3 THEN NOW() ELSE NULL END, "
                " CASE WHEN $3 THEN NOW() ELSE NULL END, CASE WHEN $4 THEN NOW() ELSE NULL END, "
                " CASE WHEN $3 THEN 'checked' ELSE 'unknown' END, NULL, 0, NOW()) "
                "ON CONFLICT (source) DO UPDATE "
                "SET status=CASE WHEN $3 THEN 'running' ELSE source_health.status END, "
                "    last_error=CASE WHEN $3 THEN NULL ELSE source_health.last_error END, "
                "    last_success_at=CASE WHEN $3 THEN NOW() ELSE source_health.last_success_at END, "
                "    last_checked_at=CASE WHEN $3 THEN NOW() ELSE source_health.last_checked_at END, "
                "    last_content_at=CASE WHEN $4 THEN NOW() ELSE source_health.last_content_at END, "
                "    freshness_state=CASE WHEN $3 THEN 'checked' ELSE source_health.freshness_state END, "
                "    blocker=CASE WHEN $3 THEN NULL ELSE source_health.blocker END, "
                "    crash_count=CASE WHEN $3 THEN 0 ELSE source_health.crash_count END, updated_at=NOW()",
                source, "running" if verified else "idle", verified, content,
            )
            return True
        except Exception:
            logger.debug("Failed to heartbeat source_health for %s", source, exc_info=True)
            return False
        finally:
            if conn is not None:
                try:
                    await asyncio.shield(self.pool.release(conn))
                except Exception:
                    logger.debug("source_health heartbeat release failed", exc_info=True)

    async def _mark_source_degraded(self, source: str, error: str) -> None:
        """Persist an actionable failed-check state without stopping the worker."""
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO source_health (source, status, last_error, freshness_state, blocker, updated_at) "
                    "VALUES ($1, 'degraded', $2, 'degraded', $2, NOW()) "
                    "ON CONFLICT (source) DO UPDATE SET status='degraded', last_error=$2, "
                    "freshness_state='degraded', blocker=$2, updated_at=NOW()",
                    source, error[:2000],
                )
        except Exception:
            logger.debug("Failed to mark source degraded for %s", source, exc_info=True)

    async def _manual_pause_reason(self, source: str) -> str | None:
        """A PAUSED/disabled row is an operator decision, never an automatic cooldown."""
        try:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT state, enabled, stop_reason FROM source_controls WHERE source_name=$1", source,
                )
        except Exception:
            return None
        if row and (row["state"] == "PAUSED" or not row["enabled"]):
            return str(row["stop_reason"] or "operator pause")
        return None

    async def _record_provider_block(self, source: str, exc: Exception) -> int | None:
        failures = self._provider_failures[source] = self._provider_failures.get(source, 0) + 1
        delay = await record_provider_block(self.pool, source, exc, failures=failures)
        if delay is None:
            self._provider_failures.pop(source, None)
        return delay

    def _install_signal_handlers(self):
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._handle_signal)
            except NotImplementedError:
                signal.signal(sig, lambda *_: self._handle_signal())

    def _make_dlq_handler(self, source: str):
        """P3-4: build a generic DLQ retry handler for a source.

        The handler re-enqueues the failed entity as a pending collection_target
        so the normal worker loop re-attempts it on its next pass. Raising
        propagates to the consumer's retry/backoff logic.
        """
        async def _handler(row: dict) -> None:
            entity = row.get("entity_id") or row.get("content_id")
            if not entity:
                from src.core.dlq_consumer import PermanentError
                raise PermanentError("DLQ row has no entity_id/content_id")
            if source == "telegram" and await self._retry_telegram_media_dlq(row):
                return
            if source == "whatsapp" and await self._retry_whatsapp_media_dlq(row):
                return
            if source == "threads":
                from src.core.dlq_consumer import PermanentError
                content_id = str(row.get("content_id") or "")
                if content_id.startswith("raw:"):
                    raise PermanentError("terminal historical raw archive has no replay input")
                # Requeue only a normal Threads media revisit after proving its
                # destination is writable; raw payloads are not replay inputs.
                assert_media_write_allowed(VAULT_ROOT / "media" / "threads" / ".dlq_write_check")
            await asyncio.wait_for(
                self._requeue_dlq_target(source, str(entity)),
                timeout=float(os.getenv("DLQ_TARGET_REQUEUE_TIMEOUT_SECONDS", "20")),
            )
        return _handler

    async def _retry_telegram_media_dlq(self, row: dict) -> bool:
        """Retry an exact Telegram media message from a DLQ row when possible.

        Telegram media DLQ rows use content_id ``<chat_id>_<message_id>``. A
        plain chat requeue is too coarse for realtime-only rows because the chat
        can remain live while the exact failed media is never revisited. Retry the
        precise message first; returning normally lets DLQConsumer delete the row.
        """
        content_id = str(row.get("content_id") or "")
        entity_id = str(row.get("entity_id") or "")
        match = re.fullmatch(r"(?P<chat>-?\d+)_(?P<message>\d+)", content_id)
        if not match:
            return False
        chat_id = entity_id or match.group("chat")
        message_id = int(match.group("message"))
        if str(row.get("error_message") or "").startswith("historical media storage paused:"):
            storage = historical_media_storage_gate()
            if not storage.allowed:
                raise DeferredError(f"historical media storage paused: {storage.reason}")
        collector = self._collectors.get("telegram")
        if collector is None or not hasattr(collector, "download_message_media"):
            return False
        chat_ref = chat_id
        if self.pool is not None:
            try:
                async with self.pool.acquire() as conn:
                    username = await conn.fetchval(
                        "SELECT username FROM telegram_chats WHERE platform_chat_id=$1",
                        chat_id,
                    )
                if username:
                    chat_ref = f"@{str(username).lstrip('@')}"
            except Exception:  # noqa: BLE001 - numeric fallback remains valid for cached peers.
                logger.debug("telegram DLQ chat lookup failed for %s", chat_id, exc_info=True)
        timeout = float(os.getenv("TELEGRAM_DLQ_MEDIA_RETRY_TIMEOUT_SECONDS", "120"))
        workers = list(getattr(collector, "_workers", []) or [])
        if not workers:
            # The DLQ starts with the worker service, while Telegram may still
            # be in its deliberate session-bootstrap settle window.
            raise DeferredError("telegram workers are not ready", delay_seconds=60)
        scheduler = getattr(collector, "_history_scheduler", None)
        if scheduler:
            workers_with_capacity = []
            for worker in workers:
                state = scheduler.snapshot(worker.account.name)
                active_claims = int(state.get("active_claims") or 0)
                claim_budget = max(1, int(state.get("claim_budget") or 1))
                if active_claims < claim_budget:
                    workers_with_capacity.append(worker)
            if workers_with_capacity:
                workers = workers_with_capacity
            else:
                # Keep one bounded retry lane below the adaptive history
                # budget; defer only when every account is fully occupied.
                raise DeferredError("telegram history claims are active", delay_seconds=300)
        last_error: BaseException | None = None
        for worker in workers:
            try:
                download_kwargs = {"worker": worker, "chat_id": chat_id}
                if chat_ref != chat_id:
                    download_kwargs["fetch_entity"] = chat_ref
                ok = await asyncio.wait_for(
                    collector.download_message_media(
                        message_id,
                        **download_kwargs,
                    ),
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001 - worker ownership varies.
                last_error = exc
                continue
            if ok:
                logger.info(
                    "telegram DLQ media retry succeeded: chat=%s message=%s content_id=%s",
                    chat_id,
                    message_id,
                    content_id,
                )
                return True
        raise RuntimeError(
            f"telegram exact media retry returned no media for chat={chat_id} "
            f"message={message_id}: {last_error or 'all workers returned empty'}"
        )

    async def _retry_whatsapp_media_dlq(self, row: dict) -> bool:
        """Retry a deferred WhatsApp history item from its durable message metadata."""
        content_id = str(row.get("content_id") or "")
        if not content_id.startswith("wa_"):
            return False
        collector = self._collectors.get("whatsapp")
        if collector is None or not hasattr(collector, "_handle_message_event"):
            return False
        async with self.pool.acquire() as conn:
            metadata = await conn.fetchval(
                "SELECT metadata FROM whatsapp_messages WHERE platform_message_id=$1",
                content_id[3:],
            )
        if not isinstance(metadata, dict):
            return False
        event = dict(metadata)
        if event.get("_history_sync"):
            storage = historical_media_storage_gate()
            if not storage.allowed:
                raise DeferredError(f"historical media storage paused: {storage.reason}")
        await collector._handle_message_event(event, [], retry_media=True)
        return True

    async def _requeue_dlq_target(self, source: str, entity: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO collection_targets (source, target_id, status, priority) "
                "VALUES ($1, $2, 'pending', 1) "
                "ON CONFLICT (source, target_id) DO UPDATE "
                "SET status='pending' "
                "WHERE collection_targets.status IN ('error', 'completed', 'active')",
                source, entity,
            )

    def _handle_signal(self):
        logger.info("Shutdown signal received")
        self._stop.set()

    def _launch(self, source: str, startup_delay: float = 0.0):
        if source in self._tasks and not self._tasks[source].done():
            return
        self._crash_counts.setdefault(source, 0)
        task = asyncio.create_task(self._run_source(source, startup_delay=startup_delay), name=f"worker-{source}")
        self._tasks[source] = task
        self._ever_launched = True
        logger.info("Launched worker for %s", source)


    def _source_startup_delay(self, index: int) -> float:
        """Per-source cold-start stagger to spread first-cycle memory peaks.

        Combines an operator-configurable base delay (``COLLECTOR_STARTUP_DELAY_SECONDS``,
        default 0, set per-container in docker-compose.yml) with the pre-existing
        3s-per-index intra-container spread. See .agents/STATE.md (2026-09-28 entry)
        for why this exists: a mass-OOM incident traced to ~20 collector containers
        all hitting peak import + first-cycle memory at the same instant on cold
        boot, with zero stagger between them (Postgres health-check dependency only
        gates *when* they're allowed to start, not *when* they actually do — they
        all unblock within the same Docker daemon tick).
        """
        # Malformed input falls back to 0 (no extra delay) rather than crashing
        # the whole worker at startup — same defensive convention as _cycle_sleep().
        try:
            base = float(os.getenv("COLLECTOR_STARTUP_DELAY_SECONDS", "0"))
        except ValueError:
            base = 0.0
        return base + index * 3.0

    def _cycle_sleep(self, source: str) -> float:
        """Inter-cycle sleep in seconds (default 300).

        Per-source override via COLLECTOR_CYCLE_SLEEP_<SOURCE>, else the global
        COLLECTOR_CYCLE_SLEEP_SECONDS, else 300. Instagram also accepts the
        legacy/operator-facing INSTAGRAM_IDLE_SECONDS alias. Lets slow /
        API-ceiling sources (github, strava, website) idle longer between
        cycles — fewer wakeups, lower steady-state CPU, zero data loss.
        Instagram defaults to 1800s because extension-fresh idle cycles should
        not immediately wake headless and compete with browser capture. Floored
        at 30s.
        """
        keys = [f"COLLECTOR_CYCLE_SLEEP_{source.upper()}"]
        if source == "instagram":
            keys.append("INSTAGRAM_IDLE_SECONDS")
        keys.append("COLLECTOR_CYCLE_SLEEP_SECONDS")
        for key in keys:
            val = os.getenv(key)
            if val:
                try:
                    return max(30.0, float(val))
                except ValueError:
                    continue
        if source == "instagram":
            return 1800.0
        return 300.0

    def _should_refresh_target_priorities(self, source: str) -> bool:
        """Avoid blocking realtime chat collectors on analyzer-side priority sync."""
        if source not in self.REALTIME_SOURCES:
            return True
        raw = os.getenv("COLLECTOR_REFRESH_REALTIME_TARGET_PRIORITIES", "false")
        return raw.strip().lower() in {"1", "true", "yes", "on"}

    async def _try_acquire_source_mutex(self, source: str) -> tuple[Any, str] | bool | None:
        group = self.SOURCE_MUTEX_GROUPS.get(source)
        if not group:
            return None
        conn = await self.pool.acquire()
        key = f"collector_mutex:{group}"
        try:
            if group in self.FAIR_SOURCE_MUTEX_GROUPS:
                # The pool's default asyncpg command_timeout is 60s. A fair
                # waiter must be allowed to outlive one provider call while
                # the current owner finishes; cancellation still releases the
                # leased connection through the handler below.
                await conn.fetchval(
                    "SELECT pg_advisory_lock(hashtext($1))",
                    key,
                    timeout=self.FAIR_SOURCE_MUTEX_WAIT_TIMEOUT_SECONDS,
                )
                return conn, key
            locked = await conn.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", key)
        except asyncio.CancelledError:
            try:
                await _await_cleanup(self._unlock_source_mutex_connection(conn, key))
            finally:
                await _await_cleanup(self.pool.release(conn))
            raise
        except Exception:
            await _await_cleanup(self.pool.release(conn))
            raise
        if not locked:
            await _await_cleanup(self.pool.release(conn))
            return False
        return conn, key

    @staticmethod
    async def _unlock_source_mutex_connection(conn: Any, key: str) -> None:
        # Session advisory locks are re-entrant. Unlock every acquisition made
        # on this leased connection so an earlier interrupted release cannot
        # leave the shared provider slot held after the connection returns.
        while await conn.fetchval("SELECT pg_advisory_unlock(hashtext($1))", key):
            pass

    async def _release_source_mutex(self, handle: tuple[Any, str] | bool | None) -> None:
        if handle is None or handle is False:
            return
        conn, key = handle
        try:
            await _await_cleanup(self._unlock_source_mutex_connection(conn, key))
        finally:
            await _await_cleanup(self.pool.release(conn))

    async def _run_source(self, source: str, startup_delay: float = 0.0):
        if startup_delay > 0:
            logger.info("worker/%s: staggered startup, waiting %.0fs", source, startup_delay)
            await asyncio.sleep(startup_delay)
        # Fresh collector on every (re)launch. This is what makes the zero-progress
        # SOFT escalation effective: cancelling the task and relaunching builds a
        # brand-new collector instance here, dropping any wedged asyncpg pool /
        # Telethon session / broker handle the old instance was stuck on.
        collector = get_collector(source)
        collector.set_pool(self.pool)
        setattr(collector, "_collect_mutex_acquire", self._try_acquire_source_mutex)
        setattr(collector, "_collect_mutex_release", self._release_source_mutex)
        self._collectors[source] = collector
        # Reset the progress baseline to THIS collector's counter (a fresh
        # instance starts at 0) so a relaunch doesn't inherit a stale streak.
        self._progress_baseline[source] = collector.progress_count
        # Same reset for the watchdog's source_health heartbeat. Without this,
        # a fresh collector with progress_count=0 can be compared against the
        # previous collector instance's larger progress total, so real progress
        # stops refreshing last_success_at until it surpasses that old value.
        self._last_success_progress[source] = collector.progress_count
        self._zero_progress_streak[source] = 0

        while not self._stop.is_set():
            try:
                self._heartbeat[source] = time.monotonic()
                pause_reason = await self._manual_pause_reason(source)
                if pause_reason:
                    logger.info("worker/%s: waiting for explicit operator resume (%s)", source, pause_reason)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=60)
                    except asyncio.TimeoutError:
                        pass
                    continue
                cooldown = await automatic_cooldown_seconds(self.pool, source)
                if cooldown:
                    logger.info("worker/%s: provider cooldown; retrying in %.0fs", source, cooldown)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=min(cooldown, 60))
                    except asyncio.TimeoutError:
                        pass
                    continue
                targets = await self._load_targets(source)
                is_realtime = source in self.REALTIME_SOURCES
                if not targets and not is_realtime:
                    logger.debug("No targets for %s, sleeping 60s", source)
                    # No-targets is NOT a zero-progress wedge -- it's legitimate
                    # idle (e.g. all targets marked completed / dedup-exhausted).
                    # Reset the streak so we never escalate a healthy idle source.
                    self._zero_progress_streak[source] = 0
                    self._progress_baseline[source] = collector.progress_count
                    await self._mark_source_healthy(source, verified=False)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=60)
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Realtime/push sources run even with zero targets: collector.run([])
                # starts the broker consumer / live listener which blocks until the
                # source is stopped. They collect from ALL connected accounts'
                # chats/groups/channels (no DB target list needed).
                if is_realtime and not targets:
                    logger.info("Running realtime source %s (no target list; "
                                "collecting from all connected accounts)", source)
                else:
                    logger.info("Running %s with %d targets", source, len(targets))
                self._heartbeat[source] = time.monotonic()
                before = collector.progress_count
                await collector.run(targets)
                self._heartbeat[source] = time.monotonic()
                self._crash_counts[source] = 0
                self._provider_failures.pop(source, None)
                try:
                    async with self.pool.acquire() as conn:
                        await clear_automatic_source_state(conn, source)
                except Exception:
                    logger.debug("Failed to clear recovered provider state for %s", source, exc_info=True)
                self._hang_counts[source] = 0  # successful cycle clears hang budget
                advanced = collector.progress_count - before
                idle_reason = getattr(collector, "intentional_idle_reason", None)
                verified = advanced > 0 or bool(getattr(collector, "upstream_check_succeeded", False))
                if verified:
                    await self._mark_source_healthy(source, content=advanced > 0)
                if self._auth_paused.get(source):
                    await self._clear_auth_pause(source)

                # ZERO-PROGRESS accounting: had targets, cycle finished. Did it
                # actually persist anything new? Realtime sources are EXEMPT --
                # a quiet broker (no messages arriving) is legitimate idle, and
                # collector.run() blocks for them anyway so this rarely runs.
                if is_realtime or advanced > 0 or idle_reason:
                    if idle_reason and not is_realtime and advanced <= 0:
                        logger.info(
                            "worker/%s: intentional idle cycle — %s",
                            source,
                            idle_reason,
                        )
                    self._zero_progress_streak[source] = 0
                else:
                    self._zero_progress_streak[source] = (
                        self._zero_progress_streak.get(source, 0) + 1
                    )
                    streak = self._zero_progress_streak[source]
                    logger.warning(
                        "worker/%s: zero-progress cycle %d/%d (had %d targets, "
                        "persisted 0)", source, streak, self.zero_progress_limit,
                        len(targets),
                    )
                    if streak >= self.zero_progress_limit:
                        await self._mark_source_degraded(
                            source,
                            f"{streak} consecutive target cycles completed without an eligible upstream check",
                        )

                sleep_for = self._cycle_sleep(source)
                if idle_reason and "shared scrape mutex is busy" in str(idle_reason):
                    try:
                        sleep_for = max(
                            5.0,
                            float(os.getenv("COLLECTOR_MUTEX_BUSY_RETRY_SECONDS", "60")),
                        )
                    except ValueError:
                        sleep_for = 60.0
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=sleep_for)
                except asyncio.TimeoutError:
                    pass

            except asyncio.CancelledError:
                break
            except Exception as e:
                provider_delay = await self._record_provider_block(source, e)
                if provider_delay is not None:
                    logger.warning("%s: provider block; retrying in %ss: %s", source, provider_delay, _format_exception(e))
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=provider_delay)
                    except asyncio.TimeoutError:
                        pass
                    continue
                if self._is_network_error(e):
                    # Confirm a REAL internet outage before alerting. Many
                    # per-source/local errors (e.g. beeper's local Desktop API at
                    # host.docker.internal:23373) raise connection errors that
                    # match _is_network_error even though the internet is fine —
                    # alerting on those caused DOWN/RESTORED flapping seconds
                    # apart. Probe first; if internet is up, treat as a transient
                    # local error: back off and retry this source, no alert.
                    if await self._check_internet():
                        logger.warning(
                            "%s: %s while internet is UP — transient/local, "
                            "retrying (no network alert): %s",
                            source, type(e).__name__, _format_exception(e))
                        try:
                            await asyncio.wait_for(
                                self._stop.wait(), timeout=self._cycle_sleep(source))
                        except asyncio.TimeoutError:
                            pass
                        continue
                    logger.warning("%s: network error — waiting for internet: %s",
                                   source, _format_exception(e))
                    now = time.monotonic()
                    notified = now - self._last_net_notify > 300
                    if notified:
                        self._last_net_notify = now
                        await self._notify_telegram(
                            f"🌐 <b>NETWORK DOWN</b>\n"
                            f"Internet lost ({source}). Waiting to recover.\n"
                            f"<code>{_format_exception(e)[:200]}</code>"
                        )
                    await self._wait_for_internet(f"{source}/recovery")
                    if notified:
                        await self._notify_telegram("✅ <b>NETWORK RESTORED</b>\nInternet recovered — all collectors resuming.")
                    continue
                if self._is_auth_error(e):
                    logger.warning(
                        "AUTH FAILURE: %s — credentials/session broken. "
                        "Paused (retrying every %.0fs). Error: %s",
                        source, self.auth_retry_interval, _format_exception(e),
                    )
                    await self._mark_source_auth_paused(source, _format_exception(e))
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=self.auth_retry_interval
                        )
                    except asyncio.TimeoutError:
                        pass
                    continue
                self._crash_counts[source] += 1
                count = self._crash_counts[source]
                logger.error("%s crashed (%d/%d): %s", source, count, self.max_restarts, _format_exception(e),
                             exc_info=True)
                if count >= self.max_restarts:
                    logger.error("%s exceeded max restarts, giving up", source)
                    await self._mark_source_dead(source, _format_exception(e), count)
                    await self._notify_telegram(
                        f"💀 <b>SOURCE DEAD: {source}</b>\n"
                        f"Crashed {count}x, permanently stopped.\n"
                        f"<code>{_format_exception(e)[:300]}</code>\n"
                        f"Fix: docker compose restart collector_{source}"
                    )
                    break
                backoff = min(300, 30 * (2 ** (count - 1)))
                logger.info("Restarting %s in %ds", source, backoff)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass

    async def _load_targets(self, source: str) -> list[str]:
        try:
            if self._should_refresh_target_priorities(source):
                await refresh_account_proximity_cache(self.pool)
                await refresh_collector_priority_hints(self.pool)
            else:
                await ensure_account_proximity_cache(self.pool)
            proximity_score_sql = proximity_priority_score_sql("MIN(ap.tier)")
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    f"""
                    SELECT ct.target_id, MIN(ap.tier) AS proximity_tier, ct.priority
                    FROM collection_targets ct
                    LEFT JOIN account_proximity_cache ap
                      ON ap.platform = ct.source
                     AND ap.account_id = lower(ct.target_id)
                    WHERE ct.source = $1
                      AND ct.status IN ('pending', 'error')
                    GROUP BY ct.target_id, ct.status, ct.priority, ct.created_at
                    ORDER BY
                        CASE WHEN ct.status = 'pending' THEN 0 ELSE 1 END,
                        {proximity_score_sql} DESC,
                        ct.priority DESC,
                        ct.created_at ASC
                    """,
                    source,
                )
            return [r["target_id"] for r in rows]
        except Exception:
            # Don't pretend "no targets" — that hides real DB outages.
            # Log with stack and return empty so the run loop sleeps and
            # retries, but operators can see the failure.
            logger.exception("Failed to load targets for source=%s", source)
            return []

    async def _self_heal_exit(self, reason: str):
        """Last-resort self-healing: exit the process so Docker's restart policy
        (``restart: unless-stopped``) brings the container back with a clean slate.

        This is the recovery path for in-process wedges that a soft collector
        relaunch CANNOT clear because the corruption lives below the collector
        object: a desynced Telethon MTProto session, a dead asyncpg pool the loop
        can't rebuild, an OS-level SQLite lock. The watchdog already detects these
        (zero-progress HARD tier, max hang cycles, all-sources-dead) but previously
        only marked the source dead and gave up. Exiting hands recovery to Docker.

        Gated by COLLECTOR_SELF_HEAL_RESTART (default "true"). Abrupt by design
        (os._exit): a graceful shutdown could hang on the very wedge we're escaping.
        """
        if os.getenv("COLLECTOR_SELF_HEAL_RESTART", "true").lower() != "true":
            logger.error(
                "Self-heal restart DISABLED (COLLECTOR_SELF_HEAL_RESTART=false) — "
                "NOT restarting despite terminal wedge: %s", reason,
            )
            return
        logger.error("SELF-HEAL: exiting for clean container restart — %s", reason)
        try:
            await self._notify_telegram(
                f"🔄 <b>SELF-HEAL RESTART</b>\n"
                f"<code>{reason[:300]}</code>\n"
                f"Container exiting; Docker will restart it with a clean slate."
            )
        except Exception:
            pass
        import sys as _sys
        try:
            _sys.stdout.flush()
            _sys.stderr.flush()
        except Exception:
            pass
        # Hard-exit so the restart policy relaunches us. 42 = self-heal sentinel.
        os._exit(42)

    async def _watchdog_loop(self):
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.watchdog_interval)
                break
            except asyncio.TimeoutError:
                pass

            for source, task in list(self._tasks.items()):
                # PROGRESS = SUCCESS heartbeat. _mark_source_healthy fires only when
                # collector.run() returns, which is rare for long-running cycles
                # (website ~hours) and realtime sources that block in run(). Tie
                # last_success_at to observed progress_count instead, so source_health
                # reflects reality for ALL sources (fixes the false "no run in Nh"
                # alarms that lingered for slow/realtime collectors).
                _lc = self._collectors.get(source)
                if _lc is not None:
                    _pc = getattr(_lc, "progress_count", None)
                    if _pc is not None and _pc > self._last_success_progress.get(source, -1):
                        if await self._mark_source_healthy(source, content=True):
                            self._last_success_progress[source] = _pc
                if task.done():
                    crashes = self._crash_counts.get(source, 0)
                    if crashes >= self.max_restarts:
                        # Permanently dead — remove from tracking to stop log spam.
                        logger.debug("Watchdog: %s is dead (crashes=%d), removing from watch", source, crashes)
                        del self._tasks[source]
                        continue
                    exc = task.exception() if not task.cancelled() else None
                    if exc:
                        logger.warning("Watchdog: %s died (%s), relaunching", source, exc)
                    else:
                        logger.info("Watchdog: %s finished, relaunching", source)
                    self._launch(source)
                    continue

                # AUTO-HEAL hung tasks: a task that is NOT done but hasn't beat its
                # heartbeat within hang_timeout is wedged (frozen inside
                # collector.run with no exception). Cancel + relaunch it -- this is
                # the recovery path that crash-restart can't reach. Without this a
                # silent hang (lost SIGCHLD, stuck socket, deadlocked broker wait)
                # leaves the source dead forever with zero auto-recovery.
                last = self._heartbeat.get(source)
                if last is None:
                    continue
                stalled = time.monotonic() - last
                if stalled > self.hang_timeout:
                    # IN-FLIGHT PROGRESS = liveness. Before declaring a hang, check
                    # whether the live collector advanced its progress_count since
                    # the last watchdog pass. A long-but-productive cycle (e.g.
                    # lemon8 serially fetching 50 note-details + downloads) beats
                    # the heartbeat only at cycle boundaries, so without this it
                    # looks hung. If it advanced, it's working: refresh + skip.
                    _live = self._collectors.get(source)
                    if _live is not None:
                        _now_progress = getattr(_live, "progress_count", None)
                        if _now_progress is not None:
                            _seen = self._hang_progress_seen.get(source)
                            self._hang_progress_seen[source] = _now_progress
                            if _seen is None or _now_progress > _seen:
                                self._heartbeat[source] = time.monotonic()
                                logger.debug(
                                    "Watchdog: %s slow but ADVANCING (progress %s, "
                                    "%.0fs since last beat) -- not hung",
                                    source, _now_progress, stalled,
                                )
                                continue
                    # Hangs use a separate budget from crash exceptions so that
                    # a source that hangs occasionally but also completes cycles
                    # successfully is never permanently killed. _hang_counts resets
                    # to 0 on every successful cycle.
                    hangs = self._hang_counts.get(source, 0) + 1
                    self._hang_counts[source] = hangs
                    logger.warning(
                        "Watchdog: %s HUNG (no progress for %.0fs > %.0fs limit) "
                        "(%d/%d hangs) -- cancelling; relaunch on next pass",
                        source, stalled, self.hang_timeout, hangs, self.max_hang_cycles,
                    )
                    task.cancel()
                    self._heartbeat[source] = time.monotonic()
                    if hangs >= self.max_hang_cycles:
                        logger.error("Watchdog: %s exceeded max hang cycles (%d), giving up", source, hangs)
                        await self._mark_source_dead(source, f"hung > {self.hang_timeout:.0f}s (x{hangs})", hangs)
                        self._crash_counts[source] = self.max_restarts
                        # Self-heal: a repeatedly-hung source means a stuck socket /
                        # deadlocked broker wait that cancel+relaunch can't free.
                        await self._self_heal_exit(
                            f"{source}: hung x{hangs} (cancel+relaunch did not free it)"
                        )
                    continue

                # ZERO-PROGRESS escalation: the task is alive (not done), beating
                # its heartbeat (not hung), but has finished N consecutive cycles
                # that had targets yet persisted nothing. The wedge is in the
                # DB/session layer, invisible to crash- and hang-detection.
                streak = self._zero_progress_streak.get(source, 0)
                if streak >= self.zero_progress_hard_limit:
                    # HARD tier: relaunching with a fresh collector didn't help
                    # either -- the wedge is below the process (host SQLite lock,
                    # dead pool the loop can't rebuild). Mark dead so it's
                    # alertable; a container restart (Docker restart policy) is
                    # the real recovery for an OS-level lock.
                    logger.error(
                        "Watchdog: %s ZERO-PROGRESS HARD (%d cycles, soft relaunch "
                        "did not help) -- marking dead", source, streak,
                    )
                    await self._mark_source_dead(
                        source, f"zero-progress x{streak} (hard)", streak,
                    )
                    self._crash_counts[source] = self.max_restarts
                    task.cancel()
                    self._zero_progress_streak[source] = 0
                    self._heartbeat[source] = time.monotonic()
                    # Self-heal: soft relaunch failed, so the wedge is in-process
                    # (e.g. desynced Telethon session). A clean container restart
                    # is the documented recovery — actually do it now.
                    await self._self_heal_exit(
                        f"{source}: zero-progress hard x{streak} (in-process wedge)"
                    )
                elif streak >= self.zero_progress_limit:
                    # SOFT tier: cancel + relaunch. The relaunch (via _run_source)
                    # builds a FRESH collector, dropping the wedged pool/session
                    # handle. Don't relaunch inline -- cancel now and let the
                    # done-branch relaunch on the next pass (same pattern as hang).
                    logger.error(
                        "Watchdog: %s ZERO-PROGRESS SOFT (%d/%d cycles, no items "
                        "persisted) -- cancelling for fresh-collector relaunch",
                        source, streak, self.zero_progress_limit,
                    )
                    self._zero_progress_streak[source] = 0
                    task.cancel()
                    self._heartbeat[source] = time.monotonic()

            # All launched sources have died and been removed from tracking → the
            # container is alive but doing nothing. Self-heal: restart so every
            # source comes back fresh (the done-branch only relaunches sources
            # still under max_restarts; permanently-dead ones are dropped here).
            if getattr(self, "_ever_launched", False) and not self._tasks:
                await self._self_heal_exit("all sources dead — no live collectors remain")

    async def _health_reporter(self):
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60)
                break
            except asyncio.TimeoutError:
                pass
            await self._report_health("running")

    async def _report_health(self, status: str):
        conn = None
        # 30s (was 10s): under Telethon bursts the container's event loop can
        # stall for 10+s while MTProto sockets flush. The old 10s wait_for
        # would trip every cycle even though the DB pool was healthy, spamming
        # "Health report failed (TimeoutError)" for hours. Configurable via
        # COLLECTOR_HEALTH_REPORT_TIMEOUT_SECONDS if you need to tune per env.
        try:
            _timeout = float(os.getenv("COLLECTOR_HEALTH_REPORT_TIMEOUT_SECONDS", "30"))
        except (TypeError, ValueError):
            _timeout = 30.0
        try:
            conn = await asyncio.wait_for(self.pool.acquire(), timeout=_timeout)
            await conn.execute(
                "INSERT INTO service_cursors (service, last_processed_at, status) "
                "VALUES ('_worker', NOW(), $1) "
                "ON CONFLICT (service) DO UPDATE "
                "SET last_processed_at = NOW(), status = $1",
                status,
            )
            self._health_report_failure_count = 0
        except asyncio.CancelledError as exc:
            if self._stop.is_set():
                raise
            self._log_health_report_failure(exc, include_stack=False)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            self._log_health_report_failure(exc, include_stack=False)
        except Exception as exc:
            # Operators won't see worker liveness if this fails silently. Keep a
            # stack for unexpected failures, but throttle repeated reports so DB
            # pressure does not drown out collector logs.
            self._log_health_report_failure(exc, include_stack=True)
        finally:
            if conn is not None:
                try:
                    await asyncio.shield(self.pool.release(conn))
                except asyncio.CancelledError:
                    if self._stop.is_set():
                        raise
                    logger.debug("Health report DB release cancelled")
                except Exception:
                    logger.debug("Health report DB release failed", exc_info=True)

    def _log_health_report_failure(self, exc: BaseException, *, include_stack: bool) -> None:
        self._health_report_failure_count += 1
        now = time.monotonic()
        gap = float(os.getenv("COLLECTOR_HEALTH_REPORT_LOG_GAP_SECONDS", "300"))
        if (
            self._last_health_report_failure_log_at is not None
            and now - self._last_health_report_failure_log_at < gap
        ):
            return
        self._last_health_report_failure_log_at = now
        msg = (
            "Health report failed (%s; suppressed repeats=%d)"
            % (_format_exception(exc), max(0, self._health_report_failure_count - 1))
        )
        if include_stack:
            logger.warning(msg, exc_info=True)
        else:
            logger.warning(msg)

    async def _mark_source_dead(self, source: str, error: str, crash_count: int):
        """P2-4: persist a permanently-dead source so it's queryable + alertable.

        The /metrics endpoint surfaces dead sources via uc_source_dead; an
        operator alert can fire on status='dead' instead of relying on someone
        noticing a single 'giving up' log line.
        """
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO source_health "
                    "  (source, status, last_error, crash_count, died_at, updated_at) "
                    "VALUES ($1, 'dead', $2, $3, NOW(), NOW()) "
                    "ON CONFLICT (source) DO UPDATE "
                    "SET status='dead', last_error=$2, crash_count=$3, "
                    "    died_at=NOW(), updated_at=NOW()",
                    source, error[:2000], crash_count,
                )
            logger.critical("SOURCE DEAD: %s gave up after %d crashes — %s",
                            source, crash_count, error[:200])
        except Exception:
            logger.warning("Failed to persist source death for %s", source, exc_info=True)

    def get_health(self) -> dict:
        active = sum(1 for t in self._tasks.values() if not t.done())
        return {
            "running": not self._stop.is_set(),
            "active_workers": active,
            "total_workers": len(self._tasks),
            "crash_count": sum(self._crash_counts.values()),
            "uptime_seconds": int(time.monotonic() - self._started_at) if self._started_at else 0,
            "sources": {
                s: {
                    "alive": not t.done(),
                    "crashes": self._crash_counts.get(s, 0),
                    "auth_paused": self._auth_paused.get(s, False),
                    "auth_paused_seconds": (
                        int(time.monotonic() - self._auth_pause_since[s])
                        if s in self._auth_pause_since and self._auth_paused.get(s)
                        else None
                    ),
                }
                for s, t in self._tasks.items()
            },
        }


_instance: WorkerService | None = None


async def run_worker(sources: list[str]):
    global _instance
    _instance = WorkerService()
    await _instance.start(sources)


def get_worker_health() -> dict:
    if _instance is None:
        return {"running": False, "active_workers": 0, "total_workers": 0, "crash_count": 0}
    return _instance.get_health()
