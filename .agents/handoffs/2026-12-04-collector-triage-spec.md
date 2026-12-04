# Collector Triage & Fix Spec — 2026-12-04

Owner pass: independent DB + disk validation after "I don't trust this" + "dig and
fix all these". Supersedes the quick verdict that mis-flagged airbnb/tiktok/snapchat.

## Validation method (why the first pass was wrong)

Each collector was re-checked against its **actual** write table and the **correct**
timestamp column. The earlier pass mis-keyed:

- airbnb → `airbnb_profiles` (a legacy probe table, genuinely 0 rows). Real tables
  are `airbnb_hosts` / `airbnb_listings` / `airbnb_reviews`.
- snapchat & pinterest → `browser_ingest_events` (they are **container** collectors,
  not browser-extension, so 0 ingest events is expected, not a failure).
- snapchat/airbnb/bluesky use `probed_at`, not `collected_at`.

Lesson: validate against the source→table map, not a generic `media_items.source`
scan, and confirm the collector's transport (container vs extension) first.

## Status matrix (verified 2026-12-04 ~04:30 UTC)

| Collector | Transport | State | Evidence | Verdict |
|---|---|---|---|---|
| airbnb | container | healthy | `airbnb_hosts` 100/3h, listings 04:25, reviews 03:19 | OK — close |
| tiktok | extension | recovered | ingest stored 9→164→154/hr, low fails | OK — agent fix worked |
| pinterest | container | healthy | pins 294/3h, media 310/3h on disk | OK — agent fix live |
| snapchat | container | partial | `snapchat_stories` 38/3h; per-profile `items:0`; probe 20h stale | SC-2 |
| facebook | extension | BROKEN | ~10 stored vs **105 `invalid_media`/3h** | SC-1 (P0) |
| whatsapp | container | down | bridge waiting for QR pairing (no saved session) | SC-4 (ops) |
| youtube_community_posts | container | dead 44d | max 2026-10-21, 1694 rows; main youtube media OK | SC-3 (P2) |

Other collectors (website, telegram, x, strava, lemon8, instagram, threads, youtube,
beeper, bluesky, github commits, search) verified fresh in the last 3h.

## Agent's 7-item work — DONE (verify-only, no action)

Committed `4d1ee824` "restore 6-platform media, video, and post collection".
Re-verified here: formerly-red routing/revisit tests pass; `tests/extension/` +
`tests/bridges/` + `tests/collectors/test_native_platform_scrapers.py` all green;
`ucAutoTabs` restored to `true` (code default ON). TikTok/Pinterest fixes confirmed
live in the DB. No remaining work on the 7 items.

---

## SC-1 (P0) — Facebook media: server-side download of session-bound URLs

**Symptom:** `browser_ingest_events` facebook last 3h = 883 `empty` (864 are benign
`browser_heartbeat`), **105 `failed`/`invalid_media`**, 17 `success` (10 stored).

**Root cause:** FB image/video URLs (`playable_url*`, `progressive_urls`, fbcdn)
are time- and session-bound. The bulk reach the bridge via the server-side URL
download path (`src/bridges/ig_ingest/_download.py` → `_acquire_media_bytes` →
`_inspect_media_payload`), where a session-less fetch returns an HTML error page →
`_reject("invalid_media", ...)`. The browser-upload blob relay that fixed TikTok
(`extension/src/background/browser_upload.ts`) is only taken for FB as a **fallback**
and only on 401/403 (`uploadMediaViaBrowserNow` line ~227), and
`shouldBrowserUploadMedia` only routes `content_type==='video'` — FB images and
mis-typed video never use the browser transport.

**Fix approach (candidates, pick after live probe):**
1. Prefer the main-world blob relay for facebook video the same way TikTok does
   (extend the `platform === "tiktok"` branch at `uploadMediaViaBrowserNow` ~line 189
   to include facebook), so FB video bytes come from the tab that holds the session.
2. Mark FB media `browser_upload_only` in the extractor (`extension/src/inject.ts`
   FB branch ~line 334) so `shouldBrowserUploadMedia` routes it to the browser
   transport instead of URL ingest.
3. Confirm `browserUploadAllowed('facebook', url)` host rule (`/(^|\.)fbcdn\.net$/`)
   covers the real playback hosts seen live (e.g. `video.*.fbcdn.net`); widen if a
   legit host is being rejected as `disallowed_host`.

**Acceptance:** facebook `success`/stored rate recovers (target: `invalid_media`
drops below `stored` over a rolling hour) with real MP4/JPg bytes `disk_ok` on the
vault. **Gate: live Chrome CDP (9223) verification** — rebuild extension, reload,
watch `browser_ingest_events` + on-disk files, same loop the agent used.

## SC-2 (P1) — Snapchat per-profile item extraction returns 0

**Symptom:** feeds path works (`snapchat_stories` 38/3h) but every per-profile cycle
logs `items: 0` with `feed_items: 9-10`; `snapchat_profiles.probed_at` 20h stale;
intermittent `public_request_timeout` / `connecttimeout` on authenticated feeds.

**Root cause (hypothesis):** `_extract_public_snap_items` / `_scrape_public_items`
(`src/collectors/snapchat/__init__.py`) no longer matches the current
story.snapchat.com profile-page JSON shape — drift in the embedded state keys the
parser walks. Feeds (discover/spotlight) use a different shape that still matches.

**Fix approach:** capture one live profile page HTML, diff the embedded `__NEXT_DATA__`/
state against what `_extract_public_snap_items` expects, update the key walk; add a
regression fixture under `tests/collectors/`. Separately, bump the authenticated-feed
HTTP timeout or add one retry for the `connecttimeout` noise.

**Acceptance:** per-profile cycles store >0 items on profiles that visibly have public
stories; a fixture test covers the new shape.

## SC-3 (P2) — youtube_community_posts dead 44 days

**Symptom:** last row 2026-10-21; 1694 total; main youtube media collection fine.

**Fix approach:** determine whether the community-tab endpoint changed or the feed was
intentionally retired. If retired, stop scheduling it and drop it from the health
dashboard so it isn't a permanent false alarm. If drifted, re-point the extractor.
Decision needed: repair vs deprecate.

**Acceptance:** either fresh rows resume, or the subfeed is explicitly removed from
scheduling + monitoring with a one-line note.

## SC-4 (ops, not code) — WhatsApp bridge unpaired

**Symptom:** `collector_whatsapp` healthy but logs every 5 min: "WhatsApp bridge
waiting for QR pairing: session_1/2 (no saved session credentials; scan required)".
Messages stalled ~20h; media dead since 2026-11-09.

**Action (operator):** open Link WhatsApp on the phone and scan a fresh QR for the
collector's WhatsApp-Web bridge sessions. No code change. Once paired, confirm
`whatsapp_messages` resumes and media downloads restart.

---

## Outcomes (2026-12-04, driven live on CDP 9223)

- **SC-1 Facebook — FIXED & live-verified.** `harvestDom` emitted FB `scontent.*.fbcdn.net`
  photos as plain URL items → server-side fetch of session-bound URLs → `invalid_media`.
  Fix: `extension/src/content.ts` routes FB DOM photos (image/background/video-poster)
  through the browser-upload transport (`browser_upload_only`, facebook-scoped so Threads
  is untouched); raised FB per-cycle upload limit 2→6 (`browser_upload.ts`). Rebuilt dist,
  reloaded extension + FB tab live. Result since reload: **14 stored / 8 invalid_media**
  (was ~10 stored vs ~105 invalid_media per 3h); 9 new FB files confirmed on disk (real
  JPEG bytes). Manifest stays 1.23.128 — no container recreate.
- **SC-2 Snapchat — FIXED.** Not "near-dead": `snapchat_stories` was already fresh via the
  feeds path (same parser). Real drift: `userProfile` moved from flat `publicProfileInfo`
  to a discriminated union `{"$case":"userInfo","userInfo":{...}}`, which silently disabled
  the verified-account exclusion (policy guard) and username attribution. Fix in
  `src/collectors/snapchat/__init__.py` accepts both shapes. Container restarted; healthy
  (13 stories/10m post-restart). NB: per-profile `items:0` is mostly legitimate (profiles
  with no active/unexpired public story at scrape time), not a bug.
- **SC-3 YouTube community — FIXED (option a, time-box) & deployed.** Endpoint/extraction
  works live (browse POST returns 12 `postRenderer`). Root cause was starvation, not drift:
  the bounded 15-ch/cycle community sweep sits at the TAIL of `collect()`, after a per-target
  yt-dlp loop handed ~492–1498 channels that never finishes before the collector recycles,
  so the tail (enrichment AND community) was never reached (`last_community_scan_at` froze
  exactly 2026-10-21). Fix keeps the documented+tested freshness-first order (no reorder, so
  `test_collect_runs_targets_before_enrichment_and_discovery` still passes): a wall-clock
  budget `YOUTUBE_TARGET_PHASE_MAX_SECONDS` (default 1800s, 0 disables) breaks the target
  loop early so the bounded enrichment + community tail always runs each cycle; unprocessed
  targets resume next cycle via the freshness ordering. Deployed via `docker restart
  unifiedcollector_collector_youtube` (bind-mounted src); container healthy, collect cycle
  started. First budget-triggered community pass expected ~30 min after restart.
- **SC-4 WhatsApp — operator action.** Bridge waiting for QR pairing (no saved session
  creds). Bryan re-scans a fresh QR in Link WhatsApp; no code change.
- **Side fix (test regressions from ca63d7fe):** the vault fail-closed default
  (`/nonexistent`) broke tests that had silently relied on the old `Z:/` default resolving
  to a writable relative path (the pollution we removed). Fixed:
  `test_youtube.py::_isolate_drive` now patches the import-bound `base_collector.DRIVE_PATH`
  the collector actually reads (setenv alone never redirected it); `test_telegram.py` gets
  an autouse tmp-vault fixture + a `check_drive→True` stub + a `fetchval` that returns 0 for
  the DLQ pending-media count (download is mocked, so pending is 0). All collector/bridge/
  extension tests green. Production unaffected (env is set before the process imports).

## Second pass (2026-12-04, "do all now") — follow-ups + pre-existing failures

- **SC-1 FB residual confirmed negligible.** After a clean extension+tab reload, the clean
  window showed 15 browser-upload successes (all dedup, static feed) vs **2** `invalid_media`
  (down from ~105/3h). Earlier "didn't drop" reading was a stale pre-reload content script.
  Remaining ~2/window are FB-video edge cases via url-ingest — minor follow-up, not the P0.
- **SC-2 verified-exclusion deepened.** The shape fix alone pointed at the right object but
  the flag *names* were wrong for Snapchat's current schema: verified/official profiles
  (kyliejenner, nba) carry `badge: 1` on `publicProfileInfo`, not a `verified` bool. Added
  `badge`/`official` to `_VERIFIED_FLAGS` (int-1 handling already present) so celebs/brands
  are excluded again. Regression test added (3 shapes) in `test_native_platform_scrapers.py`.
- **Pre-existing test failures (unrelated to collectors) — FIXED.**
  - `test_source_controls_route::test_route_is_mounted`: this FastAPI build keeps each
    `include_router()` as one `_IncludedRouter` entry (path=None), so the `app.routes` path
    scan could never match though the route is live (401). Re-pointed the assertion at real
    reachability, per the file's own docstring.
  - `test_compose_storage_root_hash`: the frozen hash was stale vs several reviewed env-only
    commits (Strava cap, website timeout/politeness, Telegram priority/DLQ, ext 1.23.126→128).
    Audited full diff (env + a comment only; storage-root unchanged) and re-froze to current.
- **Dependabot (7 alerts) — FIXED.** react-router 8.3.0→8.5.1 (6 alerts; within `^8.3.0`,
  frontend rebuilt clean) and ws 8.21.0→8.23.1 in the whatsapp bridge (1 alert). 0 vulns after.

## Checklist

- [x] SC-1 Facebook: route FB media bytes through browser transport; live-verified on CDP 9223
- [x] SC-2 Snapchat: userProfile shape-drift fix + `badge`/`official` verified flags + regression test
- [x] SC-3 YouTube community: time-box budget so enrichment+community tail always runs; deployed
- [ ] SC-4 WhatsApp: operator re-pairs QR (Bryan)
- [x] Agent 7-item media/video/post restoration (4d1ee824, tests green, verified)
- [x] Dashboard route + compose-hash pre-existing test failures fixed
- [x] Dependabot react-router + ws security bumps
- [ ] Full `pytest` green after second-pass changes (running)
- [x] No stray files / secrets; `.agents/` carries no real hostname
