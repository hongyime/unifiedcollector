"""Database schema + migration runner.

Single source of truth for applying DDL. Replaces the four duplicated
``init_db()`` loops (worker, scheduler, dashboard, main) that each globbed
``db/schemas/*.sql`` only — which silently omitted every table defined under
``db/migrations/`` and produced a half-built database on a clean volume.

Two phases, applied in order inside :func:`apply_all`:

1. **Base schemas** — ``db/schemas/*.sql`` applied every run. These are written
   idempotently (``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT EXISTS``)
   so re-running is a no-op. They define the core tables.

2. **Incremental migrations** — ``db/migrations/*.sql`` applied **once each**,
   tracked in the ``schema_migrations`` ledger by filename + sha256. A migration
   already in the ledger is skipped. A migration whose on-disk checksum no longer
   matches the ledger raises loudly (someone edited an applied migration — drift).

Some migration files are intentionally NOT auto-applied (see ``SKIP``):
  * ``v2_schema.sql`` / ``v2_schema_final.sql`` — superseded full-schema dumps
    from before ``schemas/`` was finalized; not code-referenced.
  * ``drop_wa_face_tables.sql`` — a destructive DROP, run manually if ever needed.

The ledger makes apply-once safe even for non-idempotent migrations (e.g.
``add_telegram_phase1.sql`` does ``DROP TABLE ... CASCADE; CREATE TABLE ...``
which would destroy live data if re-run every boot).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
from time import monotonic

logger = logging.getLogger(__name__)

# Postgres SQLSTATE for a statement cancelled by lock_timeout.
_LOCK_TIMEOUT_SQLSTATE = "55P03"


def _is_lock_timeout(exc: Exception) -> bool:
    return getattr(exc, "sqlstate", None) == _LOCK_TIMEOUT_SQLSTATE

_DB_DIR = Path(__file__).resolve().parent
SCHEMAS_DIR = _DB_DIR / "schemas"
MIGRATIONS_DIR = _DB_DIR / "migrations"

# Migration filenames that must NOT be auto-applied by the runner.
# Files listed here are ALSO physically moved to migrations/_archive/ (which the
# top-level `MIGRATIONS_DIR.glob("*.sql")` does not descend into), so this SKIP
# set is defence-in-depth: even if someone accidentally moves an archived file
# back to the top level, the runner refuses to apply it.
SKIP: frozenset[str] = frozenset({
    "v2_schema.sql",          # superseded full-schema dump (pre-2026-05-26); archived
    "v2_schema_final.sql",    # superseded adjustment dump; archived
    "drop_wa_face_tables.sql",  # destructive DROP — archived; apply by hand if needed
    "20260930_add_gan_face_columns.sql",  # entity_faces is analyzer-owned; moved to analyzer repo
})

# Dated and older descriptive filenames coexist. Preserve names/checksums in
# existing ledgers; move only declared prerequisites ahead of their dependants.
MIGRATION_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "20261205_drop_tiktok_dm_tables.sql": (
        "20261104_disable_dm_capture_and_repair_revisits.sql",
        "add_tiktok_dm.sql",
        "add_tiktok_dm_media_url.sql",
        "add_dm_probe_log.sql",
        "add_dm_hook_heartbeat.sql",
    ),
    "20261104_disable_dm_capture_and_repair_revisits.sql": (
        "add_tiktok_dm.sql",
        "add_dm_probe_log.sql",
        "add_dm_hook_heartbeat.sql",
        "add_tiktok_browser_media_diagnostics.sql",
    ),
    "20261104_seed_instagram_recovery_from_recent_restrictions.sql": (
        "20261104_add_source_recovery_profiles.sql",
        "add_rate_limit_events.sql",
    ),
    "20261105_retire_paypal.sql": (
        "20260821_add_collection_action_queue.sql",
        "20260930_add_profile_only_tables.sql",
        "20260930_add_profile_probe_queue.sql",
        "20261029_add_source_controls.sql",
        "20261102_add_backfill_lanes.sql",
        "20261102_add_source_capability_receipts.sql",
        "20261104_add_provider_webhook_events.sql",
        "add_rate_limit_events.sql",
        "add_source_health.sql",
    ),
    "20260802_add_profile_progress_indexes.sql": ("add_x_profiles.sql", "zz_add_facebook_profiles.sql"),
    "20260802_limit_media_rollup_trigger_updates.sql": ("add_media_source_rollups.sql",),
    "20260906_backfill_telegram_is_bot_from_username.sql": ("add_telegram_is_bot.sql",),
    "20260906_recreate_dashboard_matrix_aggregate_indexes.sql": ("add_media_items_ingest_path.sql",),
    "20260930_add_follow_edges_position.sql": ("add_follow_edges.sql",),
    "20261016_add_telegram_poll_voter_refresh.sql": ("add_telegram_phase1.sql",),
    "add_beeper_attachment_backfill_index.sql": ("add_beeper_shadow_tables.sql",),
    "add_beeper_liveness_ingested_network_index.sql": ("add_beeper_shadow_tables.sql",),
    "add_beeper_network_message_index.sql": ("add_beeper_shadow_tables.sql",),
    "add_browser_ingest_content_indexes.sql": ("add_browser_ingest_events.sql",),
    "add_hourly_ingestion_indexes.sql": ("add_media_kind_and_threads_fb_posts.sql", "add_x_and_community_posts.sql"),
    "add_media_items_instagram_tagged_indexes.sql": ("add_media_kind_and_threads_fb_posts.sql",),
    "add_x_profiles.sql": ("add_x_and_community_posts.sql",),
    "backfill_lemon8_tiktok_post_profile_stubs.sql": ("20260913_add_lemon8_post_owner_columns.sql",),
    "zz_add_facebook_profiles.sql": ("add_media_kind_and_threads_fb_posts.sql",),
}


def _ordered_migrations(
    directory: Path, dependencies: dict[str, tuple[str, ...]] | None = None,
) -> list[Path]:
    dependencies = MIGRATION_DEPENDENCIES if dependencies is None else dependencies
    paths = {path.name: path for path in directory.glob("*.sql")}
    ordered: list[Path] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise RuntimeError(f"Migration dependency cycle at {name}")
        visiting.add(name)
        for prerequisite in dependencies.get(name, ()) if name not in SKIP else ():
            if prerequisite not in paths or prerequisite in SKIP:
                raise RuntimeError(f"Migration {name} requires unavailable prerequisite {prerequisite}")
            visit(prerequisite)
        visiting.remove(name)
        visited.add(name)
        ordered.append(paths[name])

    for name in sorted(paths):
        visit(name)
    return ordered

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename    TEXT PRIMARY KEY,
    checksum    TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


async def _execute_migration(conn, name: str, body: str) -> None:
    if name == "fix_github_commits_unique_constraint.sql":
        # The base schema now includes this migration's composite constraint.
        # Keep its index intact, while still removing obsolete SHA-only keys.
        constraint = await conn.fetchrow("""
            SELECT c.contype::text AS contype, c.convalidated, c.condeferrable,
                   ARRAY(SELECT a.attname::text FROM unnest(c.conkey) WITH ORDINALITY k(attnum,pos)
                         JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum
                         ORDER BY k.pos) AS columns
            FROM pg_constraint c
            WHERE c.conrelid='public.github_commits'::regclass
              AND c.conname='unique_commit_repo_github'
        """)
        if constraint is not None:
            if (constraint["contype"] != "u" or not constraint["convalidated"]
                    or constraint["condeferrable"] or list(constraint["columns"]) != ["sha", "repo_id"]):
                raise RuntimeError("Existing unique_commit_repo_github has an unexpected definition")
            await conn.execute("""
                ALTER TABLE github_commits DROP CONSTRAINT IF EXISTS unique_platform_commit_github;
                ALTER TABLE github_commits DROP CONSTRAINT IF EXISTS github_commits_sha_key;
            """)
            return
    await conn.execute(body)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def apply_all(pool) -> dict:
    """Apply base schemas then pending migrations. Returns a summary dict.

    Idempotent and safe to call on every service startup.
    """
    summary = {"schemas": 0, "migrations_applied": [], "migrations_skipped": 0, "deferred": False}
    # Validate the entire order before acquiring a connection or applying DDL.
    migration_paths = _ordered_migrations(MIGRATIONS_DIR)

    async with pool.acquire() as conn:
        try:
            locked = await conn.fetchval("SELECT pg_try_advisory_lock(hashtext('unifiedcollector_migrate'))")
            if not locked:
                logger.info("Migration runner deferred: another instance is currently migrating.")
                summary["deferred"] = True
                return summary
        except Exception:
            logger.warning("Migration runner deferred: advisory lock check failed.", exc_info=True)
            summary["deferred"] = True
            return summary

        # DDL vs. the daily pg_dump: pg_dump holds AccessShareLock on EVERY table
        # for the whole dump (minutes). A migration's ACCESS EXCLUSIVE request would
        # queue behind it AND block all other traffic on that table behind the
        # migration — a self-inflicted multi-table stall. A short lock_timeout makes
        # DDL fail fast instead of piling up; a deferred migration is retried on the
        # next boot (idempotent + ledger-tracked). Reset on the way out so the
        # setting can't leak to the pooled connection's later users.
        lock_ms = int(os.getenv("MIGRATE_LOCK_TIMEOUT_MS", "10000"))
        try:
            # Use parameter binding for CodeQL, but keep the setting session-local.
            # asyncpg runs each statement in its own implicit transaction; using
            # set_config(..., true) would reset lock_timeout immediately after this
            # statement and let later DDL block behind pg_dump again.
            await conn.execute("SELECT set_config('lock_timeout', $1, false)", f"{lock_ms}ms")
        except Exception:  # pragma: no cover - defensive
            logger.debug("could not SET lock_timeout", exc_info=True)

        try:
            # Phase 0: required extensions. The live DB had these enabled by hand;
            # a clean boot must create them or DDL using vector()/gen_random_uuid()
            # fails ("type vector does not exist"). This is the P0 drift class.
            for ext in ("pgcrypto", "vector"):
                try:
                    await conn.execute(f"CREATE EXTENSION IF NOT EXISTS {ext}")
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning("Could not create extension %s: %s", ext, exc)

            # Ledger first so we can record migrations.
            await conn.execute(_LEDGER_DDL)

            # Phase 1: base schemas (idempotent, applied every run).
            if SCHEMAS_DIR.is_dir():
                for sql_file in sorted(SCHEMAS_DIR.glob("*.sql")):
                    try:
                        await conn.execute(sql_file.read_text(encoding="utf-8"))
                        summary["schemas"] += 1
                    except Exception as exc:
                        if _is_lock_timeout(exc):
                            logger.warning(
                                "Base schema %s deferred: lock_timeout (a long reader "
                                "like pg_dump holds table locks). Retrying next boot.",
                                sql_file.name,
                            )
                            summary["deferred"] = True
                            return summary  # defer the rest; boot continues normally
                        raise
                logger.info("Applied %d base schema file(s)", summary["schemas"])

            # Phase 2: incremental migrations (apply-once via ledger).
            applied = {
                r["filename"]: r["checksum"]
                for r in await conn.fetch("SELECT filename, checksum FROM schema_migrations")
            }

            if MIGRATIONS_DIR.is_dir():
                for sql_file in migration_paths:
                    name = sql_file.name
                    if name in SKIP:
                        summary["migrations_skipped"] += 1
                        continue

                    body = sql_file.read_text(encoding="utf-8")
                    checksum = _sha256(body)

                    if name in applied:
                        if applied[name] != checksum:
                            # An already-applied migration was edited on disk.
                            # Fail loudly — silently re-running could DROP data.
                            raise RuntimeError(
                                f"Migration drift: {name} was already applied with a "
                                f"different checksum (ledger={applied[name][:12]}, "
                                f"disk={checksum[:12]}). Edited an applied migration? "
                                f"Create a NEW migration instead of editing this one."
                            )
                        continue  # already applied, unchanged — skip

                    # Apply the migration in its own transaction so a failure
                    # rolls back cleanly and is not recorded as applied.
                    try:
                        async with conn.transaction():
                            await _execute_migration(conn, name, body)
                            await conn.execute(
                                "INSERT INTO schema_migrations (filename, checksum) "
                                "VALUES ($1, $2)",
                                name, checksum,
                            )
                    except Exception as exc:
                        if _is_lock_timeout(exc):
                            logger.warning(
                                "Migration %s deferred: lock_timeout (a long reader "
                                "like pg_dump holds table locks). Retrying next boot.",
                                name,
                            )
                            summary["deferred"] = True
                            break  # defer remaining migrations; boot continues
                        logger.error("Migration %s failed: %s", name, exc.__class__.__name__)
                        raise
                    summary["migrations_applied"].append(name)
                    logger.info("Applied migration: %s", name)
        finally:
            # Never let the migration lock_timeout leak to this pooled connection's
            # subsequent users.
            try:
                await conn.execute("SET lock_timeout = DEFAULT")
            except Exception:  # pragma: no cover - defensive
                logger.debug("could not reset lock_timeout", exc_info=True)
            try:
                await conn.execute("SELECT pg_advisory_unlock(hashtext('unifiedcollector_migrate'))")
            except Exception:
                pass

    if summary["migrations_applied"]:
        logger.info(
            "Migration runner: %d base schema(s), %d migration(s) applied, %d skipped",
            summary["schemas"], len(summary["migrations_applied"]),
            summary["migrations_skipped"],
        )
    return summary


async def apply_all_with_retry(pool, timeout_s: float = 300.0, poll_s: float = 2.0) -> dict:
    """Wait for a deferred :func:`apply_all` instead of booting on a stale ledger.

    ``apply_all`` returns early with ``deferred`` when another instance holds the
    advisory lock or DDL hit lock_timeout. Proceeding then races that instance's
    migration (tables appear underneath us mid-boot). Poll until a run completes;
    a lock held past ``timeout_s`` surfaces as a boot error the caller's retry
    loop can handle.
    """
    deadline = monotonic() + timeout_s
    while True:
        summary = await apply_all(pool)
        if not summary["deferred"]:
            return summary
        if monotonic() >= deadline:
            raise RuntimeError("migrations deferred too long")
        await asyncio.sleep(poll_s)


async def backfill_ledger_for_existing_db(pool) -> int:
    """One-time helper for an ALREADY-POPULATED database.

    The live production DB already has every migration's tables (they were
    applied by hand before this runner existed). Re-applying non-idempotent
    migrations like add_telegram_phase1.sql would DROP live data. This marks
    every non-SKIP migration as already-applied (recording current on-disk
    checksums) WITHOUT executing them, so the runner treats the existing DB
    as fully migrated.

    Returns the number of ledger rows inserted. Safe to run repeatedly.
    """
    inserted = 0
    async with pool.acquire() as conn:
        await conn.execute(_LEDGER_DDL)
        existing = {
            r["filename"]
            for r in await conn.fetch("SELECT filename FROM schema_migrations")
        }
        if MIGRATIONS_DIR.is_dir():
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                name = sql_file.name
                if name in SKIP or name in existing:
                    continue
                checksum = _sha256(sql_file.read_text(encoding="utf-8"))
                await conn.execute(
                    "INSERT INTO schema_migrations (filename, checksum) "
                    "VALUES ($1, $2) ON CONFLICT (filename) DO NOTHING",
                    name, checksum,
                )
                inserted += 1
    logger.info("Ledger backfill: marked %d existing migration(s) as applied", inserted)
    return inserted
