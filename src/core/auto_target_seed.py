"""Auto-find/auto-add collection targets from already-collected rows.

Bryan's rule (2026-12-14): every existing DB row is valid; targets
should be discovered from collected data, not hand-listed. This scans
social_users (+ follow_edges target usernames) for user-shaped sources
and inserts missing collection_targets rows, deduped against existing
(source, target_id/target_name), prioritized by source rank:
telegram/instagram/whatsapp/beeper/strava/tiktok first (messaging
sources are excluded below because their targets are chats, not users).
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Priority order supplied by operator 2026-12-14 (N3).
SOURCE_PRIORITY: dict[str, int] = {
    "instagram": 800,
    "strava": 500,
    "tiktok": 400,
    "threads": 300,
    "x": 300,
    "facebook": 300,
    "lemon8": 200,
    "github": 200,
    "youtube": 200,
}

_CANDIDATE_CTE = r"""
WITH users AS (
    SELECT COALESCE(NULLIF(btrim(su.platform_user_id), ''), btrim(su.username, '@')) AS target_id,
           btrim(su.username, '@') AS target_name,
           COALESCE(su.times_seen, 1) AS score
    FROM social_users AS su
    WHERE su.platform = $1
      AND su.username IS NOT NULL
      AND btrim(su.username, '@') ~ '^[A-Za-z0-9][A-Za-z0-9._-]{1,79}$'
),
edges AS (
    SELECT fe.target_username AS target_id,
           fe.target_username AS target_name,
           1 AS score
    FROM follow_edges AS fe
    WHERE fe.platform = $1
      AND fe.target_username IS NOT NULL
      AND fe.target_username ~ '^[A-Za-z0-9][A-Za-z0-9._-]{1,79}$'
),
combined AS (
    SELECT target_id, target_name, score FROM users
    UNION ALL
    SELECT target_id, target_name, score FROM edges
),
deduped AS (
    SELECT DISTINCT ON (target_id) target_id, target_name, score
    FROM combined
    WHERE target_id IS NOT NULL AND target_id <> ''
    ORDER BY target_id, score DESC
)
SELECT d.target_id, d.target_name
FROM deduped AS d
WHERE NOT EXISTS (
    SELECT 1 FROM collection_targets AS ct
    WHERE ct.source = $1
      AND (ct.target_id = d.target_id OR ct.target_name = d.target_name)
)
ORDER BY d.score DESC, d.target_id
LIMIT $3
"""

_COUNT_SQL = (
    "WITH cand AS (" + _CANDIDATE_CTE.split("SELECT d.target_id, d.target_name")[0] +
    " SELECT d.target_id FROM deduped AS d WHERE NOT EXISTS ("
    " SELECT 1 FROM collection_targets AS ct WHERE ct.source = $1"
    " AND (ct.target_id = d.target_id OR ct.target_name = d.target_name)) LIMIT $2)"
    " SELECT count(*)::int FROM cand"
)

_INSERT_SQL = (
    "WITH cand AS (" + _CANDIDATE_CTE.split("SELECT d.target_id, d.target_name")[0] +
    " SELECT d.target_id, d.target_name FROM deduped AS d WHERE NOT EXISTS ("
    " SELECT 1 FROM collection_targets AS ct WHERE ct.source = $1"
    " AND (ct.target_id = d.target_id OR ct.target_name = d.target_name))"
    " ORDER BY d.score DESC, d.target_id LIMIT $3),"
    " ins AS (INSERT INTO collection_targets (source, target_id, target_name, target_type,"
    " status, priority, metadata)"
    " SELECT $1, target_id, target_name, 'user', 'pending', $2,"
    " '{\"auto_seed\": true}'::jsonb FROM cand RETURNING 1)"
    " SELECT count(*)::int FROM ins"
)


async def run_auto_seed(pool: Any, *, dry_run: bool = False,
                        per_source_limit: int = 200) -> dict[str, int]:
    """Seed missing targets per source. Returns per-source counts."""
    counts: dict[str, int] = {}
    limit = max(1, int(per_source_limit))
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL statement_timeout = '120s'")
            for source, priority in SOURCE_PRIORITY.items():
                if dry_run:
                    n = await conn.fetchval(_COUNT_SQL, source, limit)
                else:
                    n = await conn.fetchval(_INSERT_SQL, source, priority, limit)
                counts[source] = int(n or 0)
    logger.info("auto_target_seed dry_run=%s counts=%s", dry_run, counts)
    return counts


__all__ = ["SOURCE_PRIORITY", "run_auto_seed"]
