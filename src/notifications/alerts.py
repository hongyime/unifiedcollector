"""Event + status notifications. Thin HTML message builders over telegram.send().

Every function is best-effort and returns telegram.send()'s bool. None raise.
"""
import html
import logging
from datetime import datetime, timezone

from . import telegram
from .message_grammar import (
    SYMBOL_ATTENTION,
    SYMBOL_FAILURE,
    SYMBOL_HEALTHY,
    capped,
    more,
    open_line,
    title,
)

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _esc(v) -> str:
    return html.escape(str(v))


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return singular if n == 1 else (plural or f"{singular}s")


async def notify_startup() -> bool:
    return await telegram.send(f"🟢 <b>UnifiedCollector started</b>\n{_now()}")


async def notify_shutdown() -> bool:
    return await telegram.send(f"🔴 <b>UnifiedCollector stopped</b>\n{_now()}")


async def notify_collection_summary(source: str, stats: dict) -> bool:
    """Posted when a source's collection run finishes. Skips no-op runs."""
    collected = int(stats.get("collected", 0) or 0)
    new = int(stats.get("new", 0) or 0)
    failed = int(stats.get("failed", 0) or 0)
    if not (collected or new or failed):
        return False
    item_word = _plural(collected, "item")
    return await telegram.send(
        f"📦 <b>{_display_source(source)} collection finished</b>\n"
        f"Collected {collected:,} {item_word}. New: {new:,}. Failed: {failed:,}."
    )


def _topic_thread(topic: str) -> int | None:
    """Named forum topic from the realtime source map; None keeps env default."""
    from src.notifications.realtime_feed import topic_thread_id
    return topic_thread_id(topic)


async def notify_error(source: str, error) -> bool:
    """Posted when a source's collection run fails."""
    msg = _esc(str(error)[:500])
    return await telegram.send(
        f"❌ <b>{_display_source(source)} collection failed</b>\n"
        f"Error: <code>{msg}</code>\n"
        f"Next: inspect the source, then retry.",
        thread_id=_topic_thread("alerts"),
    )


def _humanize_age(secs: int) -> str:
    """Compact age: 45s / 8m / 3.2h / 2.1d."""
    s = max(0, int(secs))
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.1f}d"


# Realtime platforms surfaced explicitly on their own line (the "live" feeds).
_REALTIME = ("telegram", "whatsapp", "beeper")

# github/strava are perpetual discovery crawls (expanding frontier — the queue
# never reaches 0), so they get their own "crawl" phase and are NOT counted as
# "draining" backfill that the user is waiting to finish.
_CRAWL = ("github", "strava")

_SOURCE_LABELS = {
    "beeper": "Beeper",
    "discord": "Discord",
    "facebook": "Facebook",
    "github": "GitHub",
    "instagram": "Instagram",
    "lemon8": "Lemon8",
    "search": "Search",
    "strava": "Strava",
    "telegram": "Telegram",
    "threads": "Threads",
    "tiktok": "TikTok",
    "website": "Website",
    "whatsapp": "WhatsApp",
    "x": "Twitter / X",
    "youtube": "YouTube",
}

_SCOPE_LABELS = {
    "comments": "comments",
    "feed": "feed fetches",
    "flood_wait": "FloodWait throttles",
    "gps_streams": "GPS route streams",
    "media": "media files",
    "posts": "posts",
    "profile_fetch": "profile fetches",
    "profile": "profiles",
    "strava_streams": "browser route captures",
    "strava_route_visit": "browser route visits",
    "stories": "story fetches",
    "story": "story fetches",
}


def _display_source(source) -> str:
    raw = str(source or "unknown").strip()
    if not raw:
        raw = "unknown"
    key = raw.lower().replace("_rate_limit", "").replace("_ratelimit", "")
    return _esc(_SOURCE_LABELS.get(key, raw.replace("_", " ").title()))


def _display_scope(scope) -> str:
    raw = str(scope or "").strip()
    if not raw:
        return ""
    return _esc(_SCOPE_LABELS.get(raw.lower(), raw.replace("_", " ")))


def _current_hour_window() -> str:
    started = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return started.strftime("%Y-%m-%d %H:00 UTC")


def _format_hourly_source(row: dict) -> str:
    source = _display_source(row.get("source", "?"))
    records = int(row.get("records", 0) or 0)
    files = int(row.get("files", 0) or 0)
    rate_limits = int(row.get("rate_limits", 0) or 0)
    access_errors = int(row.get("access_errors", 0) or 0)
    details = []
    if records:
        details.append(f"{records:,} {_plural(records, 'source row')}")
    if files:
        details.append(f"{files:,} {_plural(files, 'media file')}")
    if rate_limits:
        details.append(f"{rate_limits:,} rate-limit {_plural(rate_limits, 'event')}")
    if access_errors:
        details.append(
            f"{access_errors:,} login/access or other HTTP {_plural(access_errors, 'error')}"
        )
    if not details:
        details.append("no new rows")
    return f"• {source}: " + ", ".join(details)


def _format_cooldown(row: dict) -> str:
    service = _display_source(row.get("service", "unknown"))
    account = str(row.get("account") or "").strip()
    scope = _display_scope(row.get("scope"))
    remaining = _humanize_age(int(row.get("seconds_remaining", 0) or 0))
    streak = int(row.get("streak", 0) or 0)
    events = int(row.get("events", 0) or 0)
    reason = str(row.get("reason") or "").strip()
    raw_scope = str(row.get("scope") or "").strip().lower()
    event_label = "FloodWait" if raw_scope == "flood_wait" else "recorded rate-limit"
    subject = service
    if scope:
        subject += f" {scope}"
    if account:
        subject += f" for {_esc(account)}"
    if streak:
        return f"• {subject}: active cooldown for {remaining} after {streak} instrumented rate-limit {_plural(streak, 'event')}."
    if events:
        detail = f" ({_esc(reason)})" if reason else ""
        return f"• {subject}: active cooldown for {remaining} after {events:,} {event_label} {_plural(events, 'event')}{detail}."
    return f"• {subject}: active cooldown for {remaining}."


def _format_rate_limit_event(row: dict) -> str:
    source = _display_source(row.get("source", "?"))
    account = str(row.get("account") or "").strip()
    scope = _display_scope(row.get("scope"))
    status = int(row.get("status_code", 429) or 429)
    count = int(row.get("count", 0) or 0)
    raw_scope = str(row.get("scope") or "").strip().lower()
    status_text = "FloodWait" if raw_scope == "flood_wait" else f"HTTP {status}"

    subject = source
    if scope:
        subject += f" {scope}"
    if account:
        subject += f" for {_esc(account)}"
    events = f"{count:,} recorded event" if count == 1 else f"{count:,} recorded events"
    return f"• {subject}: {status_text}, {events} this hour."


def _format_access_event(row: dict) -> str:
    source = _display_source(row.get("source", "?"))
    account = str(row.get("account") or "").strip()
    scope = _display_scope(row.get("scope"))
    status = row.get("status_code")
    count = int(row.get("count", 0) or 0)
    reason = str(row.get("reason") or "").strip()

    subject = source
    if scope:
        subject += f" {scope}"
    if account:
        subject += f" for {_esc(account)}"
    status_text = f"HTTP {int(status)}" if status is not None else "HTTP failure"
    events = f"{count:,} event" if count == 1 else f"{count:,} events"
    detail = f" ({_esc(reason)})" if reason else ""
    return f"• {subject}: {status_text}, {events} this hour{detail}."


def _format_quota_usage(row: dict) -> str:
    source = _display_source(row.get("platform", "?"))
    account = str(row.get("account") or "").strip()
    hour = int(row.get("requests_hour", 0) or 0)
    today = int(row.get("requests_today", 0) or 0)
    hourly_limit = row.get("hourly_limit")
    daily_limit = row.get("daily_limit")
    subject = source
    if account:
        subject += f" for {_esc(account)}"
    if hourly_limit:
        limit = int(hourly_limit)
        pct = (hour / limit * 100.0) if limit else 0.0
        return (
            f"• {subject}: {hour:,}/{limit:,} requests this hour "
            f"({pct:.0f}% of hourly budget); {today:,} today."
        )
    if daily_limit:
        limit = int(daily_limit)
        pct = (today / limit * 100.0) if limit else 0.0
        return (
            f"• {subject}: {hour:,} requests this hour; "
            f"{today:,}/{limit:,} today ({pct:.0f}% of daily budget)."
        )
    return f"• {subject}: {hour:,} requests this hour; {today:,} today."


def _format_extension_hook(row: dict) -> str:
    source = _display_source(row.get("platform", "?"))
    version = str(row.get("extension_version") or "").strip()
    expected = str(row.get("expected_extension_version") or "").strip()
    if version:
        version_text = _esc(version if version.lower().startswith("v") else f"v{version}")
    else:
        version_text = "version unknown"
    expected_text = _esc(expected if expected.lower().startswith("v") else f"v{expected}") if expected else ""
    age = _humanize_age(int(row.get("age_seconds", 0) or 0))
    owners = int(row.get("owner_count", 0) or 0)
    probes_hour = int(row.get("probes_current_hour", 0) or 0)
    samples_hour = int(row.get("samples_current_hour", 0) or 0)
    probes_sent = int(row.get("probes_sent", 0) or 0)
    samples_shipped = int(row.get("samples_shipped", 0) or 0)
    frame_age = row.get("last_frame_age_seconds")

    details = [
        f"hook {version_text} last heartbeat {age} ago",
        f"{owners:,} {_plural(owners, 'account')}" if owners else "no owner account recorded",
        f"this hour {probes_hour:,} probe {_plural(probes_hour, 'frame')} and "
        f"{samples_hour:,} sample {_plural(samples_hour, 'frame')}",
        f"session counters {probes_sent:,} probes / {samples_shipped:,} samples shipped",
    ]
    if frame_age is not None:
        details.append(f"last decoded frame {_humanize_age(int(frame_age or 0))} ago")
    if expected and version and version.lstrip("vV") != expected.lstrip("vV"):
        details.append(f"repo expects {expected_text}; reload the unpacked extension")
    return f"• {source}: " + "; ".join(details) + "."


def _format_browser_ingest_event(row: dict) -> str:
    source = _display_source(row.get("platform", "?"))
    endpoint = _display_scope(row.get("endpoint"))
    if not endpoint:
        endpoint = _esc(str(row.get("endpoint") or "browser ingest").replace("_", " "))
    requests = int(row.get("requests", 0) or 0)
    observed = int(row.get("observed_count", 0) or 0)
    stored = int(row.get("stored_count", 0) or 0)
    return (
        f"• {source} {endpoint}: browser saw {observed:,} "
        f"{_plural(observed, 'item')}; stored {stored:,}; "
        f"{requests:,} {_plural(requests, 'POST')} this hour."
    )


def _format_browser_content_gap(row: dict) -> str:
    source = _display_source(row.get("platform", "?"))
    heartbeat_age_raw = int(row.get("heartbeat_age_seconds", 0) or 0)
    heartbeat_age = _humanize_age(heartbeat_age_raw)
    content_age_raw = row.get("content_age_seconds")
    if content_age_raw is None:
        content_age = "never"
    else:
        content_age = _humanize_age(int(content_age_raw or 0)) + " ago"
    stale_after = _humanize_age(int(row.get("stale_after_seconds", 3600) or 3600))
    url = str(row.get("url") or "").strip()
    where = f" Current tab: <code>{_esc(url[:180])}</code>." if url else ""
    if heartbeat_age_raw > int(row.get("stale_after_seconds", 3600) or 3600):
        version = str(row.get("extension_version") or "").strip()
        version_text = f" running v{_esc(version)}." if version else "."
        return (
            f"• {source}: browser heartbeat is stale ({heartbeat_age} ago; expected within {stale_after}); "
            f"use Chrome's extension Reload button or reopen the browser bridge{version_text}"
            f"{where}"
        )
    return (
        f"• {source}: browser heartbeat is fresh ({heartbeat_age} ago), "
        f"but useful content ingest is {content_age}; expected within {stale_after}."
        f"{where}"
    )


def _format_tiktok_media_diagnostics(rows: list[dict], queue: dict | None = None) -> list[str]:
    if not rows and not queue:
        return []
    labels = {
        "stored": "stored as media",
        "duplicate": "already had the file",
        "tiny_thumbnail": "tiny thumbnail/avatar rejected",
        "short_lived_url": "short-lived video URL queued for browser revisit",
        "browser_fetch_failed": "browser fetch failed",
        "http_error": "server fetch HTTP error",
        "invalid_media": "invalid media/error page",
        "vault_unavailable": "vault unavailable",
    }
    parts = []
    revisit = 0
    for row in rows[:6]:
        count = int(row.get("candidates", 0) or 0)
        revisit += int(row.get("needs_revisit", 0) or 0)
        outcome = str(row.get("outcome") or "unknown")
        parts.append(f"{labels.get(outcome, outcome.replace('_', ' '))}: {count:,}")
    lines = []
    if parts:
        lines.append(
            "• TikTok media diagnosis this hour: "
            + "; ".join(parts)
            + (f". {revisit:,} {_plural(revisit, 'candidate')} need browser detail revisit." if revisit else ".")
        )
    if queue:
        due = int(queue.get("due", 0) or 0)
        claimed = int(queue.get("claimed", 0) or 0)
        stale_claimed = int(queue.get("stale_claimed", 0) or 0)
        pending = int(queue.get("pending", 0) or 0)
        failed = int(queue.get("failed", 0) or 0)
        unavailable = int(queue.get("unavailable", 0) or 0)
        completed = int(queue.get("completed", 0) or 0)
        stale_text = f", {stale_claimed:,} stale claimed ready to reclaim" if stale_claimed else ""
        lines.append(
            f"• TikTok detail revisit queue: {due:,} due now, "
            f"{claimed:,} claimed by browser{stale_text}, {pending:,} pending, "
            f"{failed:,} failed/retry, {unavailable:,} unavailable, "
            f"{completed:,} completed."
        )
    return lines


def _format_browser_media_diagnostics(rows: list[dict]) -> list[str]:
    if not rows:
        return []
    labels = {
        "stored": "stored as media",
        "duplicate": "already had the file",
        "tiny_thumbnail": "tiny thumbnail/avatar rejected",
        "short_lived_url": "short-lived URL",
        "browser_fetch_failed": "browser fetch failed",
        "http_error": "server fetch HTTP error",
        "invalid_media": "invalid media/error page",
        "vault_unavailable": "vault unavailable",
        "browser_upload_failed": "browser upload failed",
    }
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        platform = str(row.get("platform") or "").strip().lower()
        if not platform or platform == "tiktok":
            continue
        grouped.setdefault(platform, []).append(row)
    lines = []
    for platform, platform_rows in sorted(grouped.items()):
        parts = []
        revisit = 0
        for row in platform_rows[:4]:
            count = int(row.get("candidates", 0) or 0)
            revisit += int(row.get("needs_revisit", 0) or 0)
            outcome = str(row.get("outcome") or "unknown")
            parts.append(f"{labels.get(outcome, outcome.replace('_', ' '))}: {count:,}")
        if parts:
            revisit_text = (
                f"; {revisit:,} {_plural(revisit, 'candidate')} need detail revisit"
                if revisit else ""
            )
            lines.append(f"• {_display_source(platform)}: " + "; ".join(parts) + revisit_text + ".")
    return lines


def _format_browser_media_revisit_queue(rows: list[dict]) -> list[str]:
    if not rows:
        return []
    lines = []
    for row in rows[:6]:
        platform = str(row.get("platform") or "").strip().lower()
        if not platform:
            continue
        due = int(row.get("due", 0) or 0)
        claimed = int(row.get("claimed", 0) or 0)
        stale_claimed = int(row.get("stale_claimed", 0) or 0)
        pending = int(row.get("pending", 0) or 0)
        failed = int(row.get("failed", 0) or 0)
        unavailable = int(row.get("unavailable", 0) or 0)
        completed = int(row.get("completed", 0) or 0)
        stale_text = f", {stale_claimed:,} stale claimed ready to reclaim" if stale_claimed else ""
        lines.append(
            f"• {_display_source(platform)} detail revisit queue: {due:,} due now, "
            f"{claimed:,} claimed by browser{stale_text}, {pending:,} pending, "
            f"{failed:,} failed/retry, {unavailable:,} unavailable, {completed:,} completed."
        )
    return lines


def _format_x_collection_health(row: dict) -> list[str]:
    targets = int(row.get("targets", 0) or 0)
    due = int(row.get("due_targets", 0) or 0)
    claimed = int(row.get("claimed_targets", 0) or 0)
    failed = int(row.get("failed_targets", 0) or 0)
    unavailable = int(row.get("unavailable_targets", 0) or 0)
    edges = int(row.get("edge_count", 0) or 0)
    profiles = int(row.get("profiles_hour", 0) or 0)
    posts = int(row.get("posts_hour", 0) or 0)
    media = int(row.get("media_hour", 0) or 0)
    observed = int(row.get("browser_observed_hour", 0) or 0)
    stored = int(row.get("browser_stored_hour", 0) or 0)
    requests = int(row.get("browser_requests_hour", 0) or 0)
    age = row.get("last_profile_success_age_seconds")
    lines = [
        (
            f"Queue: {targets:,} profile {_plural(targets, 'target')}; "
            f"{due:,} due now, {claimed:,} claimed, {failed:,} failed, "
            f"{unavailable:,} unavailable."
        ),
        (
            f"This hour: {profiles:,} profile refreshes, {posts:,} posts, "
            f"{media:,} media files. Browser saw {observed:,} media "
            f"{_plural(observed, 'item')} and stored {stored:,} across "
            f"{requests:,} {_plural(requests, 'POST')}."
        ),
        f"Edges: {edges:,} mention/reply/quote/repost/seen-author records.",
    ]
    if age is not None:
        lines.append(f"Last successful queued profile/media pass {_humanize_age(int(age or 0))} ago.")
    return lines


def _format_degraded_source(row: dict) -> str:
    source = _display_source(row.get("source", "?"))
    status = str(row.get("status") or "degraded").replace("_", " ")
    reason = str(row.get("reason") or "").strip()
    age = row.get("age_seconds")
    stale_after = row.get("stale_after_seconds")

    details = [status]
    if age is not None:
        freshness = f"newest row {_humanize_age(int(age or 0))} ago"
        if stale_after is not None:
            freshness += f"; expected within {_humanize_age(int(stale_after or 0))}"
        details.append(freshness)
    if reason:
        details.append(_esc(reason))
    return f"• {source}: " + "; ".join(details) + "."


def _format_operational_event(row: dict) -> str:
    source = _display_source(row.get("source", "?"))
    event_type = str(row.get("event_type") or "event").replace("_", " ")
    severity = str(row.get("severity") or "info")
    summary = _esc(str(row.get("summary") or "").strip())
    age = row.get("age_seconds")
    age_text = f" {_humanize_age(int(age or 0))} ago" if age is not None else ""
    metadata = row.get("metadata") or {}
    hit_count = metadata.get("hit_count") if isinstance(metadata, dict) else None
    suffix = f"; {int(hit_count):,} fatal log events" if hit_count is not None else ""
    resolved = ""
    if row.get("resolved_by_success"):
        success_age = row.get("last_success_age_seconds")
        if success_age is not None:
            resolved = (
                f" Source has collected successfully since then; "
                f"last success {_humanize_age(int(success_age or 0))} ago."
            )
        else:
            resolved = " Source has collected successfully since then."
    return f"• {source}: {event_type} ({severity}){age_text}{suffix}. {summary}{resolved}"


def _format_operational_events(rows: list[dict]) -> list[str]:
    active = [row for row in rows if not row.get("resolved_by_success")]
    resolved = [row for row in rows if row.get("resolved_by_success")]
    shown_active = min(len(active), 5)
    lines = [_format_operational_event(row) for row in active[:5]]
    if len(active) > shown_active:
        lines.append(more(len(active), shown_active))

    remaining_slots = max(0, 5 - shown_active)
    if remaining_slots and resolved:
        newest_age = min(
            int(row.get("age_seconds") or 0)
            for row in resolved
            if row.get("age_seconds") is not None
        ) if any(row.get("age_seconds") is not None for row in resolved) else None
        latest_success_age = min(
            int(row.get("last_success_age_seconds") or 0)
            for row in resolved
            if row.get("last_success_age_seconds") is not None
        ) if any(row.get("last_success_age_seconds") is not None for row in resolved) else None
        sources = ", ".join(sorted({_display_source(row.get("source", "?")) for row in resolved}))
        age_text = f"; newest {_humanize_age(newest_age)} ago" if newest_age is not None else ""
        success_text = (
            f"; latest successful collection {_humanize_age(latest_success_age)} ago"
            if latest_success_age is not None else ""
        )
        lines.append(
            f"• Resolved history: {len(resolved):,} older operational "
            f"{_plural(len(resolved), 'event')} for {sources} already recovered"
            f"{age_text}{success_text}. Kept for audit, not an active failure."
        )

    return lines


def _fmt_count(n: int) -> str:
    """1_317_543 -> 1.3M, 13213 -> 13k, 940 -> 940."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def _fmt_bytes(n) -> str:
    if n is None:
        return "unknown"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def _format_backup_status(backups: dict) -> str:
    status = str(backups.get("status") or "unknown")
    root = _esc(backups.get("root") or "")
    in_progress = bool(backups.get("in_progress"))
    progress = ""
    if in_progress:
        temp_size = backups.get("in_progress_temp_size_bytes")
        temp_age = backups.get("in_progress_temp_updated_age_seconds")
        elapsed = backups.get("in_progress_elapsed_seconds")
        elapsed_text = ""
        if elapsed is not None:
            elapsed_text = f" after running {_humanize_age(int(elapsed or 0))}"
        if temp_size is not None:
            progress = (
                " Backup is currently writing a replacement dump"
                f"{elapsed_text} ({_fmt_bytes(temp_size)} temp file"
            )
            if temp_age is not None:
                progress += f", last grew {_humanize_age(int(temp_age or 0))} ago"
            progress += ")."
        else:
            progress = f" Backup is currently writing a replacement dump{elapsed_text}."
        if backups.get("in_progress_long_running"):
            progress += " This backup is long-running but still considered active while the temp file keeps growing."
    stale_temp_count = int(backups.get("stale_in_progress_count") or 0)
    stale_temp_age = backups.get("stale_in_progress_oldest_age_seconds")
    stale_temp = ""
    if stale_temp_count:
        age = _humanize_age(int(stale_temp_age or 0))
        stale_temp = (
            f" {stale_temp_count:,} abandoned temp {_plural(stale_temp_count, 'dump')} "
            f"older than the active-window threshold; oldest is {age} old."
        )

    if status == "refreshing" and not backups.get("latest_path"):
        return f"⏳ No completed collector DB backup dump found under <code>{root}</code> yet." + progress + stale_temp

    if status in {"ok", "stale", "refreshing"}:
        age = _humanize_age(int(backups.get("latest_age_seconds") or 0))
        size = _fmt_bytes(backups.get("latest_size_bytes"))
        count = int(backups.get("backup_count") or 0)
        max_age = backups.get("max_age_hours")
        base = (
            f"Latest collector DB backup is {age} old ({size}); "
            f"{count:,} {_plural(count, 'dump')} retained under <code>{root}</code>."
        )
        if status == "stale":
            expected = f" Expected within {max_age}h." if max_age else ""
            return "⚠️ " + base + expected + progress + stale_temp
        if status == "refreshing":
            expected = f" Previous completed dump is older than {max_age}h." if max_age else ""
            return "⏳ " + base + expected + progress + stale_temp
        return "✅ " + base + progress + stale_temp

    if status == "missing":
        return f"⚠️ No collector DB backup dump found under <code>{root}</code>." + progress + stale_temp

    if status == "error":
        err = _esc(backups.get("error") or "unknown error")
        return f"❌ Could not read collector DB backup status at <code>{root}</code>: <code>{err}</code>."

    return f"⚠️ Collector DB backup status is unknown at <code>{root}</code>." + progress + stale_temp


def _backfill_phase(src: str, snap: dict) -> str:
    """Classify a source's ingestion phase for the Backfill heartbeat line.

    realtime  – messaging caught up (recent inserts carry recent timestamps, no
                meaningful backfill queue)
    draining  – messaging still pulling history (low realtime %% or a non-trivial
                spider-queue backlog of dialogs/profiles)
    crawl     – github/strava perpetual discovery (queue never drains)
    current   – headless/social source that is fresh (cyclic refresh, no backfill)
    stale     – no recent activity (a problem, surfaced elsewhere too)
    idle      – source has produced no data yet
    """
    stale = set(snap.get("stale_sources") or [])
    if src in stale:
        return "stale"
    ages = snap.get("source_ages") or {}
    if src not in ages:
        return "idle"
    if src in _CRAWL:
        return "crawl"
    if src in _REALTIME:
        rt = (snap.get("realtime_pct") or {}).get(src, 0.0)
        pending = (snap.get("queue_pending") or {}).get(src, 0)
        return "realtime" if (rt >= 90.0 and pending < 100) else "draining"
    return "current"  # headless/social cyclic refresh, fresh


async def notify_status(snapshot: dict) -> bool:
    """Recurring heartbeat, built by the scheduler's _build_status().

    Emits one short ledger message (title, Attention/Next, destination link)
    followed by one muted message per detail group, so each group stays small
    and Telegram never has to split a pathological wall of text.

    Accurate keys (all optional, tolerated if missing):
      ok (bool), media_items (int), media_items_estimate (bool), media_24h (int),
      msgs_24h (int), source_ages ({source: secs}), stale_sources (list),
      dead_sources (list), degraded_sources (list), error (str)
    """
    if snapshot.get("error"):
        return await telegram.send(
            f"{title('Collector', 'DB unreachable', symbol=SYMBOL_FAILURE)}\n"
            f"DB error: <code>{_esc(snapshot['error'])[:300]}</code>\n"
            f"Next: check Postgres and the collector network, then retry.\n"
            f"{open_line()}",
            thread_id=_topic_thread("alerts"),
        )

    detail_groups = (
        (_section_current_hour, _section_top_activity, _section_previous_hour),
        (_section_rate_limits,),
        (_section_operational,),
        (_section_vault,),
        (_section_backups,),
        (_section_realtime_freshness, _section_browser_api_freshness),
        (_section_extension_hooks, _section_browser_ingest, _section_browser_content_gaps),
        (
            _section_browser_media_diagnosis,
            _section_browser_media_revisit,
            _section_tiktok_media,
            _section_x_health,
            _section_backfill_state,
        ),
        (_section_dead_degraded,),
    )
    messages = ["\n\n".join([*_section_header(snapshot), *_section_footer(snapshot)])]
    for builders in detail_groups:
        parts: list[str] = []
        for build in builders:
            section = build(snapshot)
            if section:
                parts.append("\n".join(section))
        if parts:
            messages.append("\n\n".join(parts))
    from src.notifications.realtime_feed import topic_thread_id
    return await telegram.send_many(
        messages,
        thread_id=topic_thread_id("briefing"),
        disable_notification=True,
    )


def _section_header(snapshot: dict) -> list[str]:
    ok = bool(snapshot.get("ok", True))
    return [
        title(
            "Collector",
            "healthy" if ok else "attention needed",
            symbol=SYMBOL_HEALTHY if ok else SYMBOL_ATTENTION,
        ),
        f"<i>Hourly status · {_now()} · current hour since {_current_hour_window()}</i>",
    ]


def _status_attention(snapshot: dict) -> list[str]:
    items: list[str] = []
    dead = list(snapshot.get("dead_sources") or [])
    stale = list(snapshot.get("stale_sources") or [])
    degraded = list(snapshot.get("degraded_sources") or [])
    cooldowns = len(snapshot.get("active_rate_limits") or [])
    access_errors = len(snapshot.get("access_events") or [])
    if dead:
        items.append(f"{len(dead):,} dead {_plural(len(dead), 'source')}")
    if stale:
        items.append(f"{len(stale):,} stale {_plural(len(stale), 'source')}")
    if degraded:
        items.append(f"{len(degraded):,} degraded {_plural(len(degraded), 'source')}")
    if cooldowns:
        items.append(f"{cooldowns:,} active {_plural(cooldowns, 'cooldown')}")
    if access_errors:
        items.append(f"{access_errors:,} login/access {_plural(access_errors, 'error')} this hour")
    backups = snapshot.get("backups") or {}
    backup_state = str(backups.get("status") or "")
    if backup_state in {"stale", "missing", "error"}:
        items.append(f"DB backup {backup_state}")
    vault = snapshot.get("vault") or {}
    if vault and not (vault.get("available") and vault.get("writable")):
        items.append("vault not writable")
    shown = items[:5]
    suffix = more(len(items), len(shown))
    return shown + ([suffix] if suffix else [])


def _section_footer(snapshot: dict) -> list[str]:
    items = _status_attention(snapshot)
    lines: list[str] = []
    if items:
        lines.append("Attention: " + "; ".join(items) + ".")
        lines.append("Next: inspect the flagged sources, then retry the failing ones.")
    lines.append(open_line())
    return lines


def _section_current_hour(snapshot: dict) -> list[str] | None:
    hourly = snapshot.get("hourly_ingestion") or {}
    totals = hourly.get("totals") or {}
    if not totals:
        return None
    rows = int(totals.get("records", 0) or 0)
    msgs = int(totals.get("messages", 0) or 0)
    files = int(totals.get("files", 0) or 0)
    r429 = int(totals.get("rate_limits", 0) or 0)
    access_errors = int(totals.get("access_errors", 0) or 0)
    lines = ["<b>Current hour</b>"]
    lines.append(
        f"Stored {rows:,} {_plural(rows, 'source row')}, including "
        f"{msgs:,} {_plural(msgs, 'chat message')} and "
        f"{files:,} {_plural(files, 'media file')}."
    )
    lines.append("This is the partial clock-hour window; it resets at the top of each hour.")
    if r429:
        lines.append(f"Recorded rate-limit events this hour: {r429:,}.")
    else:
        lines.append("Recorded rate-limit events this hour: 0.")
    if access_errors:
        lines.append(f"Recorded login/access or other HTTP errors this hour: {access_errors:,}.")
    return lines


def _section_top_activity(snapshot: dict) -> list[str] | None:
    hourly = snapshot.get("hourly_ingestion") or {}
    if not (hourly.get("totals") or {}):
        return None
    sources = hourly.get("sources") or []
    if not sources:
        return None
    return ["<b>Top activity this hour</b>", *capped(sources, _format_hourly_source, 6)]


def _section_previous_hour(snapshot: dict) -> list[str] | None:
    hourly = snapshot.get("hourly_ingestion") or {}
    if not (hourly.get("totals") or {}):
        return None
    previous = hourly.get("previous_complete_hour") or {}
    previous_totals = previous.get("totals") or {}
    if not previous_totals:
        return None
    prev_rows = int(previous_totals.get("records", 0) or 0)
    prev_msgs = int(previous_totals.get("messages", 0) or 0)
    prev_files = int(previous_totals.get("files", 0) or 0)
    prev_429 = int(previous_totals.get("rate_limits", 0) or 0)
    prev_access = int(previous_totals.get("access_errors", 0) or 0)
    lines = ["<b>Previous complete hour</b>"]
    lines.append(
        f"Stored {prev_rows:,} {_plural(prev_rows, 'source row')}, including "
        f"{prev_msgs:,} {_plural(prev_msgs, 'chat message')} and "
        f"{prev_files:,} {_plural(prev_files, 'media file')}; "
        f"{prev_429:,} rate-limit {_plural(prev_429, 'event')} and "
        f"{prev_access:,} login/access or other HTTP {_plural(prev_access, 'error')}."
    )
    previous_top = capped(previous.get("sources") or [], _format_hourly_source, 4)
    if previous_top:
        lines.extend(previous_top)
    return lines


def _section_rate_limits(snapshot: dict) -> list[str]:
    """Always emitted; falls back to 'no limits' line when all buckets empty."""
    active_limits = snapshot.get("active_rate_limits") or []
    recent_limits = snapshot.get("rate_limit_events") or []
    access_events = snapshot.get("access_events") or []
    quota_usage = snapshot.get("quota_usage") or []
    lines = ["<b>Rate limits, cooldowns, and sessions</b>"]
    if active_limits:
        lines.extend(capped(active_limits, _format_cooldown, 4))
    if recent_limits:
        lines.extend(capped(recent_limits, _format_rate_limit_event, 5))
    if access_events:
        lines.append("Login/access or other HTTP errors this hour:")
        lines.extend(capped(access_events, _format_access_event, 5))
    if quota_usage:
        lines.append("Quota/request counters:")
        lines.extend(capped(quota_usage, _format_quota_usage, 6))
    if not active_limits and not recent_limits and not access_events and not quota_usage:
        lines.append("No recorded rate-limit events, active cooldowns, or login/session failures this hour.")
    return lines


def _section_operational(snapshot: dict) -> list[str] | None:
    operational_events = snapshot.get("operational_events") or []
    if not operational_events:
        return None
    lines = ["<b>Recent self-heals and operational events</b>"]
    lines.extend(_format_operational_events(operational_events))
    return lines


def _section_vault(snapshot: dict) -> list[str] | None:
    vault = snapshot.get("vault") or {}
    if not vault:
        return None
    available = bool(vault.get("available"))
    writable = bool(vault.get("writable"))
    queued = int(vault.get("artifacts_queued") or 0)
    partial = int(vault.get("artifacts_partial") or 0)
    quarantined = int(vault.get("artifacts_quarantined") or 0)
    missing = int(vault.get("artifacts_missing_sidecar") or 0)
    recent_missing = int(vault.get("artifacts_missing_sidecar_recent_24h") or 0)
    missing_label = f"about {missing:,}" if vault.get("artifacts_missing_sidecar_estimated") else f"{missing:,}"
    failures = int(vault.get("sidecar_failures") or 0)
    lines = ["<b>Vault</b>"]
    if available and writable:
        lines.append(
            f"Writable at <code>{_esc(vault.get('root') or '')}</code>; "
            f"{_fmt_bytes(vault.get('free_bytes'))} free."
        )
    else:
        lines.append(
            f"Not safe for file-backed artifacts at <code>{_esc(vault.get('root') or '')}</code>"
            + (f": {_esc(vault.get('error'))}" if vault.get("error") else ".")
        )
    if queued or partial or quarantined or missing or recent_missing or failures:
        lines.append(
            f"Artifact health: {queued:,} repair queue {_plural(queued, 'item')}, "
            f"{partial:,} active partial media {_plural(partial, 'record')}, "
            f"{quarantined:,} quarantined bad media {_plural(quarantined, 'record')}, "
            f"{recent_missing:,} media {_plural(recent_missing, 'record')} from the last 24h missing occurrence sidecars, "
            f"{missing_label} historical media {_plural(missing, 'record')} missing occurrence sidecars, "
            f"{failures:,} total sidecar write {_plural(failures, 'failure')} recorded."
        )
    elif vault.get("counts_error"):
        lines.append(
            "Artifact health counts partially timed out; vault write check still passed. "
            f"Query error: <code>{_esc(vault.get('counts_error'))}</code>."
        )
    else:
        lines.append(
            "Artifact health: no queued artifact repairs and no recent media records missing occurrence sidecars."
        )
    return lines


def _section_backups(snapshot: dict) -> list[str] | None:
    backups = snapshot.get("backups") or {}
    if not backups:
        return None
    return ["<b>DB backups</b>", _format_backup_status(backups)]


def _section_realtime_freshness(snapshot: dict) -> list[str] | None:
    ages: dict = snapshot.get("source_ages") or {}
    stale = set(snapshot.get("stale_sources") or [])
    live = []
    for s in _REALTIME:
        if s in ages:
            stale_note = " (stale)" if s in stale else ""
            live.append(f"{_display_source(s)} {_humanize_age(ages[s])} ago{stale_note}")
    if not live:
        return None
    return ["<b>Realtime freshness</b>", "; ".join(live) + "."]


def _section_extension_hooks(snapshot: dict) -> list[str] | None:
    hooks = snapshot.get("extension_hooks") or []
    if not hooks:
        return None
    lines = ["<b>Chrome extension hooks</b>"]
    lines.extend(capped(hooks, _format_extension_hook, 4))
    return lines


def _section_browser_ingest(snapshot: dict) -> list[str] | None:
    browser_ingest = snapshot.get("browser_ingest_events") or []
    ingest_health = snapshot.get("browser_ingest_health") or {}
    maintenance = snapshot.get("browser_maintenance") or {}
    if not browser_ingest and not ingest_health and not maintenance:
        return None
    lines = ["<b>Browser extension ingest</b>"]
    if ingest_health:
        active = bool(ingest_health.get("active"))
        content_active = bool(ingest_health.get("content_active"))
        age = ingest_health.get("last_seen_age_seconds")
        content_age = ingest_health.get("last_content_age_seconds")
        platforms = ingest_health.get("active_platforms") or []
        content_platforms = ingest_health.get("content_platforms") or []
        heartbeat_active = bool(ingest_health.get("heartbeat_active"))
        state = "active" if active else str(ingest_health.get("state") or "unknown")
        if active and heartbeat_active and not content_active:
            state = "heartbeat-only; useful browser content is stale"
        elif active and not content_active:
            state = "active, but useful browser content is stale"
        parts = [f"extension ingest is {state}"]
        if age is not None:
            parts.append(f"newest event {_humanize_age(int(age or 0))} ago")
        if content_age is not None:
            parts.append(f"useful content {_humanize_age(int(content_age or 0))} ago")
        if platforms:
            parts.append("active: " + ", ".join(_display_source(p) for p in platforms[:8]))
        if content_platforms and content_active:
            parts.append("content: " + ", ".join(_display_source(p) for p in content_platforms[:8]))
        lines.append("• " + "; ".join(parts) + ".")
    if maintenance:
        state = str(maintenance.get("state") or "unknown")
        diagnostics = maintenance.get("diagnostics") or {}
        reason = str(diagnostics.get("reason") or "").strip()
        age = maintenance.get("age_seconds")
        if state == "cdp_unavailable":
            detail = "CDP maintenance/cookie backup is unavailable"
            if reason:
                detail += f" ({_display_scope(reason)})"
            consecutive = maintenance.get("consecutive_cdp_unavailable_count")
            since = maintenance.get("cdp_unavailable_since")
            try:
                consecutive_int = int(consecutive or 0)
            except (TypeError, ValueError):
                consecutive_int = 0
            if consecutive_int > 1:
                detail += f"; repeated for {consecutive_int:,} maintenance passes"
                if since:
                    detail += f" since {since}"
            if ingest_health.get("active"):
                detail += ", but extension ingest is still running"
                if not ingest_health.get("content_active"):
                    detail += " with stale useful content"
            visible_windows = diagnostics.get("chrome_visible_window_count")
            chrome_processes = diagnostics.get("chrome_process_count")
            if (
                reason == "chrome_running_without_cdp"
                and visible_windows == 0
                and chrome_processes
            ):
                detail += (
                    f"; Chrome has {int(chrome_processes):,} background process"
                    f"{'' if int(chrome_processes) == 1 else 'es'} and no visible window. "
                    "Close Chrome from Task Manager or restart the Windows Chrome session, "
                    "then run <code>scripts\\start-scraper-chrome-cdp.ps1 "
                    "-CloseExistingIfNoVisibleWindows -NoOpenAll -OpenIds x -NoTest</code>"
                )
            if age is not None:
                detail += f"; checked {_humanize_age(int(age or 0))} ago"
            lines.append("• " + detail + ".")
        elif state:
            detail = f"CDP maintenance state: {_display_scope(state)}"
            if age is not None:
                detail += f"; checked {_humanize_age(int(age or 0))} ago"
            lines.append("• " + detail + ".")
    lines.extend(capped(browser_ingest, _format_browser_ingest_event, 6))
    return lines


def _section_browser_content_gaps(snapshot: dict) -> list[str] | None:
    browser_content_gaps = snapshot.get("browser_content_gaps") or []
    if not browser_content_gaps:
        return None
    lines = ["<b>Browser content gaps</b>"]
    lines.extend(capped(browser_content_gaps, _format_browser_content_gap, 5))
    return lines


def _section_browser_media_diagnosis(snapshot: dict) -> list[str] | None:
    diag = _format_browser_media_diagnostics(snapshot.get("browser_media_diagnostics") or [])
    if not diag:
        return None
    return ["<b>Browser media diagnosis</b>", *diag]


def _section_browser_media_revisit(snapshot: dict) -> list[str] | None:
    revisit = _format_browser_media_revisit_queue(snapshot.get("browser_media_revisit_queue") or [])
    if not revisit:
        return None
    return ["<b>Browser media detail follow-up</b>", *revisit]


def _section_tiktok_media(snapshot: dict) -> list[str] | None:
    tiktok_diagnostics = snapshot.get("tiktok_browser_media_diagnostics") or []
    tiktok_revisit = snapshot.get("tiktok_browser_revisit_queue") or {}
    if not (tiktok_diagnostics or tiktok_revisit):
        return None
    body = _format_tiktok_media_diagnostics(tiktok_diagnostics, tiktok_revisit)
    if not body:
        return None
    return ["<b>TikTok media follow-up</b>", *body]


def _section_x_health(snapshot: dict) -> list[str] | None:
    x_health = snapshot.get("x_collection_health") or {}
    if not x_health:
        return None
    return ["<b>Twitter / X profile and media queue</b>", *_format_x_collection_health(x_health)]


def _section_browser_api_freshness(snapshot: dict) -> list[str] | None:
    ages: dict = snapshot.get("source_ages") or {}
    stale = set(snapshot.get("stale_sources") or [])
    headless = [s for s in ages if s not in _REALTIME]
    if not headless:
        return None
    fresh = sum(1 for s in headless if s not in stale)
    lines = [
        "<b>Browser and API freshness</b>",
        f"{fresh}/{len(headless)} non-chat sources are fresh.",
    ]
    stale_headless = sorted(s for s in stale if s not in _REALTIME)
    if stale_headless:
        lines.append("Needs attention: " + ", ".join(
            f"{_display_source(s)} ({_humanize_age(ages[s])} ago)"
            for s in stale_headless if s in ages))
    return lines


def _joined_capped(entries: list[str], *, sep: str = ", ", limit: int = 8) -> str:
    text = sep.join(entries[:limit])
    suffix = more(len(entries), min(len(entries), limit))
    return f"{text} ({suffix})" if suffix else text


def _section_backfill_state(snapshot: dict) -> list[str] | None:
    seen = sorted(
        set(snapshot.get("source_ages") or {})
        | set(snapshot.get("realtime_pct") or {})
        | set(snapshot.get("queue_pending") or {})
    )
    if not seen:
        return None
    phases = {s: _backfill_phase(s, snapshot) for s in seen}
    n = lambda p: sum(1 for v in phases.values() if v == p)  # noqa: E731
    parts = []
    for label, key in (("realtime", "realtime"), ("draining", "draining"),
                        ("current", "current"), ("crawl", "crawl")):
        if n(key):
            parts.append(f"{n(key)} {label}")
    if not parts:
        return None
    lines = [
        "<b>Backfill state</b>",
        "Sources by phase: "
        + "; ".join(parts)
        + ". Realtime means caught up; draining means history is still being pulled; "
        + "crawl means a long-running discovery frontier.",
    ]
    qp = snapshot.get("queue_pending") or {}
    draining = [s for s in seen if phases[s] == "draining"]
    if draining:
        entries = [
            f"{_display_source(s)} ({_fmt_count(qp.get(s, 0))} queued)" if qp.get(s) else _display_source(s)
            for s in draining
        ]
        lines.append("Still draining: " + _joined_capped(entries))
    crawl = [s for s in seen if phases[s] == "crawl"]
    if crawl:
        entries = [f"{_display_source(s)} {_fmt_count(qp.get(s, 0))}" for s in crawl]
        lines.append("Discovery crawl backlog: " + _joined_capped(entries, sep="; "))
    return lines


def _section_dead_degraded(snapshot: dict) -> list[str] | None:
    dead = snapshot.get("dead_sources") or []
    degraded = snapshot.get("degraded_sources") or []
    if not dead and not degraded:
        return None
    lines = ["<b>Dead / Degraded sources</b>"]
    if dead:
        lines.append("Dead sources: " + ", ".join(_display_source(s) for s in dead))
    if degraded:
        lines.append("Degraded sources: " + ", ".join(_display_source(s) for s in degraded))
        details = snapshot.get("degraded_details") or []
        if details:
            lines.append("Why degraded:")
            lines.extend(capped(details, _format_degraded_source, 5))
    return lines


# --- 15-minute delta status update ---------------------------------------
# A tighter, supplementary heartbeat that runs on a shorter cadence than the
# 19-section digest above. It reports ONLY what changed since the last tick
# and doesn't repeat the full breakdown — the hourly digest stays authoritative
# for that. See scheduler._maybe_status_delta() and _build_status_delta().


def _format_delta_row(row: dict) -> str:
    source = _display_source(row.get("source", "?"))
    posts = int(row.get("posts", 0) or 0)
    media = int(row.get("media", 0) or 0)
    messages = int(row.get("messages", 0) or 0)
    parts: list[str] = []
    if posts:
        parts.append(f"{posts:,} {_plural(posts, 'post')}")
    if media:
        parts.append(f"{media:,} {_plural(media, 'media file')}")
    if messages:
        parts.append(f"{messages:,} {_plural(messages, 'message')}")
    if not parts:
        return f"• {source}: no new activity"
    return f"• {source}: " + ", ".join(parts)


def _format_new_cooldown(row: dict) -> str:
    service = _display_source(row.get("service") or row.get("source") or "?")
    account = str(row.get("account") or "").strip()
    scope = _display_scope(row.get("scope"))
    remaining = _humanize_age(int(row.get("seconds_remaining", 0) or 0))
    subject = service
    if scope:
        subject += f" {scope}"
    if account:
        subject += f" for {_esc(account)}"
    reason = str(row.get("reason") or "").strip()
    detail = f" ({_esc(reason)})" if reason else ""
    return f"• new cooldown on {subject}: {remaining} left{detail}."


def _extension_summary_line(hooks: list[dict]) -> str:
    """Compact 1-line extension health line for the delta digest."""
    if not hooks:
        return "Extension: no hook heartbeats recorded."
    versions = sorted({str(h.get("extension_version") or "?").strip() for h in hooks})
    versions = [v for v in versions if v and v != "?"]
    version_text = "/".join(versions) if versions else "unknown"
    fresh: list[str] = []
    stale: list[str] = []
    stale_after = 3600
    for h in hooks:
        platform = _display_source(h.get("platform", "?"))
        age = int(h.get("age_seconds") or 0)
        if age <= stale_after:
            fresh.append(str(platform))
        else:
            stale.append(str(platform))
    parts = [f"Extension {_esc('v' + version_text if not version_text.startswith('v') else version_text)}"]
    if fresh:
        parts.append(f"heartbeating on {', '.join(fresh)}")
    if stale:
        parts.append(f"stale on {', '.join(stale)}")
    if not fresh and not stale:
        parts.append("no active platforms")
    return "; ".join(parts) + "."


def _delta_window_label(secs: int | None) -> str:
    if not secs or secs <= 0:
        return "since last tick"
    return f"in the last {_humanize_age(int(secs))}"


async def notify_status_delta(snapshot: dict) -> bool:
    """Small, frequent (default 15 min) status update.

    Complements the hourly notify_status() digest — never replaces it. Focuses
    on what changed since the previous delta tick, so a fresh reader can tell
    at a glance whether things advanced.

    Snapshot keys (all optional):
      window_seconds (int)    - width of the delta window
      previous_tick_at (str)  - ISO timestamp of the previous tick (informational)
      per_source ({src: {posts, media, messages}}) - counts within the window
      new_cooldowns (list[dict])   - cooldowns that BECAME active in the window
      new_dead_sources (list[str]) - sources that entered dead state in the window
      extension_hooks (list[dict]) - snapshot of current extension hooks
      totals ({posts, media, messages, cooldowns})
      error (str)             - present if DB was unreachable; short-circuits
    """
    if snapshot.get("error"):
        return await telegram.send(
            f"⚠️ <b>UnifiedCollector 15-min status</b>\n"
            f"DB unreachable: <code>{_esc(snapshot['error'])[:300]}</code>",
            thread_id=_topic_thread("alerts"),
        )

    totals = snapshot.get("totals") or {}
    per_source = snapshot.get("per_source") or {}
    new_cooldowns = snapshot.get("new_cooldowns") or []
    new_dead = snapshot.get("new_dead_sources") or []
    extension_hooks = snapshot.get("extension_hooks") or []
    window_label = _delta_window_label(snapshot.get("window_seconds"))

    posts_total = int(totals.get("posts", 0) or 0)
    media_total = int(totals.get("media", 0) or 0)
    messages_total = int(totals.get("messages", 0) or 0)

    lines: list[str] = []
    head_icon = "✅" if not (new_cooldowns or new_dead) else "⚠️"
    lines.append(f"{head_icon} <b>UnifiedCollector delta</b> · <i>{_now()}</i>")
    lines.append(
        f"{posts_total:,} new {_plural(posts_total, 'post')}, "
        f"{media_total:,} new {_plural(media_total, 'media file')}, "
        f"{messages_total:,} new {_plural(messages_total, 'message')} {window_label}."
    )

    # Per-source detail: only sources with movement, sorted by total activity.
    active_sources: list[tuple[str, dict]] = []
    for src, row in per_source.items():
        row = dict(row or {})
        total = (
            int(row.get("posts", 0) or 0)
            + int(row.get("media", 0) or 0)
            + int(row.get("messages", 0) or 0)
        )
        if total <= 0:
            continue
        row["source"] = src
        active_sources.append((src, row))
    active_sources.sort(
        key=lambda pair: -(
            int(pair[1].get("posts", 0) or 0)
            + int(pair[1].get("media", 0) or 0)
            + int(pair[1].get("messages", 0) or 0)
        )
    )
    for _, row in active_sources[:8]:
        lines.append(_format_delta_row(row))

    if new_cooldowns:
        lines.append("<b>New cooldowns</b>")
        lines.extend(_format_new_cooldown(row) for row in new_cooldowns[:4])
    if new_dead:
        pretty = ", ".join(_display_source(s) for s in new_dead)
        lines.append(f"<b>New dead sources:</b> {pretty}")

    lines.append(_extension_summary_line(extension_hooks))

    return await telegram.send("\n".join(lines), thread_id=_topic_thread("briefing"))
