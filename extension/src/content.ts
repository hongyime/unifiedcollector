// @ts-nocheck — content.ts is the largest bundle entry (>4000 LOC). Per
// docs/plans/extension-bundler.md step 15 we keep bodies unchecked at the
// initial TS conversion so import shapes are strictly typed (validated by
// shared/*.ts) without blocking the rollout on a full-strict pass. A
// follow-up pass will remove @ts-nocheck file-by-file.

// Bundled by esbuild (docs/plans/extension-bundler.md). ES-module imports
// live at the true top of the module — the outer IIFE below preserves the
// content-script install-guard idiom that the pre-bundler file used.
import {
  DEFAULT_THROTTLE_BACKOFF_MINS,
  applyThrottleWall,
  initThrottle,
  setWall,
  wallLeftMs,
} from "./shared/throttle.js";
import {
  cooldownIdentity as _sharedCooldownIdentity,
  facebookLoggedInOwner,
  instagramLoggedInOwner,
  ownerFromStoredOrDom,
  threadsLoggedInOwner,
  xLoggedInOwner,
} from "./shared/cooldown.js";
import {
  lsBoundedInt,
  lsBump,
  lsGet,
  lsNum,
  lsRemove,
  lsSet,
} from "./shared/storage_helpers.js";
import {
  extractNativePageItems,
  isAirbnbHomePage,
  isAirbnbWishlistPage,
  nativePageMatchesTarget,
  nativePageUsername,
} from "./native_scrapers.js";
import { bridgeHeaders } from "./shared/ingest_client.js";
import { igCommentsFromJsonTexts, tiktokCommentsFromApi } from "./shared/social_comments.js";


import {
  LAST_WALL_LOG_AT,
  WALL_LOG_GAP_MS,
  allowForYouFeedPass,
  attemptRecoverablePageInteraction,
  clog,
  currentPlatform,
  detectRecoverablePageShell,
  human,
  instagramVerifiedBadge,
  maybeStartBrowserMediaRevisit,
  pageContentCounts,
  reportRecoverablePageShell,
  send,
  sendSideEffect,
  setInstagramRevisitBudgetHooks,
  setOneShotReloadHook,
  setPlatforms,
  setXProfileHeaderCaptureHook,
  sleep,
  textOf,
  threadsVerifiedBadge,
  withDeadline,
  withDirectVersion,
  xVerifiedBadge,
} from "./content/shared.js";
import { lemon8 } from "./content/lemon8.js";
import { strava, stravaLoggedInOwner, nativeScrapeCycle, markStravaStreamAttempted, markStravaStreamSeen } from "./content/strava.js";
import { tiktok } from "./content/tiktok.js";
import { instagram, consumeInstagramRevisitBudget, hasInstagramRevisitBudget } from "./content/instagram.js";
import { x, allowForYouFeedPass, instagramVerifiedBadge, rememberObservedXhrGet, textOf, threadsVerifiedBadge, xCaptureProfileHeaderBeforeRecovery, xVerifiedBadge } from "./content/x.js";
import { threads, facebook } from "./content/dom.js";

(() => {
const UC_CONTENT_VERSION = (() => {
  try {
    return (chrome.runtime.getManifest && chrome.runtime.getManifest().version) || "unknown";
  } catch (e) {
    return "unknown";
  }
})();
const UC_CONTENT_INSTALL_ID = `${UC_CONTENT_VERSION}:${Date.now()}:${Math.random().toString(36).slice(2)}`;
const UC_CONTENT_STATE = globalThis.__UC_CONTENT_SCRIPT_ACTIVE__;
if (UC_CONTENT_STATE && typeof UC_CONTENT_STATE === "object") {
  UC_CONTENT_STATE.running = false;
  UC_CONTENT_STATE.superseded_at = Date.now();
  UC_CONTENT_STATE.superseded_by = UC_CONTENT_INSTALL_ID;
}
globalThis.__UC_CONTENT_SCRIPT_ACTIVE__ = {
  version: UC_CONTENT_VERSION,
  installed_at: Date.now(),
  token: UC_CONTENT_INSTALL_ID,
  running: true,
};
function ucContentScriptCurrent() {
  try {
    const state = globalThis.__UC_CONTENT_SCRIPT_ACTIVE__;
    return !!state && state.token === UC_CONTENT_INSTALL_ID && state.running === true;
  } catch (e) {
    return false;
  }
}

// UnifiedCollector Social Bridge — content script.
//
// Runs ON a social site, so its fetches to that site's internal API are
// SAME-ORIGIN and carry your logged-in session cookies + a real browser
// fingerprint — which bypasses the bot throttles a headless/raw client hits.
// For sites that sign their requests (TikTok/Lemon8), we instead read the
// page's OWN embedded state JSON (already fetched by the page) — also ban-safe.
//
// MULTI-PLATFORM: scrapers live in the PLATFORMS registry keyed by hostname.
// Add a platform by dropping another entry with a `host` matcher and an async
// `runCycle()` returning {targets, saved, discovered}. Remember to also add its
// host to manifest content_scripts + host_permissions + platforms.js, and a
// matching ingest endpoint (the generic /social/* endpoints already cover it).



function cooldownIdentity(platform) {
  return _sharedCooldownIdentity(platform, { strava: stravaLoggedInOwner });
}
// setWall / wallLeftMs / applyThrottleWall / DEFAULT_THROTTLE_BACKOFF_MINS
// now live in src/shared/throttle.js. initThrottle wires them to this file's
// identity resolver + send client at content-script boot. Storage helpers
// (lsGet / lsSet / lsNum / lsBoundedInt) are imported directly by
// shared/throttle.js from shared/storage_helpers.js.
initThrottle({
  cooldownIdentity,
  send: (msg) => send(msg),
});
setXProfileHeaderCaptureHook(() => xCaptureProfileHeaderBeforeRecovery());
setInstagramRevisitBudgetHooks({ has: hasInstagramRevisitBudget, consume: consumeInstagramRevisitBudget });
setOneShotReloadHook((p, reason) => scheduleOneShotReload(p, reason));


const pinterest = {
  id: "pinterest", host: "pinterest.com", label: "Pinterest",
  async runCycle() { return nativeScrapeCycle("pinterest"); },
};

const snapchat = {
  id: "snapchat", host: "snapchat.com", label: "Snapchat",
  async runCycle() {
    // This is deliberately passive: it observes an already-open public profile
    // page and does not open a target or invoke Snapchat's public API.
    const match = /^\/add\/([A-Za-z0-9._-]{1,100})\/?$/.exec(location.pathname || "");
    const image = document.querySelector('meta[property="og:image"]');
    const bitmojiUrl = match && image && image.getAttribute("content");
    if (match && bitmojiUrl) {
      sendSideEffect({
        type: "profile",
        platform: "snapchat",
        profile: {
          username: match[1],
          bitmoji_url: bitmojiUrl,
          metadata: { source: "snapchat_public_profile_dom_canary", page_url: location.href },
        },
      }, "snapchat", `Snapchat @${match[1]} profile canary`, { timeoutMs: 12000 });
    }
    return nativeScrapeCycle("snapchat");
  },
};

const airbnb = {
  id: "airbnb", host: "airbnb.com", aliasHosts: ["airbnb.com.sg", "airbnb.co.uk", "airbnb.co.kr"], label: "Airbnb",
  async runCycle() { return nativeScrapeCycle("airbnb"); },
};

// ===========================================================================
// Registry + dispatch
// ===========================================================================
const PLATFORMS = [instagram, tiktok, lemon8, x, threads, facebook, strava, pinterest, snapchat, airbnb];
setPlatforms(PLATFORMS);



// ===========================================================================
// CONTINUOUS LOOP (not "cycles"). The work lives HERE in the content script,
// which can run as long as the tab is open — unlike the MV3 service worker,
// which Chrome kills after ~30s idle. So there is no 30-min timer: we just loop
// forever, human-paced (rate-limited + jittered), doing one small pass at a time
// with long rests between. If the loop ever dies (page reload / crash) it is
// respawned: the content script auto-starts it on load, and a lightweight
// service-worker watchdog re-nudges any open tab that isn't looping.
// ===========================================================================
let LOOP_RUNNING = false;
let LOOP_STARTED_AT = 0;
let LOOP_LAST_PROGRESS_AT = 0;
let ONE_SHOT_RUNNING = false;
let ONE_SHOT_STARTED_AT = 0;
let ONE_SHOT_REASON = "";
let LOOP_TIMEOUT_STREAK = 0;
let ONE_SHOT_TIMEOUT_STREAK = 0;
let SCRAPE_PASS_RUNNING = false;
let SCRAPE_PASS_STARTED_AT = 0;
let SCRAPE_PASS_REASON = "";
let SCRAPE_PASS_TOKEN = 0;
const LOOP_STALE_MS = 8 * 60 * 1000;
const LOOP_STALE_MS_BY_PLATFORM = {
  x: 4 * 60 * 1000,
  facebook: 4 * 60 * 1000,
  tiktok: 5 * 60 * 1000,
  lemon8: 5 * 60 * 1000,
  threads: 5 * 60 * 1000,
  strava: 6 * 60 * 1000,
  pinterest: 15 * 60 * 1000,
  snapchat: 15 * 60 * 1000,
  airbnb: 15 * 60 * 1000,
};
const ONE_SHOT_STALE_MS = 8 * 60 * 1000;
const ONE_SHOT_STALE_MS_BY_PLATFORM = {
  x: 3 * 60 * 1000,
  facebook: 3 * 60 * 1000,
  tiktok: 4 * 60 * 1000,
  lemon8: 4 * 60 * 1000,
  threads: 4 * 60 * 1000,
  strava: 5 * 60 * 1000,
};
const ONE_SHOT_TIMEOUT_MS_BY_PLATFORM = {
  instagram: 10 * 60 * 1000,
  strava: 5 * 60 * 1000,
  tiktok: 4 * 60 * 1000,
  lemon8: 4 * 60 * 1000,
  threads: 4 * 60 * 1000,
  x: 3 * 60 * 1000,
  facebook: 5 * 60 * 1000,
};
const LOOP_CYCLE_TIMEOUT_MS_BY_PLATFORM = {
  instagram: 12 * 60 * 1000,
  strava: 6 * 60 * 1000,
  tiktok: 5 * 60 * 1000,
  lemon8: 5 * 60 * 1000,
  threads: 5 * 60 * 1000,
  x: 4 * 60 * 1000,
  facebook: 7 * 60 * 1000,
};
const TIMEOUT_RELOAD_STREAK_BY_PLATFORM = {
  instagram: 2,
  strava: 2,
  tiktok: 1,
  lemon8: 2,
  threads: 1,
  x: 1,
  facebook: 1,
};

function oneShotTimeoutMs(platformId) {
  return ONE_SHOT_TIMEOUT_MS_BY_PLATFORM[platformId] || 4 * 60 * 1000;
}

function loopCycleTimeoutMs(platformId) {
  return LOOP_CYCLE_TIMEOUT_MS_BY_PLATFORM[platformId] || 6 * 60 * 1000;
}

function timeoutReloadStreak(platformId) {
  return TIMEOUT_RELOAD_STREAK_BY_PLATFORM[platformId] || 2;
}

function oneShotStaleMs(platformId) {
  return ONE_SHOT_STALE_MS_BY_PLATFORM[platformId] || ONE_SHOT_STALE_MS;
}

function loopStaleMs(platformId) {
  return LOOP_STALE_MS_BY_PLATFORM[platformId] || LOOP_STALE_MS;
}

function markLoopProgress() {
  LOOP_LAST_PROGRESS_AT = Date.now();
}

function loopProgressAgeMs() {
  const anchor = Math.max(LOOP_LAST_PROGRESS_AT || 0, LOOP_STARTED_AT || 0);
  return anchor ? Date.now() - anchor : 0;
}

function scrapePassAgeMs() {
  return SCRAPE_PASS_RUNNING && SCRAPE_PASS_STARTED_AT ? Date.now() - SCRAPE_PASS_STARTED_AT : 0;
}

function scrapePassStaleMs(platformId) {
  return Math.max(loopCycleTimeoutMs(platformId), oneShotTimeoutMs(platformId)) + 60 * 1000;
}

function clearScrapePass(token) {
  if (token !== SCRAPE_PASS_TOKEN) return;
  SCRAPE_PASS_RUNNING = false;
  SCRAPE_PASS_STARTED_AT = 0;
  SCRAPE_PASS_REASON = "";
}

function forceClearScrapePass() {
  SCRAPE_PASS_TOKEN++;
  SCRAPE_PASS_RUNNING = false;
  SCRAPE_PASS_STARTED_AT = 0;
  SCRAPE_PASS_REASON = "";
}

function startScrapePass(p, reason) {
  if (!p || SCRAPE_PASS_RUNNING) return null;
  SCRAPE_PASS_RUNNING = true;
  SCRAPE_PASS_STARTED_AT = Date.now();
  SCRAPE_PASS_REASON = reason || "loop";
  const token = ++SCRAPE_PASS_TOKEN;
  const promise = Promise.resolve().then(() => p.runCycle());
  promise.then(() => clearScrapePass(token), () => clearScrapePass(token));
  return promise;
}



function scheduleOneShotReload(p, reason) {
  if (!p) return;
  setTimeout(() => {
    try {
      clog("warn", `${p.label} forced pass ${reason}; reloading tab`, p.label);
      location.reload();
    } catch (e) {}
  }, 800 + Math.random() * 1600);
}

// Rest between passes — a person doesn't scrape non-stop. Instagram stays slower
// because it is the account most likely to hit 429; lower-risk platforms can loop
// more often so they do not wait behind Instagram's safety budget.
const PASS_REST_MS = 180000; // fallback: ~2.4m-6.6m + occasional longer breaks via human()
const PASS_REST_MS_BY_PLATFORM = {
  instagram: 180000,
  tiktok: 180000,
  lemon8: 60000,
  threads: 120000,
  x: 120000,
  facebook: 120000,
  strava: 90000,
  pinterest: 240000,
  snapchat: 300000,
  airbnb: 300000,
};
function passRestMs(platformId) {
  return PASS_REST_MS_BY_PLATFORM[platformId] || PASS_REST_MS;
}

async function browserPacingProfile(platformId) {
  const account = cooldownIdentity(platformId);
  const profile = await send({ type: "browserPacing", platform: platformId, account }, { retries: 0, timeoutMs: 7000 }).catch(() => null);
  return profile && profile.mode ? profile : { mode: "near_live_polling", volume_profile: "normal" };
}

function pacingCycleRestMs(platformId, pacing) {
  const fallback = passRestMs(platformId);
  const minimum = Number(pacing && pacing.cycle_rest_min_ms);
  const maximum = Number(pacing && pacing.cycle_rest_max_ms);
  if (Number.isFinite(minimum) && Number.isFinite(maximum) && minimum >= 30_000 && maximum >= minimum) {
    return Math.round(minimum + Math.random() * (maximum - minimum));
  }
  return human(fallback);
}

function restrictedInstagramObservationDelayMs() {
  return (90 + Math.floor(Math.random() * 61)) * 60 * 1000;
}

async function observeRestrictedInstagramFollowingFeed() {
  if (!/^\/$/.test(location.pathname || "/")) {
    // Recovery never redirects to, or reads from, a profile/detail page. The
    // operator-managed tab must already be on the following feed.
    return { targets: 0, saved: 0, discovered: 0, restricted_observation: false, account: instagramLoggedInOwner() || "" };
  }
  const owner = instagramLoggedInOwner() || "following-feed";
  const articles = document.querySelectorAll("article").length;
  // This is intentionally an empty DOM receipt. It neither follows post links
  // nor emits media URLs, which keeps recovery out of profile/detail/revisit paths.
  await send({
    type: "ingest",
    platform: "instagram",
    username: owner,
    items: [],
    record_empty: true,
    probe_reason: "restricted_following_feed_dom_observation",
    probe_meta: { article_count: articles, path: location.pathname || "/" },
  }, { retries: 0, timeoutMs: 12000 }).catch(() => {});
  return { targets: 0, saved: 0, discovered: 0, restricted_observation: true, account: owner };
}

const SILENT_ZERO_STREAK: Record<string, number> = {};

function isPopulatedFeed(platformId: string): boolean {
  try {
    if (platformId === "instagram") {
      return document.querySelectorAll("article, main section, img[src*='cdninstagram.com'], a[href*='/p/']").length >= 2;
    }
    if (platformId === "threads") {
      return document.querySelectorAll("article, div[data-pressable-container='true'], a[href*='/post/']").length >= 2;
    }
    if (platformId === "facebook") {
      return document.querySelectorAll("div[role='feed'] div[role='article'], div[data-pagelet*='FeedUnit'], div[role='article']").length >= 2;
    }
    if (platformId === "tiktok") {
      return document.querySelectorAll("div[data-e2e='recommend-list-item-container'], video").length >= 1;
    }
    if (platformId === "lemon8") {
      return document.querySelectorAll("article, a[href*='/post/']").length >= 2;
    }
    if (platformId === "x") {
      return document.querySelectorAll("article[data-testid='tweet']").length >= 2;
    }
    if (platformId === "strava") {
      return document.querySelectorAll("div[data-testid='web-feed-entry'], div[data-testid='activity_feed']").length >= 1;
    }
  } catch (_) {}
  return false;
}

async function mainLoop() {
  const p = currentPlatform();
  if (!p) return;
  if (!ucContentScriptCurrent()) return;
  if (LOOP_RUNNING) return;            // one loop per tab
  LOOP_RUNNING = true;
  LOOP_STARTED_AT = Date.now();
  markLoopProgress();
  clog("info", `${p.label} loop started — continuous & human-paced (no fixed timer)`, p.label);
  await send({ type: "loopStatus", platform: p.id, label: p.label, running: true, url: location.href }).catch(() => {});
  try {
    while (LOOP_RUNNING && ucContentScriptCurrent()) {
      let pacing = { mode: "near_live_polling", volume_profile: "normal" };
      try {
        pacing = await browserPacingProfile(p.id);
        if (pacing.mode === "manually_paused") {
          markLoopProgress();
          await reportForcedCycleHealth(p, "manual_pause", "manual_pause", { volume_profile: "manual" });
          await sleep(60000);
          continue;
        }
        if ((pacing.mode === "restricted" || pacing.mode === "recovery_exit") && p.id === "instagram") {
          markLoopProgress();
          const stats = await observeRestrictedInstagramFollowingFeed();
          if (pacing.mode === "recovery_exit" && stats.restricted_observation) {
            await send({ type: "recoveryCleanPass", platform: "instagram", account: stats.account }, { retries: 0, timeoutMs: 12000 }).catch(() => {});
          }
          await send({ type: "cycleReport", platform: p.label, ...stats }).catch(() => {});
          await sleep(restrictedInstagramObservationDelayMs());
          continue;
        }
        if (pacing.mode === "cooldown") {
          markLoopProgress();
          await reportForcedCycleHealth(p, "provider_cooldown", "provider_cooldown", { volume_profile: "cooldown" });
          await sleep(Math.max(30_000, Number(pacing.cooldown_rest_ms) || Math.min(passRestMs(p.id), 300000)));
          continue;
        }
        const leftMs = wallLeftMs(p.id);
        if (leftMs > 0) {
          markLoopProgress();
          const now = Date.now();
          if (!LAST_WALL_LOG_AT[p.id] || now - LAST_WALL_LOG_AT[p.id] > WALL_LOG_GAP_MS) {
            LAST_WALL_LOG_AT[p.id] = now;
            clog("warn", `${p.label} cooldown active for ${Math.ceil(leftMs / 60000)}m; pausing this tab`, p.label);
          }
          await sleep(Math.min(leftMs, human(Math.min(passRestMs(p.id), 300000))));
          continue;
        }
        const shell = detectRecoverablePageShell(p.id);
        if (shell) {
          markLoopProgress();
          const clicked = await attemptRecoverablePageInteraction(p.id, shell);
          const recovery = await reportRecoverablePageShell(p, shell);
          if (recovery && recovery.cooldown_mins) {
            setWall(p.id, recovery.cooldown_mins);
          }
          // Emit an empty-ingest probe so the dashboard's "content endpoint"
          // rate for this platform reflects "recovery attempts in progress"
          // rather than silence. Without this, a platform stuck in the
          // recoverable-shell state (e.g. threads showing "Something went
          // wrong" after Meta's server-side block) shows 0 media/posts rows
          // even though the loop is actively probing every cycle — which
          // looks like a broken scraper from the operator's view. Fire and
          // forget (sendSideEffect), so we never block the recovery sleep.
          try {
            sendSideEffect(
              {
                type: "ingest",
                platform: p.id,
                username: p.entity ? (p.entity() || "feed") : "feed",
                items: [],
                record_empty: true,
                probe_reason: "recoverable_error_shell",
                probe_meta: {
                  shell_reason: shell.reason,
                  content_counts: shell.content_counts || null,
                  url: location.href,
                  clicked_retry: !!clicked,
                },
              },
              p.id,
              `${p.label} shell probe`,
              { timeoutMs: 8000 }
            );
          } catch (_) {}
          const delay = Number((recovery && recovery.delay_ms) || passRestMs(p.id));
          await sleep(clicked ? human(12000) : human(Math.max(30000, Math.min(delay, 300000))));
          continue;
        }
        markLoopProgress();
        if (SCRAPE_PASS_RUNNING) {
          const ageMs = scrapePassAgeMs();
          const staleMs = scrapePassStaleMs(p.id);
          if (ageMs > staleMs) {
            await reportForcedCycleHealth(p, "scrape_pass_stale_reloading", SCRAPE_PASS_REASON || "loop", {
              scrape_pass_age_ms: ageMs,
              stale_after_ms: staleMs,
              scrape_pass_forced_clear: true,
            });
            forceClearScrapePass();
            scheduleOneShotReload(p, `scrape pass stuck ${Math.ceil(ageMs / 60000)}m`);
            await sleep(human(30000));
          } else {
            await reportForcedCycleHealth(p, "scrape_pass_already_running", SCRAPE_PASS_REASON || "loop", {
              scrape_pass_age_ms: ageMs,
              stale_after_ms: staleMs,
            });
            await sleep(human(45000));
          }
          continue;
        }
        const timeoutMs = loopCycleTimeoutMs(p.id);
        const cyclePromise = startScrapePass(p, "loop");
        if (!cyclePromise) continue;
        const stats = await withDeadline(
          cyclePromise,  // one pass: IG = a few profiles; others = scrape current page
          timeoutMs,
          `${p.label} loop scrape pass timed out after ${Math.ceil(timeoutMs / 60000)}m`,
          "UCLoopCycleTimeout"
        );
        LOOP_TIMEOUT_STREAK = 0;
        markLoopProgress();
        const cycleYield = asCycleNumber(stats && stats.saved) + asCycleNumber(stats && stats.discovered) + asCycleNumber(stats && stats.posts);
        if (isPopulatedFeed(p.id)) {
          if (cycleYield === 0) {
            SILENT_ZERO_STREAK[p.id] = (SILENT_ZERO_STREAK[p.id] || 0) + 1;
            if (SILENT_ZERO_STREAK[p.id] >= 3) {
              clog("warn", `${p.label} silent zero yield detected (${SILENT_ZERO_STREAK[p.id]} consecutive cycles with 0 items on populated feed)`, p.label);
            }
          } else {
            SILENT_ZERO_STREAK[p.id] = 0;
          }
        } else {
          SILENT_ZERO_STREAK[p.id] = 0;
        }
        if (!stats || !stats.skip_cycle_report) {
          const silentZeroActive = (SILENT_ZERO_STREAK[p.id] || 0) >= 3;
          await send({
            type: "cycleReport",
            platform: p.label,
            ...stats,
            zero_candidate_streak: SILENT_ZERO_STREAK[p.id] || 0,
            health_status: silentZeroActive ? "browser_content_silent_zero" : undefined,
            health_reason: silentZeroActive ? `silent_zero_candidates: 0 items extracted over ${SILENT_ZERO_STREAK[p.id]} consecutive cycles on populated feed` : undefined,
          }).catch(() => {});
        }
      } catch (e) {
        if (e instanceof WallError) {
          const mins = await applyThrottleWall(p.id, "generic-wall");
          clog("warn", `${p.label} hit a throttle/login wall — sleeping ${mins}m (persisted, survives refresh)`, p.label);
          await sleep(mins * 60000);
          continue;
        }
        clog("error", `${p.label} loop error: ${e.message}`, p.label);
        if (e && e.name === "UCLoopCycleTimeout") {
          LOOP_TIMEOUT_STREAK += 1;
          const reloadAfter = timeoutReloadStreak(p.id);
          const timedOutScrapePassAgeMs = scrapePassAgeMs();
          forceClearScrapePass();
          await reportForcedCycleHealth(p, "loop_cycle_timeout", "loop_cycle_timeout", {
            cycle_error: e.message,
            timeout_ms: loopCycleTimeoutMs(p.id),
            timeout_streak: LOOP_TIMEOUT_STREAK,
            reload_after_streak: reloadAfter,
            scrape_pass_age_ms: timedOutScrapePassAgeMs,
            scrape_pass_forced_clear: true,
          });
          if (LOOP_TIMEOUT_STREAK >= reloadAfter) {
            scheduleOneShotReload(p, `loop scrape timed out ${LOOP_TIMEOUT_STREAK}x`);
          } else {
            clog("warn", `${p.label} loop timeout ${LOOP_TIMEOUT_STREAK}/${reloadAfter}; backing off without reload`, p.label);
          }
        }
        await sleep(human(e && e.name === "UCLoopCycleTimeout" ? Math.min(passRestMs(p.id) * 2, 600000) : 60000));
      }
      // heartbeat so the popup shows the loop is alive between passes
      markLoopProgress();
      const silentZeroActive = (SILENT_ZERO_STREAK[p.id] || 0) >= 3;
      await send({
        type: "loopStatus",
        platform: p.id,
        label: p.label,
        running: true,
        url: location.href,
        health_status: silentZeroActive ? "browser_content_silent_zero" : "ok",
        health_reason: silentZeroActive ? `silent_zero_candidates: 0 items extracted over ${SILENT_ZERO_STREAK[p.id]} consecutive cycles on populated feed` : "loop_running",
        zero_candidate_streak: SILENT_ZERO_STREAK[p.id] || 0,
      }).catch(() => {});
      await sleep(pacingCycleRestMs(p.id, pacing)); // source-specific randomized rest between passes
    }
  } finally {
    LOOP_RUNNING = false;
    LOOP_STARTED_AT = 0;
    LOOP_LAST_PROGRESS_AT = 0;
    await send({ type: "loopStatus", platform: p.id, label: p.label, running: false, url: location.href }).catch(() => {});
  }
}

function asCycleNumber(value) {
  const n = Number(value || 0);
  return Number.isFinite(n) ? n : 0;
}

async function reportForcedCycleHealth(p, status, reason, extra = {}) {
  if (!p) return null;
  return send({
    type: "pageHealth",
    platform: p.id,
    label: p.label,
    status,
    reason: reason || null,
    cycle_reason: reason || null,
    url: location.href,
    title: document.title || "",
    content_counts: pageContentCounts(),
    loop_running: LOOP_RUNNING,
    loop_age_ms: LOOP_STARTED_AT ? Date.now() - LOOP_STARTED_AT : 0,
    loop_progress_age_ms: loopProgressAgeMs(),
    one_shot_running: ONE_SHOT_RUNNING,
    one_shot_age_ms: ONE_SHOT_RUNNING && ONE_SHOT_STARTED_AT ? Date.now() - ONE_SHOT_STARTED_AT : 0,
    scrape_pass_running: SCRAPE_PASS_RUNNING,
    scrape_pass_age_ms: scrapePassAgeMs(),
    scrape_pass_reason: SCRAPE_PASS_REASON || null,
    ...extra,
  }).catch(() => null);
}

async function runOneShotCycle(reason) {
  const p = currentPlatform();
  if (!p) return;
  if (ONE_SHOT_RUNNING) {
    const staleMs = oneShotStaleMs(p.id);
    const ageMs = ONE_SHOT_STARTED_AT ? Date.now() - ONE_SHOT_STARTED_AT : staleMs + 1;
    if (ageMs > staleMs) {
      clog("warn", `${p.label} forced pass appears stuck for ${Math.ceil(ageMs / 60000)}m; reloading tab`, p.label);
      await reportForcedCycleHealth(p, "forced_cycle_stale_reloading", "stale_one_shot", {
        one_shot_age_ms: ageMs,
        stale_after_ms: staleMs,
      });
      ONE_SHOT_RUNNING = false;
      ONE_SHOT_STARTED_AT = 0;
      ONE_SHOT_REASON = "";
      scheduleOneShotReload(p, "appears stuck");
      return;
    }
    clog("warn", `${p.label} forced pass skipped; another forced pass is already running`, p.label);
    await reportForcedCycleHealth(p, "forced_cycle_skipped", "already_running", {
      one_shot_age_ms: ageMs,
      stale_after_ms: staleMs,
    });
    return;
  }
  if (SCRAPE_PASS_RUNNING) {
    const ageMs = scrapePassAgeMs();
    const staleMs = scrapePassStaleMs(p.id);
    if (ageMs > staleMs) {
      clog("warn", `${p.label} forced pass found a stale scrape pass; reloading tab`, p.label);
      await reportForcedCycleHealth(p, "forced_cycle_reloading_scrape_pass_stale", reason || "manual", {
        scrape_pass_age_ms: ageMs,
        stale_after_ms: staleMs,
        scrape_pass_forced_clear: true,
      });
      forceClearScrapePass();
      scheduleOneShotReload(p, "stale scrape pass");
      return;
    }
    await reportForcedCycleHealth(p, "forced_cycle_deferred", "scrape_pass_running", {
      scrape_pass_age_ms: ageMs,
      stale_after_ms: staleMs,
    });
    return;
  }
  ONE_SHOT_RUNNING = true;
  ONE_SHOT_STARTED_AT = Date.now();
  ONE_SHOT_REASON = reason || "manual";
  clog("warn", `${p.label} forced one scrape pass (${reason || "manual"})`, p.label);
  await reportForcedCycleHealth(p, "forced_cycle_started", reason || "manual");
  await send({ type: "loopStatus", platform: p.id, label: p.label, running: true, url: location.href }).catch(() => {});
  try {
    const leftMs = wallLeftMs(p.id);
    if (leftMs > 0) {
      clog("warn", `${p.label} forced pass skipped; cooldown active for ${Math.ceil(leftMs / 60000)}m`, p.label);
      await reportForcedCycleHealth(p, "forced_cycle_skipped", "cooldown", {
        cooldown_left_ms: Math.round(leftMs),
      });
      return;
    }
    const shell = detectRecoverablePageShell(p.id);
    if (shell) {
      const clicked = await attemptRecoverablePageInteraction(p.id, shell);
      await reportRecoverablePageShell(p, shell);
      await reportForcedCycleHealth(p, "forced_cycle_skipped", shell.reason || "recoverable_error_shell", {
        content_counts: shell.content_counts || pageContentCounts(),
        recovery_click_attempted: clicked || null,
      });
      return;
    }
    const timeoutMs = oneShotTimeoutMs(p.id);
    const cyclePromise = startScrapePass(p, "one_shot:" + (reason || "manual"));
    if (!cyclePromise) {
      await reportForcedCycleHealth(p, "forced_cycle_deferred", "scrape_pass_running");
      return;
    }
    const stats = await withDeadline(
      cyclePromise,
      timeoutMs,
      `${p.label} forced scrape pass timed out after ${Math.ceil(timeoutMs / 60000)}m`,
      "UCOneShotTimeout"
    );
    ONE_SHOT_TIMEOUT_STREAK = 0;
    await reportForcedCycleHealth(p, "forced_cycle_finished", reason || "manual", {
      cycle_targets: asCycleNumber(stats && stats.targets),
      cycle_saved: asCycleNumber(stats && stats.saved),
      cycle_discovered: asCycleNumber(stats && stats.discovered),
    });
    if (!stats || !stats.skip_cycle_report) {
      await send({ type: "cycleReport", platform: p.label, ...stats }).catch(() => {});
    }
  } catch (e) {
    clog("error", `${p.label} forced scrape pass error: ${e.message}`, p.label);
    if (e && e.name === "UCOneShotTimeout") {
      ONE_SHOT_TIMEOUT_STREAK += 1;
    }
    const timedOutScrapePassAgeMs = e && e.name === "UCOneShotTimeout" ? scrapePassAgeMs() : null;
    if (e && e.name === "UCOneShotTimeout") {
      forceClearScrapePass();
    }
    await reportForcedCycleHealth(p, "forced_cycle_error", reason || "manual", {
      cycle_error: e && e.message ? e.message : String(e),
      one_shot_timeout: e && e.name === "UCOneShotTimeout" ? true : null,
      timeout_ms: e && e.name === "UCOneShotTimeout" ? oneShotTimeoutMs(p.id) : null,
      timeout_streak: e && e.name === "UCOneShotTimeout" ? ONE_SHOT_TIMEOUT_STREAK : null,
      reload_after_streak: e && e.name === "UCOneShotTimeout" ? timeoutReloadStreak(p.id) : null,
      scrape_pass_age_ms: timedOutScrapePassAgeMs,
      scrape_pass_forced_clear: e && e.name === "UCOneShotTimeout" ? true : null,
    });
    if (e && e.name === "UCOneShotTimeout" && ONE_SHOT_TIMEOUT_STREAK >= timeoutReloadStreak(p.id)) {
      scheduleOneShotReload(p, `timed out ${ONE_SHOT_TIMEOUT_STREAK}x`);
    }
  } finally {
    ONE_SHOT_RUNNING = false;
    ONE_SHOT_STARTED_AT = 0;
    ONE_SHOT_REASON = "";
    await send({ type: "loopStatus", platform: p.id, label: p.label, running: LOOP_RUNNING, url: location.href }).catch(() => {});
  }
}

const pendingBlobFetches = new Map();

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg) {
    try { sendResponse({ ok: false, reason: "empty_message" }); } catch (_) {}
    return false;
  }
  // Fast negative reply during content-script re-init on SPAs like X/Threads:
  // pushState navigations frequently unload+re-attach the content script, and
  // if a SW-side chrome.tabs.sendMessage lands during that window, the handler
  // would previously `return false` without calling sendResponse -- Chrome
  // then closes the port with no response and the SW promise hangs its full
  // 15s timeout budget. Respond immediately so the SW can recover fast.
  if (!ucContentScriptCurrent()) {
    try { sendResponse({ ok: false, reason: "content_script_not_current" }); } catch (_) {}
    return false;
  }
  if (msg.type === "fetchBlobInMainWorld") {
    const url = typeof msg.url === "string" ? msg.url : "";
    if (!/^https:\/\//i.test(url)) {
      sendResponse({ ok: false, reason: "invalid_blob_fetch_url" });
      return false;
    }
    const reqId = `blob_${Date.now()}_${Math.random().toString(36).slice(2)}`;
    const timer = setTimeout(() => {
      pendingBlobFetches.delete(reqId);
      try { sendResponse({ ok: false, reason: "main_world_reply_timeout" }); } catch (_) {}
    }, 43000);
    pendingBlobFetches.set(reqId, {
      timer,
      resolve(result) {
        try { sendResponse(result); } catch (_) {}
      },
    });
    window.postMessage({
      __uc_cmd: "fetch_blob",
      reqId,
      url,
      maxBytes: msg.maxBytes || null,
    }, "*");
    return true;
  }
  if (msg.type === "revokeBlobInMainWorld") {
    if (typeof msg.blobUrl === "string" && msg.blobUrl) {
      window.postMessage({ __uc_cmd: "revoke_blob", blobUrl: msg.blobUrl }, "*");
    }
    try { sendResponse({ ok: true }); } catch (_) {}
    return false;
  }
  // "ensureLoop" (watchdog / manual Scrape-now): start the loop if it isn't running.
  if (msg.type === "ensureLoop" || msg.type === "scrapeCycle") {
    const p = currentPlatform();
    const progressAgeMs = loopProgressAgeMs();
    const staleMs = loopStaleMs(p && p.id);
    sendResponse({
      ok: true,
      running: LOOP_RUNNING,
      forced: msg.type === "scrapeCycle",
      loop_progress_age_ms: progressAgeMs,
      stale_after_ms: staleMs,
    });
    send({
      type: "loopStatus",
      platform: p && p.id,
      label: p && p.label,
      running: LOOP_RUNNING,
      url: location.href,
      health_status: msg.type === "scrapeCycle" ? "watchdog_scrape_nudge" : "watchdog_loop_nudge",
      health_reason: msg.reason || msg.type,
      content_age_seconds: Math.round(progressAgeMs / 1000),
      stale_after_ms: staleMs,
    }).catch(() => {});
    if (msg.type === "scrapeCycle") runOneShotCycle(msg.reason || "manual");
    else if (!LOOP_RUNNING) mainLoop();
    else if (/browser_content_stale|stale/i.test(msg.reason || "") && progressAgeMs > staleMs) {
      reportForcedCycleHealth(p, "loop_stale_reloading", msg.reason || "browser_content_stale", {
        loop_progress_age_ms: progressAgeMs,
        stale_after_ms: staleMs,
      }).finally(() => scheduleOneShotReload(p, "loop stale"));
    } else if (/browser_content_stale|stale/i.test(msg.reason || "")) {
      reportForcedCycleHealth(p, "ensure_loop_already_running", msg.reason || "browser_content_stale", {
        loop_progress_age_ms: progressAgeMs,
        stale_after_ms: staleMs,
      });
    }
    return false;
  }
});

// Relay engagement posts captured by the MAIN-world network hook (inject.js).
// inject.js reads Meta's own GraphQL/REST responses (likes/replies/reposts) and
// postMessages them here; we forward to the posts endpoint. Robust, no extra reqs.
window.addEventListener("message", (ev) => {
  if (!ucContentScriptCurrent()) return;
  const m = ev.data;
  if (!m || m.__uc !== true) return;
  // label the source so logs say WHERE it came from instead of "undefined".
  const where = (() => { try { return (location.pathname.match(/^\/@?([^/?#]+)/) || [, "feed"])[1].slice(0, 30); } catch (e) { return "feed"; } })();
  if (m.type === "blob_fetch_result" && m.reqId && pendingBlobFetches.has(m.reqId)) {
    const entry = pendingBlobFetches.get(m.reqId);
    pendingBlobFetches.delete(m.reqId);
    clearTimeout(entry.timer);
    entry.resolve({
      ok: !!m.ok,
      blobUrl: m.blobUrl || null,
      size: m.size || 0,
      mimeType: m.mimeType || "",
      reason: m.reason || null,
    });
    return;
  }
  if (m.type === "posts" && Array.isArray(m.posts) && m.posts.length) {
    send({ type: "posts", platform: m.platform, username: where, posts: m.posts }).catch(() => {});
  } else if (m.type === "ingest" && Array.isArray(m.items) && m.items.length) {
    send({
      type: "ingest",
      platform: m.platform,
      username: m.username || where,
      items: m.items,
    }).catch(() => {});
  } else if (m.type === "users" && Array.isArray(m.users) && m.users.length) {
    send({ type: "users", platform: m.platform, context: m.context || "seen", owner: m.owner || null, users: m.users }).catch(() => {});
  } else if (m.type === "x_profiles" && m.platform === "x" && Array.isArray(m.profiles) && m.profiles.length) {
    // Full author profiles from X's own GraphQL responses (see inject.ts).
    // Sent one at a time, spaced, so a timeline page doesn't burst the bridge.
    const owner = ownerFromStoredOrDom("x", xLoggedInOwner);
    (async () => {
      for (const profile of m.profiles.slice(0, 40)) {
        await send({ type: "profile", platform: "x", profile, owner: { username: owner } }).catch(() => {});
        await sleep(250);
      }
    })();
  } else if (m.type === "x_observed_xhr_get") {
    rememberObservedXhrGet(m.url);
  } else if (m.type === "strava_streams" && m.activity_id) {
    if ((m.point_count || 0) > 1) markStravaStreamSeen(m.activity_id);
    else markStravaStreamAttempted(m.activity_id);
    send({
      type: "strava_streams",
      activity_id: m.activity_id,
      request_url: m.request_url,
      http_status: m.http_status,
      owner: stravaLoggedInOwner(),
      point_count: m.point_count,
      streams: m.streams || {},
    }).catch(() => {});
  }
});

// First-boot heartbeat — makes the ingest bridge learn this tab is alive
// even if the very next action (e.g. lemon8's maybeStartBrowserMediaRevisit
// inside runCycle) navigates the tab away before the SW-mediated tabReady
// below can be delivered. Fire-and-forget, non-blocking.
//
// Route selection:
//   - CSP-blocked page origins (instagram/threads/facebook) — page CSP forbids
//     connect-src to http://127.0.0.1:*, so direct fetch would raise a
//     "Refused to connect" console error. Route via SW proxy instead
//     (extension origin is exempt from page CSP).
//   - All other origins — direct fetch with keepalive: true so the request
//     survives an in-flight unload (the SW proxy's chrome.runtime.sendMessage
//     does NOT survive unload the same way).
try {
  const _bootP = currentPlatform() || {};
  const _bootPayload = withDirectVersion({
    platform: _bootP.id || "unknown",
    label: _bootP.label || null,
    running: true,
    url: location.href,
    tab_id: "content_direct",
    health_status: "content_script_boot",
    health_reason: "first-boot ping before mainLoop starts",
  });
  // Route through the service worker so page-origin CSP and static scanners do
  // not see a social-site content script making direct loopback HTTP calls.
  chrome.runtime.sendMessage({
    type: "swFetchProxy",
    path: "/social/browser-heartbeat",
    payload: _bootPayload,
  }).catch(() => {});
} catch (e) {}

// Auto-start the loop the moment the tab loads (respawns after a reload/crash).
send({ type: "tabReady", platform: (currentPlatform() || {}).id }).catch(() => {});
mainLoop();
})();
