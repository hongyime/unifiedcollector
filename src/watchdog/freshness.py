"""Data-freshness watchdog — the safety net for silent connection death.

The Docker healthcheck on collector_telegram / wa_bridge_* only tests an HTTP
endpoint, which keeps replying even when the underlying MTProto / WhatsApp
connection is dead. And the worker's own watchdog EXEMPTS realtime sources
(telegram/whatsapp/beeper) from restart because a quiet chat legitimately looks
idle. Result: telegram once sat dead ~26h and whatsapp ~4 days while reporting
"healthy". This watchdog closes that gap: it checks the NEWEST row per realtime
source and restarts the owning container(s) when a source goes stale, via the
Docker socket. Idempotent, cooldown-guarded, no image rebuild (runs the existing
collector image with the source bind-mounted).
"""
import json
import logging
import os
import sys
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] watchdog: %(message)s")
log = logging.getLogger("watchdog")

INTERVAL = int(os.getenv("WATCHDOG_INTERVAL", "300"))              # check every 5 min
COOLDOWN = int(os.getenv("WATCHDOG_RESTART_COOLDOWN", "1800"))     # ≤1 restart / 30 min / container
DOCKER_SOCK = os.getenv("DOCKER_SOCK", "/var/run/docker.sock")
CUTOVER_PAUSE_FILE = Path(os.getenv(
    "CUTOVER_PAUSE_FILE", "/var/lib/unifiedcollector/cutover.pause"
))

# Heartbeat: the loop touches this file every tick so the container healthcheck
# can tell a WEDGED loop from a live one (a bare `python -c exit(0)` check would
# pass even if the watchdog's own loop had died — which is the exact SPOF this
# service is meant to close for others). See --healthcheck below.
HEARTBEAT_FILE = Path(os.getenv("WATCHDOG_HEARTBEAT_FILE", "/tmp/watchdog_heartbeat"))
# Stale if older than 2 intervals + slack — a healthy loop rewrites it every INTERVAL.
HEARTBEAT_MAX_AGE = INTERVAL * 2 + 60


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(int(time.time())))
    except Exception as e:  # pragma: no cover - defensive; never let heartbeat kill the loop
        log.debug("heartbeat write failed: %s", e)


def _cutover_pause_active() -> bool:
    """True only for an explicit operator cutover marker; fail closed on action."""
    try:
        return CUTOVER_PAUSE_FILE.is_file()
    except OSError as exc:  # pragma: no cover - defensive filesystem failure
        log.warning("cannot inspect cutover pause marker %s: %s", CUTOVER_PAUSE_FILE, exc)
        return True


def _run_healthcheck() -> None:
    """Exit 0 if the loop wrote a recent heartbeat, else exit 1 (container --healthcheck)."""
    try:
        age = time.time() - HEARTBEAT_FILE.stat().st_mtime
    except FileNotFoundError:
        # start_period covers the pre-first-tick window; after that, missing = unhealthy.
        print("UNHEALTHY: no heartbeat file yet", file=sys.stderr)
        sys.exit(1)
    if age > HEARTBEAT_MAX_AGE:
        print(f"UNHEALTHY: heartbeat {age:.0f}s old (> {HEARTBEAT_MAX_AGE}s)", file=sys.stderr)
        sys.exit(1)
    print(f"OK: heartbeat {age:.0f}s old")
    sys.exit(0)


def _health_samples_path() -> Path:
    return Path(os.getenv("WATCHDOG_HEALTH_SAMPLES_PATH", "/tmp/watchdog_health_samples.jsonl"))


def build_health_report(samples, window_start: float, window_end: float) -> dict:
    """Per-service uptime/coverage/restarts over a window (pure; T04 report)."""
    from src.watchdog.health_samples import uptime as _uptime

    grouped: dict[str, list] = {}
    for sample in samples:
        grouped.setdefault(sample.service, []).append(sample)
    return {
        "window_start": window_start,
        "window_end": window_end,
        "services": {
            service: _uptime(grouped[service], window_start, window_end)
            for service in sorted(grouped)
        },
    }


def _run_health_report() -> None:
    """Print the JSON uptime report for --hours=N (default 24) and exit."""
    from src.watchdog.health_samples import HealthSample

    hours = 24.0
    for arg in sys.argv:
        if arg.startswith("--hours="):
            try:
                hours = float(arg.split("=", 1)[1])
            except ValueError:
                pass
    samples = []
    path = _health_samples_path()
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                samples.append(HealthSample.from_dict(json.loads(line)))
            except Exception:
                continue
    end = time.time()
    print(json.dumps(build_health_report(samples, end - hours * 3600, end), indent=2, sort_keys=True))
    sys.exit(0)


# Keep the Docker healthcheck path tiny. Under host load, importing the async DB
# and HTTP stacks can exceed the 10s healthcheck timeout even when the watchdog
# heartbeat is fresh.
if "--healthcheck" in sys.argv:
    _run_healthcheck()
if "--health-report" in sys.argv:
    _run_health_report()

import asyncio
from datetime import datetime, timezone

import aiohttp
import asyncpg
from src.core.source_freshness import GITHUB_PROGRESS_QUERY, STRAVA_PROGRESS_QUERY
from src.core.source_states import SourceState, set_source_state
from src.watchdog.health_samples import HealthSample, state_from_docker

# Realtime sources hold a persistent connection (MTProto / Baileys WS / Matrix
# sync). When they go stale past threshold, the connection itself is what's
# broken; a container restart is the only fix. Their entries in
# `rate_limit_events` reflect per-account FloodWaits on specific API calls
# (e.g. Telethon resolve/backfill) and are decoupled from the live event
# stream — so those cooldowns must NOT block a full-collector restart.
# The 30-min container-level restart cooldown (`COOLDOWN`) still prevents
# restart storms. Headless HTTP scrapers keep the cooldown deferral because
# a restart there would just probe the same blocked endpoint again.
REALTIME_SOURCES = {"telegram", "whatsapp", "beeper"}

# Telegram's live message stream and the historical media backfill are separate
# paths. A collector can be persisting media while telegram_messages goes quiet;
# restarting that collector cannot fix message freshness and drops active work.
TELEGRAM_MEDIA_PROGRESS_QUERY = """
SELECT extract(epoch FROM now()-max(collected_at))
FROM media_items
WHERE source='telegram'
"""

# source -> (freshness_query, stale_threshold_seconds, [containers that own the connection])
# Thresholds are generous: an account with many active chats will always have SOME
# activity inside the window, so exceeding it ≈ a dead connection, not a quiet spell.
CHECKS = {
    "telegram": (
        "SELECT extract(epoch FROM now()-max(collected_at)) FROM telegram_messages",
        int(os.getenv("WATCHDOG_STALE_TELEGRAM", "3600")),   # 1h — 4 accounts / 162 targets means a 1h dead zone is already very unusual
        ["unifiedcollector_collector_telegram"],
    ),
    "whatsapp": (
        "SELECT extract(epoch FROM now()-max(collected_at)) FROM whatsapp_messages",
        int(os.getenv("WATCHDOG_STALE_WHATSAPP", "14400")),
        ["unifiedcollector_collector_whatsapp"],
    ),
    "beeper": (
        "SELECT extract(epoch FROM now()-max(ingested_at)) FROM beeper_shadow_messages",
        int(os.getenv("WATCHDOG_STALE_BEEPER", "10800")),    # 3h
        ["unifiedcollector_collector_beeper"],
    ),
}

# ── Headless-source freshness (P2 review §2) ─────────────────────────────────
# The realtime checks above never covered the 8 headless collectors, so a source
# could sit producing ZERO rows (expired cookies, ban, drained spider queue)
# while its container stayed green. These add per-source freshness.
#
# IMPORTANT nuances vs realtime:
#  * Thresholds are MUCH more generous (day+). Headless sources idle for long
#    stretches by design (github 900s/strava 600s/instagram 1200s cycle sleeps,
#    API ceilings), and a quiet upstream (few active follows) is legitimate — a
#    false restart is cheap/non-destructive, but we still avoid twitchiness.
#  * For instagram/tiktok/lemon8 the freshness table is shared with the browser
#    extension (same `source`), so this detects "source stopped flowing" broadly,
#    not headless-specifically; restarting the headless container is the best
#    available action and harmless if the extension is the live path. Once
#    media_items.ingest_path lands (task #7) these can filter to ingest_path=
#    'headless' for precision.
#  * github, strava, and search each have their own container, so a stale source
#    restarts only its own worker.
# Opt-out with WATCHDOG_HEADLESS_ENABLED=0.
if os.getenv("WATCHDOG_HEADLESS_ENABLED", "1") == "1":
    _D = 86400  # 1 day, the generous baseline
    _instagram_stale_threshold = int(os.getenv("WATCHDOG_STALE_INSTAGRAM", str(_D * 2)))
    if _instagram_stale_threshold:
        CHECKS["instagram"] = (
            """
            SELECT extract(epoch FROM now()-max(ts))
            FROM (
                SELECT max(updated_at) AS ts FROM instagram_profiles
                UNION ALL
                SELECT max(collected_at) AS ts FROM media_items WHERE source='instagram'
            ) progress
            """,
            _instagram_stale_threshold,
            ["unifiedcollector_collector_instagram"],
        )
    CHECKS.update({
        "tiktok": (
            "SELECT extract(epoch FROM now()-max(collected_at)) FROM media_items WHERE source='tiktok'",
            int(os.getenv("WATCHDOG_STALE_TIKTOK", str(_D * 2))),      # 48h
            ["unifiedcollector_collector_tiktok"],
        ),
        "youtube": (
            "SELECT extract(epoch FROM now()-max(collected_at)) FROM youtube_videos",
            int(os.getenv("WATCHDOG_STALE_YOUTUBE", str(_D * 2))),     # 48h
            ["unifiedcollector_collector_youtube"],
        ),
        "lemon8": (
            "SELECT extract(epoch FROM now()-max(collected_at)) FROM media_items WHERE source='lemon8'",
            int(os.getenv("WATCHDOG_STALE_LEMON8", str(_D * 2))),      # 48h
            ["unifiedcollector_collector_lemon8"],
        ),
        "website": (
            "SELECT extract(epoch FROM now()-max(collected_at)) FROM website_pages",
            int(os.getenv("WATCHDOG_STALE_WEBSITE", str(_D * 3))),     # 72h (multi-hour crawls)
            ["unifiedcollector_collector_website"],
        ),
        "github": (
            GITHUB_PROGRESS_QUERY,
            int(os.getenv("WATCHDOG_STALE_GITHUB", str(_D * 3))),      # 72h (900s cycle sleep)
            ["unifiedcollector_collector_github"],
        ),
        "search": (
            "SELECT extract(epoch FROM now()-max(collected_at)) FROM search_results",
            int(os.getenv("WATCHDOG_STALE_SEARCH", str(_D * 3))),      # 72h
            ["unifiedcollector_collector_search"],
        ),
    })
    _strava_stale_threshold = int(os.getenv("WATCHDOG_STALE_STRAVA", str(_D * 3)))
    if _strava_stale_threshold > 0:
        CHECKS["strava"] = (
            STRAVA_PROGRESS_QUERY,
            _strava_stale_threshold,  # 72h by default; 0 disables Strava monitoring
            ["unifiedcollector_collector_strava"],
        )
    else:
        log.info(
            "strava freshness monitoring disabled by WATCHDOG_STALE_STRAVA=%s",
            _strava_stale_threshold,
        )

_last_restart: dict[str, float] = {}
_last_cooldown_stale_alert: dict[str, float] = {}
_last_telegram_media_live_alert: dict[str, float] = {}

# Decision-card grace tracking for the notify-with-buttons path (see _tick).
# Maps a stall key ("<source>|<comma-containers>") -> {token, decided_after, message_id}.
# Cleared when the source recovers OR the grace elapses and auto-restart fires.
_pending_decision_cards: dict[str, dict] = {}


def telegram_module():
    """Lazy accessor for src.notifications.telegram (avoid import at module load)."""
    from src.notifications import telegram as _tg
    return _tg


# Browser-only / browser-primary source monitoring. The normal CHECKS above can
# restart containers, but these sources live in Chrome. Restarting a container
# cannot revive a dead content script, so this path marks/alerts only.
BROWSER_SOURCE_WATCH_ENABLED = os.getenv("WATCHDOG_BROWSER_SOURCES_ENABLED", "1") == "1"
BROWSER_SOURCE_ALERT_COOLDOWN = int(os.getenv("WATCHDOG_BROWSER_SOURCE_ALERT_COOLDOWN", "3600"))
BROWSER_SOURCE_WATCH_SOURCES = {
    s.strip()
    for s in os.getenv(
        "WATCHDOG_BROWSER_SOURCE_SOURCES",
        "instagram,tiktok,lemon8,threads,facebook,x",
    ).split(",")
    if s.strip()
}
_last_browser_source_alert: dict[str, float] = {}


def _clean_browser_source_detail(detail: object) -> str:
    """Remove previous watchdog decoration before storing a fresh browser-stall note."""
    text = str(detail or "browser extension/content path is stale").strip()
    parts: list[str] = []
    for raw in text.split(";"):
        item = raw.strip()
        while item.lower().startswith("browser capture stalled:"):
            item = item.split(":", 1)[1].strip()
        if item.endswith("(watchdog)"):
            item = item[: -len("(watchdog)")].strip()
        if item and item not in parts:
            parts.append(item)
    cleaned = "; ".join(parts).strip()
    return (cleaned or "browser extension/content path is stale")[:600]


async def _notify(text: str) -> None:
    """Best-effort Telegram alert. Never raises (notifier is send-only/fail-safe).

    Requires the watchdog service to load ../.env (TELEGRAM_* tokens); if unset,
    telegram.send() no-ops. Import is lazy so a missing module can't crash the loop.
    """
    try:
        from src.notifications import telegram as _tg
        await _tg.send(text)
    except Exception as e:
        log.debug("notify failed: %s", e)


def _watchdog_message(
    state: str,
    facts: list[str],
    *,
    attention: str | None = None,
    next_step: str | None = None,
) -> str:
    from src.notifications.message_grammar import SYMBOL_ATTENTION, open_line, title

    lines = [title("Watchdog", state, symbol=SYMBOL_ATTENTION)]
    lines.extend(fact for fact in facts if fact)
    if attention:
        lines.append(f"Attention: {attention}")
    if next_step:
        lines.append(f"Next: {next_step}")
    lines.append(open_line())
    return "\n".join(lines)


async def _mark_degraded(
    db: asyncpg.Connection,
    source: str,
    age: float,
    restarted: bool,
    detail: str | None = None,
    state: SourceState = SourceState.SOURCE_DEAD,
    blocked_until: datetime | None = None,
) -> None:
    """Record a stale source in source_health so it's queryable, not just a log line.

    Self-clearing: the worker's _mark_source_healthy UPSERTs status='running' on the
    next observed progress, so a source that recovers flips back automatically.
    Also mirrors the state into source_controls (Fudan taxonomy) for the dashboard.
    """
    if source == "whatsapp" and detail and "qr pairing" in detail.lower():
        note = f"watchdog {detail}; newest row {age:.0f}s ago"
    else:
        note = f"stale {age:.0f}s — watchdog {detail or ('restarted container' if restarted else 'in cooldown')}"
    try:
        await db.execute(
            "INSERT INTO source_health (source, status, last_error, crash_count, updated_at) "
            "VALUES ($1, 'degraded', $2, 1, NOW()) "
            "ON CONFLICT (source) DO UPDATE "
            "SET status='degraded', last_error=$2, "
            "    crash_count=source_health.crash_count + 1, updated_at=NOW()",
            source, note,
        )
    except Exception as e:
        log.error("source_health upsert failed for %s: %s", source, e)
    # Write-through mirror into the Fudan source_controls table. Best-effort:
    # set_source_state logs and swallows its own errors, so a mirror failure can
    # never abort the per-source pass.
    await set_source_state(
        db, source, state, stop_reason=note, blocked_until=blocked_until,
    )


async def _mark_running_if_stale_watchdog(db: asyncpg.Connection, source: str) -> None:
    """Clear stale-watchdog source_health rows after fresh source data resumes."""
    try:
        await db.execute(
            """
            UPDATE source_health
            SET status='running',
                last_error=NULL,
                crash_count=0,
                last_success_at=COALESCE(last_success_at, NOW()),
                updated_at=NOW()
            WHERE source=$1
              AND status='degraded'
              AND (
                lower(coalesce(last_error, '')) LIKE 'stale %watchdog%'
                OR lower(coalesce(last_error, '')) LIKE 'watchdog waiting for qr pairing%'
              )
            """,
            source,
        )
    except Exception as e:
        log.error("source_health recovery update failed for %s: %s", source, e)


async def _mark_running_if_dlq_watchdog(db: asyncpg.Connection, source: str) -> None:
    """Clear DLQ-watchdog source_health rows once the pending queue drains."""
    try:
        await db.execute(
            """
            UPDATE source_health
            SET status='running',
                last_error=NULL,
                crash_count=0,
                last_success_at=COALESCE(last_success_at, NOW()),
                updated_at=NOW()
            WHERE source=$1
              AND status='degraded'
              AND lower(coalesce(last_error, '')) LIKE 'dlq backlog:%watchdog%'
            """,
            source,
        )
    except Exception as e:
        log.error("source_health DLQ recovery update failed for %s: %s", source, e)


async def _mark_degraded_browser_source(db: asyncpg.Connection, source: str, detail: str) -> None:
    note = f"browser capture stalled: {detail} (watchdog)"
    try:
        await db.execute(
            "INSERT INTO source_health (source, status, last_error, updated_at) "
            "VALUES ($1, 'degraded', $2, NOW()) "
            "ON CONFLICT (source) DO UPDATE "
            "SET status='degraded', last_error=$2, updated_at=NOW()",
            source, note,
        )
    except Exception as e:
        log.error("source_health browser upsert failed for %s: %s", source, e)


async def _mark_running_if_browser_watchdog(db: asyncpg.Connection, source: str) -> None:
    try:
        await db.execute(
            """
            UPDATE source_health
            SET status='running',
                last_error=NULL,
                crash_count=0,
                last_success_at=COALESCE(last_success_at, NOW()),
                updated_at=NOW()
            WHERE source=$1
              AND status='degraded'
              AND (
                lower(coalesce(last_error, '')) LIKE 'browser capture stalled:%watchdog%'
                OR lower(coalesce(last_error, '')) LIKE 'browser capture stalled:%browser media yield warning:%'
              )
              AND lower(coalesce(last_error, '')) NOT LIKE '%browser_content_silent_zero%'
            """,
            source,
        )
    except Exception as e:
        log.error("source_health browser recovery update failed for %s: %s", source, e)


async def _restart(container: str) -> None:
    try:
        connector = aiohttp.UnixConnector(path=DOCKER_SOCK)
        async with aiohttp.ClientSession(connector=connector) as s:
            async with s.post(f"http://docker/containers/{container}/restart?t=15") as r:
                log.warning("restarted %s -> HTTP %d", container, r.status)
    except Exception as e:
        log.error("restart %s failed: %s", container, e)


# ── Container-liveness sweep ─────────────────────────────────────────────────
# The data-freshness checks above only fire when a container is *up but silent*
# (dead MTProto/WS connection). They can't see a container that is fully
# stopped — no rows come out either way. Docker's own restart policy handles
# most exits, but the 2026-08 backup incident showed that under some daemon
# conditions (SIGKILL 137 recorded as "stopped" rather than "exited"), even
# `restart: unless-stopped` sits idle. This sweep is the safety net for that
# gap: list unifiedcollector_ containers, then restart stopped/dead/created
# containers only when their Compose service is in the current project allowlist.
# Removed Compose services remain visible to Docker and must not be revived.
# Uses the same Docker Engine HTTP API over the mounted socket as `_restart`
# above; NO docker CLI dependency, no image rebuild.
#
# Safety cap: track our own start attempts per container, and if we've tried
# more than LIVENESS_MAX_RESTARTS in the last LIVENESS_WINDOW_SECONDS, back off
# and log — do NOT amplify a crash loop by hammering restart. The container's
# own restart policy is still in effect, so it will keep trying on its own
# schedule; this sweep only intervenes when the policy itself is stuck.
LIVENESS_ENABLED = os.getenv("WATCHDOG_LIVENESS_ENABLED", "1") == "1"
LIVENESS_MAX_RESTARTS = int(os.getenv("WATCHDOG_LIVENESS_MAX_RESTARTS", "3"))
LIVENESS_WINDOW_SECONDS = int(os.getenv("WATCHDOG_LIVENESS_WINDOW_SECONDS", "1800"))  # 30 min
# Keep this synchronized with the default services in docker/docker-compose.yml.
# Removed Compose services remain visible to Docker's API as stopped containers;
# prefix matching alone would resurrect those orphans indefinitely.
EXPECTED_COMPOSE_SERVICES = frozenset({
    "postgres",
    "collector_telegram",
    "dashboard",
    "collector_profiles",
    "collector_facebook",
    "collector_tiktok",
    "collector_threads",
    "rabbitmq",
    "wa-bridge-1",
    "wa-bridge-2",
    "browser_cookie_vault",
    "collector_beeper",
    "collector_strava",
    "collector_lemon8",
    "redis",
    "realtime_feed",
    "collector_search",
    "collector_spiderfoot",
    "browser_ingest",
    "collector_whatsapp",
    "collector_youtube",
    "collector_github",
    "collector_instagram",
    "collector_website",
    "collector_x",
    "scheduler",
    "control_bot",
    "control_executor",
    "collector_exposure",
    "onboard_bot",
    "watchdog",
    "recon_egress_guard",
})
# One-shot Compose jobs are present in the project inventory but an `exited`
# state is their successful terminal state, not a liveness failure.
LIVENESS_EXCLUDED_COMPOSE_SERVICES = frozenset({"schema_init"})
# States that mean "not running and not recovering itself right now" — restart
# candidates. `restarting` means Docker is already retrying (leave it alone);
# `paused` is intentional (leave it alone); `running` is fine. Everything else
# is a stop indicator.
LIVENESS_STOPPED_STATES = {"exited", "dead", "created"}
_liveness_restarts: dict[str, list[float]] = {}


async def _list_project_containers() -> list[dict]:
    """List project containers whose name starts with 'unifiedcollector_' (any state).

    Uses Docker Engine HTTP API over the mounted unix socket. Returns raw
    /containers/json rows so callers can read State/Names directly.
    """
    connector = aiohttp.UnixConnector(path=DOCKER_SOCK)
    async with aiohttp.ClientSession(connector=connector) as s:
        # `all=1` includes stopped/dead containers. The name filter matches on
        # substring so `unifiedcollector_` catches every project container.
        params = {"all": "1", "filters": '{"name":["unifiedcollector_"]}'}
        async with s.get("http://docker/containers/json", params=params) as r:
            r.raise_for_status()
            return await r.json()


async def _start_container(container: str) -> int:
    """POST /containers/<name>/start; return HTTP status (204 = success)."""
    connector = aiohttp.UnixConnector(path=DOCKER_SOCK)
    async with aiohttp.ClientSession(connector=connector) as s:
        async with s.post(f"http://docker/containers/{container}/start") as r:
            return r.status


def _extract_project_name(names: list) -> str | None:
    """Docker prefixes names with '/'. Return the first unifiedcollector_ name."""
    for raw in names or []:
        stripped = str(raw).lstrip("/")
        if stripped.startswith("unifiedcollector_"):
            return stripped
    return None


async def _sweep_container_liveness(now: float) -> None:
    """Restart any stopped container belonging to a current Compose service.

    Runs alongside _tick / _dlq_tick. Uses Docker Engine HTTP API for state
    queries and container start. Safety cap: skip a container that has been
    restarted by us > LIVENESS_MAX_RESTARTS times in the last
    LIVENESS_WINDOW_SECONDS to avoid amplifying a crash loop.
    """
    try:
        containers = await _list_project_containers()
    except Exception as e:
        # Never let a Docker API blip kill the loop; freshness checks below
        # depend on the loop continuing.
        log.warning("liveness sweep: list containers failed: %s", e)
        return
    for c in containers:
        name = _extract_project_name(c.get("Names") or [])
        if not name:
            continue
        service = (c.get("Labels") or {}).get("com.docker.compose.service")
        if service not in EXPECTED_COMPOSE_SERVICES:
            continue
        # Never restart ourselves — mid-loop suicide is a footgun and Docker's
        # own restart policy already covers us.
        if name == "unifiedcollector_watchdog":
            continue
        state = str(c.get("State") or "").lower()
        if state in {"running", "restarting", "paused"}:
            continue
        if state not in LIVENESS_STOPPED_STATES:
            # Unknown / transitional state. Log for visibility and skip; we
            # don't want to poke a container that's mid-transition.
            log.info("liveness: %s state=%s (unknown) — skipping", name, state)
            continue

        history = _liveness_restarts.setdefault(name, [])
        # Prune attempts outside the window in-place so the cap slides.
        history[:] = [t for t in history if now - t < LIVENESS_WINDOW_SECONDS]
        if len(history) >= LIVENESS_MAX_RESTARTS:
            log.warning(
                "liveness: %s state=%s but %d restarts in last %ds — crash-loop cap; skipping",
                name, state, len(history), LIVENESS_WINDOW_SECONDS,
            )
            continue

        log.warning(
            "liveness: %s state=%s — starting (attempt %d/%d in %ds window)",
            name, state, len(history) + 1, LIVENESS_MAX_RESTARTS, LIVENESS_WINDOW_SECONDS,
        )
        history.append(now)
        try:
            status = await _start_container(name)
            # 204 No Content = started; 304 = already started (harmless race).
            if status in (204, 304):
                log.warning("liveness: %s start -> HTTP %d (ok)", name, status)
            else:
                log.error("liveness: %s start -> HTTP %d (unexpected)", name, status)
        except Exception as e:
            log.error("liveness: %s start failed: %s", name, e)


# ── Health-sample recording (T04) ──────────────────────────────────────────
# 60s cadence is independent of the freshness tick (INTERVAL=300s): container
# state at minute resolution turns "logs froze sometime" into an outage
# window with start/end. A paused container samples as unhealthy.
HEALTH_SAMPLE_INTERVAL = max(10, int(os.getenv("WATCHDOG_HEALTH_SAMPLE_INTERVAL_SECONDS", "60")))
HEALTH_SAMPLES_RETENTION_DAYS = int(os.getenv("WATCHDOG_HEALTH_SAMPLES_RETENTION_DAYS", "30"))
HEALTH_SAMPLES_PRUNE_BYTES = 20 * 1024 * 1024


async def _inspect_container(name: str) -> dict:
    connector = aiohttp.UnixConnector(path=DOCKER_SOCK)
    async with aiohttp.ClientSession(connector=connector) as s:
        async with s.get(f"http://docker/containers/{name}/json") as r:
            r.raise_for_status()
            return await r.json()


def _prune_health_samples(path: Path, now: float) -> None:
    try:
        if not path.is_file() or path.stat().st_size <= HEALTH_SAMPLES_PRUNE_BYTES:
            return
        cutoff = now - HEALTH_SAMPLES_RETENTION_DAYS * 86400
        kept = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                if float(json.loads(line)["ts"]) >= cutoff:
                    kept.append(line)
            except Exception:
                continue
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
        tmp.replace(path)
    except Exception as e:
        log.debug("health-sample prune skipped: %s", e)


async def _record_health_samples(samples_path: Path | None = None, *, now: float | None = None, list_containers=None, inspect_container=None) -> int:
    path = samples_path or _health_samples_path()
    ts = time.time() if now is None else now
    lister = list_containers or _list_project_containers
    inspector = inspect_container or _inspect_container
    containers = await lister()
    lines: list[str] = []
    for c in containers:
        name = _extract_project_name(c.get("Names") or [])
        if not name:
            continue
        service = (c.get("Labels") or {}).get("com.docker.compose.service")
        if service not in EXPECTED_COMPOSE_SERVICES:
            continue
        try:
            info = await inspector(name)
        except Exception as e:
            log.debug("health sample inspect skipped for %s: %s", name, e)
            continue
        state_obj = info.get("State") or {}
        # Inspect payloads carry the state name in State.Status (the list
        # endpoint's flat "State" string does not exist here).
        docker_state = state_obj.get("Status") or state_obj.get("State") or ""
        health = (state_obj.get("Health") or {}).get("Status")
        try:
            restarts = int(info.get("RestartCount") or 0)
        except (TypeError, ValueError):
            restarts = 0
        sample = HealthSample(
            service=service,
            state=state_from_docker(str(docker_state), str(health) if health else None),
            ts=float(ts),
            restarts=restarts,
        )
        lines.append(json.dumps(sample.to_dict()))
    if lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{line}\n" for line in lines))
        _prune_health_samples(path, ts)
    return len(lines)


async def _health_sample_loop() -> None:
    while True:
        try:
            written = await _record_health_samples()
            log.debug("health samples recorded: %d", written)
        except Exception as e:
            log.debug("health sample tick failed: %s", e)
        await asyncio.sleep(HEALTH_SAMPLE_INTERVAL)


def _row_get(row, key: str, default=None):
    try:
        return row[key]
    except Exception:
        return default


def _parse_cursor_cooldown(raw: str, now: float) -> dict | None:
    if ":" not in raw:
        return None
    left, right = raw.split(":", 1)
    try:
        expiry_ts = float(left)
    except Exception:
        return None
    if expiry_ts <= now:
        return None
    try:
        streak = int(right)
    except Exception:
        streak = None
    return {
        "seconds_remaining": int(expiry_ts - now),
        "streak": streak,
        "basis": "service_cursor",
    }


async def _active_source_cooldown(db: asyncpg.Connection, source: str, now: float) -> dict | None:
    """Return active source-level HTTP 429 cooldown metadata, if known.

    The freshness watchdog should not restart a collector that is deliberately
    resting after HTTP 429s. Restarts reset process-local pacing and tend to
    probe the same blocked endpoint again, which creates noisy stale/restart
    loops without improving freshness.
    """
    try:
        row = await db.fetchrow(
            """
            SELECT service, last_processed_id
            FROM service_cursors
            WHERE status = 'blocked'
              AND (service = $1 OR service LIKE $1 || ':%'
                   OR service = $2 OR service LIKE $2 || ':%')
            ORDER BY last_processed_at DESC NULLS LAST
            LIMIT 1
            """,
            f"{source}_rate_limit",
            f"{source}_ratelimit",
        )
        if row:
            parsed = _parse_cursor_cooldown(str(_row_get(row, "last_processed_id") or ""), now)
            if parsed:
                parsed["basis"] = str(_row_get(row, "service") or parsed["basis"])
                return parsed
    except Exception as e:
        log.debug("cooldown cursor check failed for %s: %s", source, e)

    try:
        row = await db.fetchrow(
            """
            SELECT extract(epoch FROM max(created_at + cooldown_seconds * interval '1 second')) AS expiry_ts,
                   count(*)::int AS events,
                   max(reason) AS reason
            FROM rate_limit_events
            WHERE source = $1
              AND status_code = 429
              AND cooldown_seconds IS NOT NULL
              AND created_at + cooldown_seconds * interval '1 second' > now()
            """,
            source,
        )
        expiry_ts = _row_get(row, "expiry_ts") if row else None
        if expiry_ts is not None and float(expiry_ts) > now:
            return {
                "seconds_remaining": int(float(expiry_ts) - now),
                "streak": None,
                "basis": "rate_limit_events",
                "events": int(_row_get(row, "events", 0) or 0),
                "reason": _row_get(row, "reason"),
            }
    except Exception as e:
        log.debug("cooldown event check failed for %s: %s", source, e)
    return None


async def _whatsapp_pairing_needed() -> str | None:
    """Return an operator-action detail when WhatsApp is waiting for QR pairing."""
    try:
        from src.core.whatsapp_bridge_health import (
            fetch_whatsapp_bridge_health,
            summarize_whatsapp_bridge_health,
        )

        summary = summarize_whatsapp_bridge_health(await fetch_whatsapp_bridge_health(timeout=4))
    except Exception as e:
        log.debug("whatsapp bridge health check failed: %s", e)
        if os.getenv("WATCHDOG_WHATSAPP_RESTART_ON_HEALTH_UNAVAILABLE", "0") == "1":
            return None
        return "bridge health unavailable; restart deferred to avoid QR pairing churn"

    if summary.get("status") == "unpaired":
        return "waiting for QR pairing; not restarted"
    if (
        summary.get("status") == "unreachable"
        and os.getenv("WATCHDOG_WHATSAPP_RESTART_ON_HEALTH_UNAVAILABLE", "0") != "1"
    ):
        return "bridge health unavailable; restart deferred to avoid QR pairing churn"
    return None


async def _telegram_media_age(db: asyncpg.Connection) -> float | None:
    try:
        return await db.fetchval(TELEGRAM_MEDIA_PROGRESS_QUERY)
    except Exception as e:
        log.debug("telegram media freshness query failed: %s", e)
        return None


async def _tick(db: asyncpg.Connection) -> None:
    now = time.time()
    for src, (query, thresh, containers) in CHECKS.items():
        try:
            age = await db.fetchval(query)
        except Exception as e:
            log.error("freshness query failed for %s: %s", src, e)
            continue
        if age is None:
            continue
        if age > thresh:
            if src == "whatsapp":
                pairing_detail = await _whatsapp_pairing_needed()
                if pairing_detail:
                    log.warning(
                        "%s STALE (%.0fs > %ds) but bridge is awaiting QR pairing — not restarting",
                        src, age, thresh,
                    )
                    await _mark_degraded(
                        db, src, age, False, pairing_detail,
                        state=SourceState.AUTH_FAILED,
                    )
                    continue

            if src == "telegram":
                media_age = await _telegram_media_age(db)
                if media_age is not None and media_age <= thresh:
                    detail = (
                        f"messages stale {age:.0f}s but telegram media fresh "
                        f"{media_age:.0f}s — not restarting"
                    )
                    log.warning("telegram STALE (%0.fs > %ds) — %s", age, thresh, detail)
                    await _mark_degraded(db, src, age, False, detail)
                    _pending_decision_cards.pop(f"{src}|{','.join(containers)}", None)
                    if now - _last_telegram_media_live_alert.get(src, 0) >= max(COOLDOWN, 3600):
                        _last_telegram_media_live_alert[src] = now
                        await _notify(_watchdog_message(
                            "Telegram stale",
                            [
                                f"Source: {src}",
                                f"Newest message: {age:.0f}s ago (threshold {thresh}s)",
                                f"Media: fresh, {media_age:.0f}s ago",
                            ],
                            attention="No restart while media backfill is active.",
                        ))
                    continue

            cooldown = await _active_source_cooldown(db, src, now)
            if cooldown and src in REALTIME_SOURCES:
                # Cooldown record exists but doesn't reflect live-connection health;
                # log it for context, then proceed with the restart path below.
                log.warning(
                    "%s STALE (%.0fs > %ds) with active cooldown (%ds left) — "
                    "bypassing cooldown-defer for realtime source; restart is safe",
                    src, age, thresh, int(cooldown.get("seconds_remaining") or 0),
                )
                cooldown = None
            if cooldown:
                seconds = int(cooldown.get("seconds_remaining") or 0)
                streak = cooldown.get("streak")
                streak_text = f", streak {streak}" if streak else ""
                log.warning(
                    "%s STALE (%.0fs > %ds) but active HTTP 429 cooldown has %ds left%s — not restarting",
                    src, age, thresh, seconds, streak_text,
                )
                await _mark_degraded(
                    db,
                    src,
                    age,
                    False,
                    f"active HTTP 429 cooldown {seconds}s left; not restarted",
                    state=SourceState.RATE_LIMITED,
                    blocked_until=datetime.fromtimestamp(now + seconds, tz=timezone.utc),
                )
                if now - _last_cooldown_stale_alert.get(src, 0) >= max(COOLDOWN, 3600):
                    _last_cooldown_stale_alert[src] = now
                    await _notify(_watchdog_message(
                        "source cooling down",
                        [
                            f"Source: {src}",
                            f"Newest row: {age:.0f}s ago (threshold {thresh}s)",
                            f"Cooldown: {seconds // 60}m left"
                            + (f", streak {streak}" if streak else ""),
                        ],
                        attention="stale but cooling down - not restarting during cooldown.",
                    ))
                continue

            # --- Decision-button grace window --------------------------------
            # Historically: stale => auto-restart immediately (loud, no operator
            # say). New default: emit a Telegram card with [Restart]/[Ignore],
            # give the operator DECISION_GRACE_SECONDS to press, and only then
            # auto-restart if nobody said anything. The safety net stays intact
            # (silence => auto-restart) but a live operator can now intervene.
            #
            # Set WATCHDOG_DECISION_BUTTONS_ENABLED=0 to revert to instant-restart.
            buttons_enabled = os.getenv("WATCHDOG_DECISION_BUTTONS_ENABLED", "1") == "1"
            grace = int(os.getenv("WATCHDOG_DECISION_GRACE_SECONDS", "600"))  # 10 min

            def _card_key(src_name: str, cont_list: list) -> str:
                return f"{src_name}|{','.join(cont_list)}"

            if buttons_enabled:
                # Lazy imports so a broken bot module can't kill the watchdog loop.
                try:
                    from src.notifications import collector_bot as _cb
                except Exception:
                    _cb = None  # type: ignore[assignment]
                key = _card_key(src, containers)
                pending = _pending_decision_cards.get(key)
                token_from_pending = pending["token"] if pending else None
                if pending is None:
                    # First stale detection in this stall — push a card, do NOT restart yet.
                    if _cb is not None:
                        try:
                            token = await _cb.create_watchdog_card(db, src, containers, age, thresh, grace)
                            keyboard = _cb.build_watchdog_keyboard(token, containers)
                            text = _watchdog_message(
                                "source stale",
                                [
                                    f"Source: {src}",
                                    f"Newest row: {age:.0f}s ago (threshold {thresh}s)",
                                    f"Containers: <code>{', '.join(containers)}</code>",
                                ],
                                attention=f"auto-restart in {grace}s unless you press below.",
                            )
                            resp = await asyncio.to_thread(
                                telegram_module().send_with_keyboard_sync, text, keyboard,
                            )
                            if resp.get("ok"):
                                await _cb.record_card_message(
                                    db, token, (resp.get("result") or {}).get("message_id"),
                                )
                                _pending_decision_cards[key] = {
                                    "token": token,
                                    "decided_after": now + grace,
                                    "message_id": (resp.get("result") or {}).get("message_id"),
                                }
                                log.warning(
                                    "%s STALE (%.0fs > %ds) — posted decision card token=%s; "
                                    "auto-restart in %ds if no response",
                                    src, age, thresh, token, grace,
                                )
                                await _mark_degraded(
                                    db, src, age, False,
                                    f"posted decision card; auto-restart in {grace}s if unresponded",
                                )
                                continue  # do NOT restart on this tick
                            else:
                                log.warning(
                                    "%s STALE but failed to post decision card: %s — falling through to auto-restart",
                                    src, resp,
                                )
                        except Exception:
                            log.exception("decision card post failed; falling through to auto-restart")
                else:
                    # A card exists for this stall. Was it Ignored, and is the grace window still open?
                    if _cb is not None and token_from_pending and await _cb.is_card_ignored(db, token_from_pending):
                        log.info("%s STALE but operator pressed Ignore — skipping auto-restart", src)
                        await _mark_degraded(db, src, age, False, "operator pressed Ignore; auto-restart suppressed")
                        continue
                    if now < pending.get("decided_after", 0):
                        # Still inside grace window — keep waiting, don't spam.
                        log.info(
                            "%s STALE but grace window not yet elapsed (%.0fs left) — waiting for operator",
                            src, pending["decided_after"] - now,
                        )
                        await _mark_degraded(db, src, age, False, "awaiting operator decision")
                        continue
                    # Grace elapsed with no press — fall through to auto-restart below.
                    log.warning(
                        "%s STALE and grace window elapsed with no response — auto-restarting",
                        src,
                    )
                    _pending_decision_cards.pop(key, None)  # single-shot per stall

            restarted_any = False
            for c in containers:
                if now - _last_restart.get(c, 0) < COOLDOWN:
                    log.info("%s STALE %.0fs but %s in restart-cooldown — skipping", src, age, c)
                    continue
                log.warning("%s STALE (%.0fs > %ds) — restarting %s", src, age, thresh, c)
                _last_restart[c] = now
                await _restart(c)
                restarted_any = True
            # Record the degradation + alert regardless of cooldown, so a source
            # stuck stale (cooldown suppressing repeat restarts) is still visible.
            await _mark_degraded(db, src, age, restarted_any)
            if restarted_any:
                await _notify(_watchdog_message(
                    "source restarted",
                    [
                        f"Source: {src}",
                        f"Newest row: {age:.0f}s ago (threshold {thresh}s)",
                        f"Restarted: {', '.join(containers)}",
                    ],
                    attention="Check the source if it stays stale after the restart.",
                ))
        else:
            await _mark_running_if_stale_watchdog(db, src)
            await set_source_state(db, src, SourceState.HEALTHY)
            # Source recovered — drop any pending decision card so a future stall
            # posts a fresh card instead of reusing a stale token.
            _pending_decision_cards.pop(f"{src}|{','.join(containers)}", None)
            log.info("%s ok (newest %.0fs ago)", src, age)


async def _rotator_paused_sources(db: asyncpg.Connection) -> set[str]:
    """Browser sources the activity rotator has paused (collection_schedules.enabled=false).

    S2: while a platform is rotated off, its tab intentionally goes quiet, so a
    'browser capture stalled' alert would be a false positive. Fail-open: on any
    error return an empty set so genuine stalls are still surfaced.
    """
    try:
        rows = await db.fetch(
            "SELECT source FROM collection_schedules "
            "WHERE enabled = false AND source = ANY($1::text[])",
            list(BROWSER_SOURCE_WATCH_SOURCES),
        )
        return {str(r["source"]) for r in rows}
    except Exception as e:  # noqa: BLE001 - never let config read suppress real stalls
        log.debug("rotator-paused lookup failed (fail-open): %s", e)
        return set()


async def _browser_source_tick(db: asyncpg.Connection) -> None:
    """Surface stalled Chrome-extension sources as operator-actionable state.

    The collector cannot safely restart Chrome from inside Docker. This turns a
    silent extension/tab stall into source_health + Telegram evidence, while
    leaving the fix to the operator/browser control path.
    """
    if not BROWSER_SOURCE_WATCH_SOURCES:
        return
    now = time.time()
    paused = await _rotator_paused_sources(db)
    try:
        from src.core.source_freshness import compute_liveness

        rows = await compute_liveness(db)
    except Exception as e:
        log.error("browser source liveness query failed: %s", e)
        return

    for row in rows:
        source = str(row.get("source") or "")
        if source not in BROWSER_SOURCE_WATCH_SOURCES:
            continue
        if source in paused:
            # Rotated off by the activity rotator: quiet is expected, not a stall.
            log.info("%s browser source rotator-paused; skipping stall check", source)
            await _mark_running_if_browser_watchdog(db, source)
            await _mark_running_if_stale_watchdog(db, source)
            continue
        status = row.get("status")
        if status == "unknown":
            log.info("%s browser freshness unavailable; retaining prior health", source)
            continue
        heartbeat_age = row.get("browser_heartbeat_age_seconds")
        content_stale = bool(row.get("browser_content_stale"))
        if status in {"degraded", "stale", "dead"} and (
            heartbeat_age is not None or content_stale
        ):
            detail = _clean_browser_source_detail(row.get("detail"))
            log.warning("%s browser capture stalled: %s", source, detail)
            await _mark_degraded_browser_source(db, source, detail)
            if now - _last_browser_source_alert.get(source, 0) >= BROWSER_SOURCE_ALERT_COOLDOWN:
                _last_browser_source_alert[source] = now
                await _notify(_watchdog_message(
                    "browser collection stalled",
                    [
                        f"Source: {source}",
                        f"Detail: {detail}",
                    ],
                    attention="Container restart will not fix this path.",
                    next_step=(
                        "reload the UnifiedCollector Chrome extension, refresh/reopen the "
                        "platform tab, then press Scrape now on Social Tabs."
                    ),
                ))
        else:
            await _mark_running_if_browser_watchdog(db, source)
            # Hybrid browser-managed sources can be live even when their older
            # headless/media freshness query remains stale. When computed
            # browser liveness says the source is ok, clear stale-watchdog rows
            # too so dashboards do not keep reporting an expired 429/stale mark.
            await _mark_running_if_stale_watchdog(db, source)
            if heartbeat_age is None:
                log.info("%s browser source ok (no heartbeat requirement active)", source)
            else:
                log.info("%s browser source ok (heartbeat %.0fs ago)", source, heartbeat_age)


# ── DLQ-growth monitoring (P2 review §2) ─────────────────────────────────────
# Freshness checks can't see a source that ingests metadata fine (fresh
# collected_at) while failing every media download into dead_letter_queue. This
# alerts when pending DLQ rows PILE UP and go STALE per source. Stateless (no
# in-memory history) so it survives watchdog restarts: alert when a source has
# ≥ threshold pending rows AND the oldest is older than the stall window — i.e.
# accumulating faster than the DLQ retry drains. No restart (a restart won't
# drain the DLQ); degrade + notify only.
DLQ_ENABLED = os.getenv("WATCHDOG_DLQ_ENABLED", "1") == "1"
DLQ_PENDING_THRESHOLD = int(os.getenv("WATCHDOG_DLQ_PENDING_THRESHOLD", "100"))
DLQ_STALL_SECONDS = int(os.getenv("WATCHDOG_DLQ_STALL_SECONDS", "21600"))  # 6h
DLQ_ALERT_COOLDOWN = int(os.getenv("WATCHDOG_DLQ_ALERT_COOLDOWN", "21600"))  # ≤1 alert / 6h / source
_last_dlq_alert: dict[str, float] = {}


async def _dlq_tick(db: asyncpg.Connection) -> None:
    now = time.time()
    try:
        rows = await db.fetch(
            "SELECT source, count(*) AS n, "
            "       extract(epoch FROM now()-min(created_at)) AS oldest "
            "FROM dead_letter_queue "
            "WHERE status='pending' "
            "AND (source <> 'telegram' OR COALESCE(error_message, '') NOT IN "
            "('telegram history claims are active', 'telegram workers are not ready')) "
            "GROUP BY source"
        )
    except Exception as e:
        log.error("DLQ query failed: %s", e)
        return
    for r in rows:
        src, n, oldest = r["source"], r["n"], r["oldest"] or 0
        if n >= DLQ_PENDING_THRESHOLD and oldest > DLQ_STALL_SECONDS:
            await _mark_degraded_dlq(db, src, n, oldest)
            if now - _last_dlq_alert.get(src, 0) >= DLQ_ALERT_COOLDOWN:
                _last_dlq_alert[src] = now
                await _notify(_watchdog_message(
                    "DLQ backlog",
                    [
                        f"Source: {src}",
                        f"Pending: {n:,}",
                        f"Oldest pending: {oldest / 3600:.1f}h",
                    ],
                    attention="media/ingest is failing faster than the queue drains.",
                ))
        else:
            await _mark_running_if_dlq_watchdog(db, src)
            log.info("%s DLQ ok (%d pending, oldest %.0fs)", src, n, oldest)

    # Also clear sources that previously had a DLQ-watchdog degradation but now
    # have zero pending rows, so source_health cannot stay degraded forever after
    # the queue is fully drained.
    try:
        stale_sources = await db.fetch(
            """
            SELECT source
            FROM source_health
            WHERE status='degraded'
              AND lower(coalesce(last_error, '')) LIKE 'dlq backlog:%watchdog%'
              AND source NOT IN (
                  SELECT DISTINCT source
                  FROM dead_letter_queue
                  WHERE status='pending'
                    AND (source <> 'telegram' OR COALESCE(error_message, '') NOT IN
                        ('telegram history claims are active', 'telegram workers are not ready'))
              )
            """
        )
        for row in stale_sources:
            await _mark_running_if_dlq_watchdog(db, row["source"])
            log.info("%s DLQ recovered (0 pending)", row["source"])
    except Exception as e:
        log.error("DLQ recovery query failed: %s", e)


async def _mark_degraded_dlq(db: asyncpg.Connection, source: str, n: int, oldest: float) -> None:
    note = f"DLQ backlog: {n} pending, oldest {oldest / 3600:.1f}h (watchdog)"
    try:
        await db.execute(
            "INSERT INTO source_health (source, status, last_error, updated_at) "
            "VALUES ($1, 'degraded', $2, NOW()) "
            "ON CONFLICT (source) DO UPDATE "
            "SET status='degraded', last_error=$2, updated_at=NOW()",
            source, note,
        )
    except Exception as e:
        log.error("source_health DLQ upsert failed for %s: %s", source, e)


async def main() -> None:
    log.info("freshness watchdog started (interval=%ds, cooldown=%ds)", INTERVAL, COOLDOWN)
    _touch_heartbeat()  # write immediately so healthcheck has a file before first tick
    asyncio.create_task(_health_sample_loop())
    while True:
        try:
            if _cutover_pause_active():
                log.warning("cutover pause marker present; skipping all watchdog restart actions")
                _touch_heartbeat()
                await asyncio.sleep(INTERVAL)
                continue
            # Resolve here so importing watchdog helpers remains safe for tests
            # and operational tools without a database configuration.
            db = await asyncpg.connect(os.environ["DATABASE_URL"])
            try:
                await _tick(db)
                if BROWSER_SOURCE_WATCH_ENABLED:
                    await _browser_source_tick(db)
                if DLQ_ENABLED:
                    await _dlq_tick(db)
            finally:
                await db.close()
            # Container liveness runs AFTER the DB connection closes so a slow
            # Docker API call can't hold a Postgres connection open. Runs on
            # every tick; the sweep is cheap (single API call + O(n) scan) and
            # container drift can happen between any two ticks.
            if LIVENESS_ENABLED:
                await _sweep_container_liveness(time.time())
        except Exception as e:
            log.error("watchdog loop error: %s", e)
        # Heartbeat AFTER the tick (even on DB error) — proves the loop is alive
        # and cycling, which is exactly what the container healthcheck verifies.
        _touch_heartbeat()
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
