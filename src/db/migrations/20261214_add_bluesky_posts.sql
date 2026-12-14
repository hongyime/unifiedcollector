-- Bluesky posts collected from author feeds (Phase 2 F2c, 2026-12-14).
-- Previously only profiles + post images were stored; post text/counts
-- had no table. Keyed by AT URI.
CREATE TABLE IF NOT EXISTS bluesky_posts (
    uri TEXT PRIMARY KEY,
    cid TEXT,
    did TEXT,
    handle TEXT,
    text TEXT,
    created_at TIMESTAMPTZ,
    indexed_at TIMESTAMPTZ,
    like_count INTEGER,
    repost_count INTEGER,
    reply_count INTEGER,
    quote_count INTEGER,
    embed JSONB,
    raw JSONB,
    collected_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_bluesky_posts_did_created
    ON bluesky_posts (did, created_at DESC);
