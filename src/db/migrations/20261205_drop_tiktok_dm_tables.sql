-- TikTok DM capture was retired 2026-11-05 and its rows purged; the operator
-- asked on 2026-12-05 to remove it completely. Drop the empty tables.
-- Instagram DMs keep flowing through the Beeper shadow tables (untouched).
DROP TABLE IF EXISTS tiktok_dm;
DROP TABLE IF EXISTS tiktok_dm_thread;
DROP TABLE IF EXISTS dm_probe_log;
DROP TABLE IF EXISTS dm_hook_heartbeat;
