# CURRENT TASK (2026-12-05): Fix all masked secondary-feed failures

Full brief: `.agents/handoffs/2026-12-05-masked-feed-triage.md`.

FIXED + deployed this session (containers restarted 2026-12-05 ~01:10 UTC):
- `d5ce577e` youtube transcripts/comments: root cause was NOT 429 — yt-dlp
  --skip-download + vault cookies aborted rc=1 "Requested format is not
  available" before writing .vtt/.info.json. Added --ignore-no-formats-error.
- `97cbf4ee` strava_activity_comments: author nested at comment.athlete.id;
  parser read flat athleteId -> 0 rows ever. New parse_activity_comment().
- `90319ea4` snapchat highlights/spotlights: Snapchat profile pages dropped
  __NEXT_DATA__ (~12-01); extractor returned [] for all. JSON-LD fallback.
  Note: the old producers were mostly verified celebs, now excluded by policy
  (04a1242a), so expect a low but non-zero rate.
- Earlier: `a4237e7e` youtube community || enrichment; NordVPN split-tunnel.

ALSO FIXED (commits pending tests at time of writing; see git log):
- instagram_comments: extension harvests the server-rendered first comments
  page from /p/ pages the revisit loop already loads (zero extra requests);
  bridge links comments across post-key shapes (bare pk vs pk_owner) and
  stubs a missing post (ON CONFLICT DO NOTHING). LIVE: rows 2026-12-05.
- tiktok_comments: one GET /api/comment/list/ per video page (skipped when
  walled). LIVE: first rows ever 2026-12-05, all linked to tiktok_posts.
- telegram_message_locations: backfill query timed out (seq scan 98s > 60s
  pool timeout); ORDER BY partial-index key -> 50ms. Runs once per container
  start (realtime mode blocks after), so it drains at restart/04:00 recycle.

OPEN FOR BRYAN (not changed — ban-risk trade-offs):
- IG extension loop is ~100% media detail-revisits; per-profile deep pass
  (profiles/tagged/follow graph) has not run since 2026-09-07. Also ~464
  duplicate re-uploads/24h vs 55 new saves from revisits.
- whatsapp: SC-4 QR re-pair (operator action).

VERIFY NEXT: youtube_transcripts/comments + strava_activity_comments fresh
rows after their next enrichment/page-scrape cycles; snapchat_highlights
(depends on non-verified public producers being revisited).

---

# 2026-12-03 Completed: 6-Platform Media/Video & Post Collection Restoration

## Completed 2026-12-03: TikTok, Instagram, Threads, X, Facebook, Pinterest
- **Extension message routing (`extension/src/background.ts`)**: Fixed fast-path synchronous `sendResponse` branch to `return false` (line 252) while keeping async router slow-path `return true` (line 870). Re-verified `popup.html -> SW` `getPlatforms` (12 platforms) and `diagnostics` (`ok: true`) live in Chrome CDP (`v1.23.128`).
- **TikTok (`extension/src/inject.ts`, `content.ts`, `background/browser_upload.ts`)**: Implemented main-world `blob:` URL relay (`fetch_blob` -> `blob_fetch_result` -> SW `fetchBlobViaMainWorld` + `revoke_blob`, 256 MiB cap) for TikTok and 401/403 fallback; merged `fetchTikTokFollowingFeed` media into `sink`; guarded `detailVisitKey` bounce-back during active revisits; prioritized video/exact-revisit upload candidates (`prioritizeBrowserUploadCandidates`). Live-verified TikTok MP4 uploads (`7711663513760042247_video` 448 KB, `7709452887436348680_video` 4.98 MB previously `http_403` -> `completed`, `disk_ok: True`).
- **Instagram (`extension/src/content.ts`)**: Raised `ucIgRevisitHourlyCap` default/max to `11/hr`; extracted carousel `video_versions` + `image_versions2` from `<script type="application/json">` in `collectIgEmbeddedPostMedia`; fixed `markBrowserMediaRevisitItems` and `finishBrowserMediaRevisit` so carousel photos no longer consume video upload budget and falsely mark revisits completed when videos are `deferred_upload_budget`; cleaned 66 `uq_media_source_sha256` duplicate pending rows. Live-verified carousel `C_AvOkNSzFf` + `Da47JfMmJJm` multi-MP4 ingestion (9.5 MB across 4 videos + 15 photos).
- **Threads (`extension/src/content.ts`)**: Moved `browserMediaRevisitKey` state from full 5.24 MB page `localStorage` into `chrome.storage.local` via async helpers; backfilled 968 `missing_revisit_url` and reset 36 `browser_storage_unavailable` queue rows. Live-verified 9 `browser_media_revisit_queue` Threads revisits completed in 30m with zero `browser_storage_unavailable` errors.
- **X (`extension/src/inject.ts`)**: Updated `tweetFrom`/`userFrom` to read `core.screen_name` with `legacy.screen_name` fallback and replaced `/timeline/status/<id>` fallback with `https://x.com/i/status/<id>`. Live-verified 51 photos + 3 videos (82.5 MB, real author attribution like `SoonShengLiang`, `MKBHD`) and `posts` ingestion.
- **Facebook (`extension/src/inject.ts`, `content.ts`, `src/bridges/ig_ingest/_posts.py`)**: Stripped `for (;;);` / NDJSON framing in `harvestText`, raised `scan` max depth to 32 with `WeakSet` cycle guard for Relay JSON, decoded base64 `feedback:<pfbid>`, extracted `videoDeliveryResponseResult.progressive_urls` / `playable_url*` + SSR `<script type="application/json">`, excluded `/stories/` links from `harvestFacebookPosts`, and added scroll-to-top recovery. Live-verified 6 FB MP4 videos (45.9 MB) + `pfbid0` `likes_count` rows and stopped Story tile false-positives.
- **Pinterest (`src/collectors/pinterest/__init__.py`)**: Added `_download_pending_pin_media()` (upgrading to `/originals/` with `image_url` fallback, respecting `owner_verified='true'` / verified-exclusion, `write_atomic_artifact` + `insert_media_item`) and `#` fragment stripping in `_scrape_public_page`. Live-verified 3 `/originals/` pins stored on disk (`disk_ok: True`).
- **`ucAutoTabs` restored**: Temporarily set `ucAutoTabs: false` during 6-platform live verification and **restored `ucAutoTabs: true`** in `chrome.storage.local`.
- **Container restart note**: Host sandbox blocks `docker` CLI, so `ig_ingest` (for `_posts.py` `COALESCE` upsert) and `collector_pinterest` (for `_download_pending_pin_media`) have updated source files mounted at `/app/src` and need a container restart/recycle (`docker compose restart ig_ingest collector_pinterest` or 04:00 recycle) to load into running Python memory.
- **Verification**: `pytest tests/extension/ tests/bridges/ tests/collectors/test_authenticated_feeds.py tests/collectors/test_native_platform_scrapers.py -q` -> 275 passed; `node extension/esbuild.config.mjs` built all 6 `dist/` entries; `python3 -m py_compile` passed on modified Python files.

## Fixed: extension CORS errors on TikTok media (2026-12-03 earlier)
Root cause: `extension/src/background/browser_upload.ts:41-48`
(`tiktokBrowserUploadHostAllowed`) allowlists `v*-webapp*.tiktok.com` and
`sf16-website-login.neutral.ttwstatic.com`, but `manifest.json` host_permissions
only granted `https://www.tiktok.com/*`.
Fix: added `https://*.tiktok.com/*` and `https://sf16-website-login.neutral.ttwstatic.com/*`
to `manifest.json` `host_permissions` plus the main-world `blob:` URL relay above. Running v1.23.128.

## Tabs closing by themselves (not a bug)
`ensureScraperTabsOpen` (background/tab_selection.ts:582) removes every tab for
any platform outside the current resident rotation (`BROWSER_RESIDENT_TAB_LIMIT`).
Paused temporarily with `ucAutoTabs: false` during live testing; restored `ucAutoTabs: true`.
Caveat: `runStartupRecovery(force:true)` on extension reload bypasses that flag.

## FIXED 2026-12-03: options page "Background worker unreachable"
`background.ts` message listener answered the slow-path switch from inside an
`(async () => { ... sendResponse(...) })()` IIFE with `return false` (line 870).
Fix: fast-path synchronous replies `return false` (line 252); async slow-path router `return true` (line 870).
Verified post-reload from `popup.html`: `getPlatforms` returns 12 platforms, `diagnostics` returns `ok: true`.

## VAULT PATH: two locations, one is stale
Real vault (live, mounted as `/vault`):
`/media/seagatefatgreenNADD046Gunified/unifiedcollector`
Stale leftover: `/media/sg-ultra/unifiedcollector` (4.7G, nothing newer than
2026-11-18). Auditing the stale path makes downloads look dead when they are
fine. Always read the mount: `docker inspect <c> --format '{{range .Mounts}}...'`.

## Lemon8 needs no login (confirmed 2026-12-03)
3715 posts / 4706 profiles, 26161 media items (1154 MB), last media 0.0h ago
with zero session cookie. Public scrape path works.

## Remaining known-broken (out of scope for this pass)
- whatsapp: `HTTP 503 bridge_unpaired` -> bridge needs re-pairing, media blocked (excluded from this pass).

## HAZARD: rewriting Chrome Preferences wipes extension chrome.storage.local
Deleting and recreating the extension entry in
`~/.config/chrome-collector/Default/Preferences` (done earlier chasing the
content-script injection problem) cleared the extension's `chrome.storage.local`,
including `uc_bridge_secret`. Result: every bridge POST returned 401
(`bridge_auth_middleware`, middleware.py:148-161 — fails closed) and nothing was
stored, while the extension still looked healthy.

Restore: set `uc_bridge_secret` in extension storage to the bridge container's
`BRIDGE_SHARED_SECRET`. Verify by sha256 fingerprint on both sides, never by
printing the value. `ingestBase`/`controlBase` can stay unset (defaults
127.0.0.1:8765 / :8700 in shared/ingest_client.ts:20-21).

Symptom to watch for: bridge access log full of `401` with the extension
reporting no errors of its own.

## Stack resumed 2026-12-03 (verified)
Order: postgres+redis+rabbitmq -> wait healthy -> bridges/core -> collectors.
All 35 containers healthy. One transient asyncpg `TimeoutError` in the scheduler
during cold start (whole stack hitting a warming postgres); self-cleared, 0
recurrences after.

Post-fix evidence:
- `POST /social/ingest-upload-binary` -> 200 (the CDN media path that was CORS-blocked)
- bridge last 60s: 38 requests, all 200, zero 401
- strict CORS/host-permission errors in extension log: 0
- fresh rows in 10 min: tiktok_posts 8 following + 8 profile, instagram_posts 2

Open issue (unrelated): X/Twitter tab reports `try_again_empty_state`, extension
schedules its own reload (attempt 2/3). Self-healing, left alone.

## Operator pause state (how to resume)
- Collectors: whole docker stack stopped, including `unifiedcollector_postgres`.
  Resume: start postgres first, then the rest.
- Extension scraping: 24h throttle wall per platform in page localStorage
  (`uc_wall_<platform>`, `uc_paused_by_operator`). Delete those keys to resume early.
- Extension tab management: `ucAutoTabs=false` in chrome.storage.local.

## Login verification method (use this, not DOM probes)
DOM selector probes gave wrong answers repeatedly. Authoritative check is the
Chrome cookie store (`~/.config/chrome-collector/Default/Cookies`; names and
hosts are readable without decrypting values): 10/11 logged in, Lemon8 missing.
Logins are cookie-backed, so they survive extension reloads and tab closures.

---

# 2026-12-02 TikTok API extraction fix

## Current task
Fix TikTok post collection by extracting posts from TikTok's `/api/following/item_list/` API endpoint instead of the now-empty embedded state, and verify posts are saved with `collection_surface = 'following'`.

## Progress
- Added `fetchTikTokFollowingFeed()` function to extract from TikTok API
- Added early API extraction before blocking checks in content.ts
- Added `collection_surface` to TikTok posts INSERT in `_posts.py`
- Added debug logging in bridge
- Built extension

## Verified ✓
- API extraction code works: fetched 7 posts from `/api/following/item_list/`
- Posts saved to database with `collection_surface = 'following'`
- Bridge endpoint `/social/posts` accepts TikTok posts correctly

## Verified ✓
- API extraction code works: fetched posts from `/api/following/item_list/`
- Posts saved to database with `collection_surface = 'following'`
- Bridge endpoint `/social/posts` accepts TikTok posts correctly

## CORRECTION 2026-12-03 — content scripts ARE auto-injecting (prior diagnosis was WRONG)
The 2026-12-02 claim "content scripts NOT auto-injecting" + the
`cdp_content_injector.py` workaround were based on a FALSE NEGATIVE.

The content script runs in Chrome's **isolated world**. The verification used
(`window.__UC_CONTENT_SCRIPT_ACTIVE__` via main-world `Runtime.evaluate`) reads
the MAIN world and is ALWAYS null even when the script is healthy and collecting.
That false signal is what caused the misdiagnosis across sessions.

Evidence (live, 2026-12-02 ~23:4x UTC, port 9223):
- CDP execution-context enumeration on tiktok.com/following shows a context
  named "UnifiedCollector Bridge" (type=isolated) → `{version:"1.23.127",
  running:true}` = the real content script, healthy. A SECOND stray copy in the
  DEFAULT/main world (version "unknown", because `chrome.runtime.getManifest()`
  is unavailable in the main world) was the DUPLICATE left by the prior session's
  manual CDP injection — it self-clears on the next tab reload.
- `browser_ingest_events` (unifiedcollector_postgres): continuous heartbeats +
  posts/media success across tiktok/x/facebook/instagram/strava/threads within
  the last ~5 min. Collection is fully live via the auto-injected content script.

Post-extension-reload gap is already handled by `extension/src/background.ts`:
`onInstalled`/`onStartup` → `runStartupRecovery(..., refreshTabs:true)` reloads
scraper tabs so Chrome re-injects into the isolated world (correct MV3 pattern).

## Actions taken 2026-12-03
- DELETED orphaned `src/core/cdp_content_injector.py` (never imported anywhere;
  built on the false premise; was untracked / never committed).
- Added a belt-and-suspenders SW-side re-injection safety net:
  `extension/src/background/content_injection.ts` →
  `ensureContentScriptsInjected()`, wired into the ALARM watchdog in
  `background.ts` (before `ensureLoops`). It probes each open scraper tab's
  ISOLATED world for the liveness flag and, only if absent, re-injects
  `dist/content.js` via `chrome.scripting.executeScript` into the DEFAULT
  (isolated) world — reload-free. NEVER main world. Safe because the bundle is
  a self-contained IIFE and content.ts's supersede guard stops stale instances.
- Rebuilt the extension bundle (`node esbuild.config.mjs`) — background.js +
  content.js regenerated.
- Bumped manifest 1.23.127 → **1.23.128** and SYNCED the versions the static
  test ties together (`extension/package.json`, `package-lock.json`,
  `docker/docker-compose.yml` UC_EXTENSION_EXPECTED_VERSION x3). These were
  stranded at 1.23.126 by the prior session, so that test was already red.
  `tests/extension/test_extension_bundle_static.py` now GREEN (60 passed).
- Cleared the stray MAIN-world duplicate content-script instances left by the
  prior manual injection (strava/facebook/instagram done; tiktok already gone;
  x/lemon8/threads never had one). Real isolated-world scripts untouched.
- Janitorial: removed 54 `__pycache__` dirs, 14 stale `.playwright-mcp` console
  logs, `.pytest_cache`, `.ruff_cache` (all gitignored, regenerable).
- Do NOT add Python/main-world CDP injection — it creates duplicate collectors.

## DEPLOY PENDING (needs Bryan / normal recycle)
The manifest bump ships via the extension's own `maybeAutoReloadExtension`, but
the running dashboard/bridge containers still hold the OLD
`UC_EXTENSION_EXPECTED_VERSION=1.23.126` env until recreated. Recreate those
containers (docker compose up) to deploy 1.23.128, or let the daily recycle pick
it up. I did NOT restart production containers.

## FLAG — vault path misconfig (real data, do NOT delete)
An untracked `./Z:/unifiedcollector/...` tree exists IN the repo (youtube
sidecars, a tiktok state file, media dirs; ~132K, dated Dec 1). REPO_MAP.md
documents the intended vault as `z:/unifiedcollector` mounted read-write. On
this Linux host a `z:/`-style path is being treated as a RELATIVE path, so a
collector wrote vault output into `./Z:/...` inside the repo instead of the
real mount. This is misplaced COLLECTED DATA — find the env/config pointing the
vault at a `z:/` path, fix it to the real mount, relocate the data, then remove
the stray dir. Left in place pending that fix.

## Committed + pushed to main 2026-12-03 (Bryan: "commit everything on main")
- 38b7612f feat(tiktok): collection_surface + API following-feed extraction
- 4593429c feat(extension): content-script re-injection safety net (v1.23.128)
- e5613e52 chore(repo): docs → docs/, gitignore legacy Z:/
- Docs AUDIT/PRD/STANDARDS/POLICY/REPO_MAP MOVED into docs/ (force-added;
  docs/ is gitignored by convention, curated files force-added). README tree
  updated. Root keeps README/LICENSE/CONTRIBUTING/SECURITY/NOTICE.

## STILL OPEN (needs Bryan / infra)
- Recreate dashboard/bridge containers to deploy v1.23.128 (env still 1.23.126
  until recreate); or let the daily recycle do it.
- Legacy z:/ vault default: set COLLECTOR_DRIVE_PATH / COLLECTOR_VAULT_ROOT /
  MEDIA_BASE to the real external HDD mount for host-side runs (or change the
  Linux defaults off `Z:/...` in vault.py/drive_check.py/tombstone_missing_media.py
  — left unchanged per the read-only-infra rule). Then relocate ./Z:/ data off
  the repo and delete the stray tree (now gitignored, not deleted = real data).

## Files modified
- `/extension/src/content.ts` - Added `fetchTikTokFollowingFeed()`, early API extraction
- `/extension/dist/content.js` - Built extension
- `/src/bridges/ig_ingest/_posts.py` - Added `collection_surface` to INSERT
- `/src/bridges/ig_ingest/routes/generic.py` - Added debug logging

---

# 2026-12-01 Follow-up session
