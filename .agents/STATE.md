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
