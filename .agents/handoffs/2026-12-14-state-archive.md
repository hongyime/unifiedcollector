# STATE archive 2026-12-14 (moved from STATE.md to stay under size cap)

ROUND 7 (2026-12-11, uncommitted working tree): Threads cadence up
(collection_schedules interval 6h->1h + browser rotation 30m->10m in live
common.env; runs 3/40min after, media uplift pending extension harvests).
Telegram health: pool 5->16 + health timeout 90s in compose, and worker
_mark_source_healthy is now bounded (30s) with the watchdog progress marker
advanced only on success — source_health telegram unstuck (10:42Z -> fresh);
intermittent single health-report timeouts remain under bursts. Pinterest
"0 media" was a drained pending queue (0 eligible), not a download bug;
native scrape failures are Playwright timeouts, now classified instead of
opaque "error". Airbnb now downloads listing photos + host avatars to
media_items (was URL-only); Bluesky now downloads profile avatars (draining
5,171 backlog at 10/cycle) + bounded author-feed post images (was
profile-only, zero media). Strava profile photos now backfilled for all
athletes (10,661 URLs were stored, none downloaded; 10/cycle via
download_media). Secondary-feed audit: youtube_transcripts dead since
2026-12-10 08:21Z — yt-dlp subtitle path now gets bot-wall/invalid-cookie
responses ("no VTT" was misleading at INFO); candidates also picked
<48h-old videos that rarely have captions yet. Code now marks those
failed/bot_wall_or_invalid_cookies at WARNING and requires >48h-old videos;
the underlying rotated YouTube SID needs a browser re-login (operator).
SpiderFoot idle is by design: RECON_ALLOWLIST empty, ALLOW_UNSCOPED=0, and
spider_queue/recon_targets have no pending work (3,006 blocked). Strava
verified: GPS streams, activity photos, kudos, comments, segments/efforts,
followers/following all fresh; profile photos were the one URL-only gap (now
fixed). WhatsApp still awaiting operator QR re-pair (both bridges
awaiting_scan, no media since 2026-11-09).

ROUND 8 (2026-12-11): Instagram tagged_in triage complete. Forward path
(already live from b49e2f04) verified on both GraphQL and REST paths:
217 rows / 16 tagged accounts / 95 taggers, all with platform_post_id,
0 duplicate triples. Fixes: self-pairs (tagger == tagged) now skipped in
extension addTaggedIn and save_ig_tagged_in (6 existing self-loop rows
deleted); rows missing tagger_user_id now dropped at ingest (NULL would
defeat the unique key). Backfill: new bounded PASS 3 sweep in the IG
cycle — 3 not-yet-deep-scanned tracked profiles/cycle, tagged-only (no
media re-download), resumable via chrome.storage.local cursor
(uc_ig_tagged_backfill_done, also marked by PASS 2 deep visits), same
15s pacing + WallError throttle as PASS 2. Backfill universe: 762
profiles have tagged media but only 16 accounts had pairs pre-sweep.

ROUND 9 (2026-12-12, committed + deployed): Extension CORS + tab
proliferation. Bridge sent no ACAO (allowlist unset) and TikTok/Meta CSP
+ Chrome LNA refuse page-context fetches to 127.0.0.1 before CORS;
isolated-world probes (CDP + scripting.executeScript) prove every
platform direct fetch fails (LocalNetworkAccessPermissionDenied / CSP).
Fix: bridge reflects https:// + chrome-extension:// origins and always
sends Allow-Private-Network (secret still gates all non-health routes,
live-verified 401); content fallback is SW-proxy-first everywhere (direct
= last resort only), removing console CORS/CSP errors. Dashboard :8700
CORS allows chrome-extension://[a-p]+ (preflight was 400; now 200+ACAO,
evil origins still rejected). Tabs: ungrouped tabs made the group hint
null and tabs.create spawn stray windows; canonicalScraperWindowId()
pins creation (incl. popup control tab) to the main CDP window. Live:
1 window, tabBudget ok:true violations:[], extension reloaded + tabs
hard-refreshed 6/6, control tab reopened after reload (Chrome closes
extension pages on reload). Agent rule: never create CDP pages/tabs
when testing (no /json/new, no MCP new_page on :9223) — attach to
existing targets/SW only; earlier accumulation was agent CDP/MCP pages
plus windowless tabs.create. chrome-daily-recycle.timer = backstop.
Tests: dashboard + bridge + extension pass (pytest exit 0).
Hook: scripts/hooks/pre-commit installed via core.hooksPath (executable
bit fixed in 6fc4b971) and extended to sync ALL version spots on bump
(manifest, inject.ts, package.json/lock, compose expected-version,
frozen compose hash, dist build); live bump to 1.23.130 done through it.

