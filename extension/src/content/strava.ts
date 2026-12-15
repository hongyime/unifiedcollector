// @ts-nocheck — Strava route capture driver (extracted from content.ts, split phase 2).
import {
  DEFAULT_THROTTLE_BACKOFF_MINS,
  applyThrottleWall,
  initThrottle,
  setWall,
  wallLeftMs,
} from "../shared/throttle.js";
import {
  cooldownIdentity as _sharedCooldownIdentity,
  facebookLoggedInOwner,
  instagramLoggedInOwner,
  ownerFromStoredOrDom,
  threadsLoggedInOwner,
  xLoggedInOwner,
} from "../shared/cooldown.js";
import {
  lsBoundedInt,
  lsBump,
  lsGet,
  lsNum,
  lsRemove,
  lsSet,
} from "../shared/storage_helpers.js";
import {
  extractNativePageItems,
  isAirbnbHomePage,
  isAirbnbWishlistPage,
  nativePageMatchesTarget,
  nativePageUsername,
} from "../native_scrapers.js";
import { bridgeHeaders } from "../shared/ingest_client.js";
import { igCommentsFromJsonTexts, tiktokCommentsFromApi } from "../shared/social_comments.js";
import {
  BROWSER_MEDIA_REVISIT_PLATFORMS,
  CAPTURE,
  DEFAULT_DIRECT_SEND_TIMEOUT_MS,
  DEFAULT_SEND_TIMEOUT_MS,
  DIRECT_FETCH_CSP_BLOCKED,
  DIRECT_INGEST_BASE,
  DIRECT_SEND_TIMEOUT_MS_BY_TYPE,
  FOLLOW_SWEEP_TTL_MS,
  INTIMATE_MAX_POST_LIKES,
  INTIMATE_MAX_PROFILE_FOLLOWERS,
  LAST_PAGE_HEALTH_REPORT,
  LAST_WALL_LOG_AT,
  PAGE_HEALTH_REPORT_GAP_MS,
  PAGE_RECOVERY_ENABLED,
  RECOVERABLE_PAGE_SHELL_PATTERNS,
  RETRYABLE_SEND_TIMEOUT_TYPES,
  SEND_TIMEOUT_MS_BY_TYPE,
  WALL_LOG_GAP_MS,
  _xProfileHeaderCaptureHook,
  armBrowserRevisitWatchdog,
  attemptRecoverablePageInteraction,
  autoScroll,
  browserMediaRevisitKey,
  browserMediaRevisitPageMatches,
  browserMediaRevisitUrlOk,
  browserRevisitTabId,
  browserRevisitTabState,
  cappedHuman,
  clearBrowserMediaRevisitState,
  clog,
  collectFollowHandlesFromDom,
  compactCount,
  compactSample,
  countValue,
  creatorExcludedByIntimateProfile,
  currentBrowserMediaRevisit,
  currentPlatform,
  deadlineError,
  deepCollectMedia,
  deepCollectUsers,
  deferNavigationForForcedRecovery,
  detectRecoverablePageShell,
  detectRecoverableUrlShell,
  directFallbackRequest,
  directFetchAllowed,
  directHeartbeatPayload,
  directPlatform,
  directSendFallback,
  directSendTimeoutMs,
  elementLooksTooSmall,
  embeddedPostExceedsEngagementLimit,
  fetchJson,
  findRecoverablePageActionButton,
  finishBrowserMediaRevisit,
  forcedRecoveryMode,
  hasExplicitVerifiedFlag,
  hasTikTokMerchantFlag,
  hasVerifiedCreator,
  hasVisibleTikTokMerchantTag,
  hasVisibleVerifiedBadge,
  hsleep,
  human,
  imageLooksTooSmall,
  imageUrlsFromElement,
  inferCollectionSurface,
  jitter,
  makeSink,
  markBrowserMediaRevisitItems,
  maybeStartBrowserMediaRevisit,
  maybeSweepFollowGraph,
  objectCount,
  pageContentCounts,
  postEngagementExceedsLimit,
  recoverablePageActionIsSafe,
  reportBrowserRecoveryProbe,
  reportRecoverablePageShell,
  saveBrowserMediaRevisitState,
  send,
  sendBrowserMediaRevisitResult,
  sendSideEffect,
  sendTimeoutMs,
  setPlatforms,
  setXProfileHeaderCaptureHook,
  shuffle,
  sleep,
  switchXHostForRecoverableShell,
  trySwFetchProxy,
  urlId,
  urlsFromCssValue,
  videoUrlsFromElement,
  visiblePageText,
  withDeadline,
  withDirectVersion,
} from "./shared.js";

// ===========================================================================
// Strava route capture driver
// ===========================================================================
// This never calls Strava stream APIs directly. It asks the local bridge for one
// prioritized missing-route activity, opens the normal Strava activity page, and
// lets inject.js passively capture Strava's own route-stream response.
export const STRAVA_ROUTE_NAV_MIN_MS = 4 * 60 * 1000;
export const STRAVA_ROUTE_NAV_MAX_WAIT_MS = 10 * 60 * 1000;
export const STRAVA_ROUTE_VISIT_TTL_MS = 6 * 60 * 60 * 1000;
export const STRAVA_STREAM_SEEN_TTL_MS = 10 * 60 * 1000;
export const STRAVA_STREAM_ATTEMPT_TTL_MS = 12 * 60 * 1000;

export function stravaActivityIdFromLocation() {
  const m = location.pathname.match(/^\/activities\/(\d+)(?:[/?#]|$)/);
  return m ? m[1] : "";
}

export function stravaLoggedInOwner() {
  const owner = ownerFromStoredOrDom("strava", () => {
    const root = document.querySelector("header, nav, #global-header, .global-header");
    if (!root) return "";
    const links = Array.from(root.querySelectorAll('a[href^="/athletes/"]'));
    for (const link of links) {
      const href = String(link.getAttribute("href") || "");
      const m = href.match(/^\/athletes\/(\d+)(?:[/?#]|$)/);
      if (m) return m[1];
    }
    return "";
  });
  return owner || "extension";
}

export async function stravaQueueNext(excludeId = "") {
  const q = await send({
    type: "getStravaRouteQueue",
    limit: 2,
    owner: stravaLoggedInOwner(),
  }).catch(() => null);
  if (!q || q.ok === false) return { queue: q, item: null };
  const items = Array.isArray(q.items) ? q.items : [];
  const item = items.find((it) => String(it.platform_activity_id || "") !== String(excludeId || "")) || null;
  return { queue: q, item };
}

export function stravaStreamSeenKey(activityId) {
  return "uc_strava_stream_seen_" + String(activityId || "");
}

export function stravaStreamAttemptKey(activityId) {
  return "uc_strava_stream_attempt_" + String(activityId || "");
}

export function markStravaStreamAttempted(activityId) {
  if (!activityId) return;
  lsSet(stravaStreamAttemptKey(activityId), String(Date.now()));
}

export function markStravaStreamSeen(activityId) {
  if (!activityId) return;
  markStravaStreamAttempted(activityId);
  lsSet(stravaStreamSeenKey(activityId), String(Date.now()));
}

export function stravaStreamRecentlySeen(activityId) {
  const seenAt = lsNum(stravaStreamSeenKey(activityId));
  return seenAt && Date.now() - seenAt < STRAVA_STREAM_SEEN_TTL_MS;
}

export function stravaStreamRecentlyAttempted(activityId) {
  const attemptedAt = lsNum(stravaStreamAttemptKey(activityId));
  return attemptedAt && Date.now() - attemptedAt < STRAVA_STREAM_ATTEMPT_TTL_MS;
}

export function stravaStreamPointCount(streams) {
  try {
    if (Array.isArray(streams)) {
      const row = streams.find((s) => s && (s.type === "latlng" || s.name === "latlng" || s.key === "latlng"));
      return Array.isArray(row && row.data) ? row.data.length : 0;
    }
    const raw = streams && streams.latlng;
    if (Array.isArray(raw)) return raw.length;
    if (raw && Array.isArray(raw.data)) return raw.data.length;
  } catch (e) {}
  return 0;
}

export async function captureStravaStreamsDirect(activityId) {
  if (!activityId || stravaStreamRecentlySeen(activityId) || stravaStreamRecentlyAttempted(activityId)) return false;
  const qs = [
    "latlng", "time", "altitude", "distance", "heartrate",
    "cadence", "watts", "velocity_smooth", "grade_smooth",
  ].map((s) => "stream_types%5B%5D=" + encodeURIComponent(s)).join("&");
  const requestUrl = `/activities/${encodeURIComponent(activityId)}/streams?${qs}`;
  try {
    const resp = await fetch(requestUrl, {
      credentials: "include",
      cache: "no-store",
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    if (resp.status === 401 || resp.status === 403 || resp.status === 429) {
      markStravaStreamAttempted(activityId);
      await send({
        type: "strava_streams",
        activity_id: activityId,
        request_url: requestUrl,
        http_status: resp.status,
        owner: stravaLoggedInOwner(),
        streams: {},
        point_count: 0,
      }).catch(() => {});
      clog("warn", `activity ${activityId}: route stream HTTP ${resp.status}`, "strava");
      return false;
    }
    const streams = await resp.json().catch(() => null);
    const pointCount = stravaStreamPointCount(streams);
    if (pointCount < 2) {
      markStravaStreamAttempted(activityId);
      await send({
        type: "strava_streams",
        activity_id: activityId,
        request_url: requestUrl,
        http_status: resp.status,
        owner: stravaLoggedInOwner(),
        streams: streams || {},
        point_count: pointCount,
      }).catch(() => {});
      clog("warn", `activity ${activityId}: no route points in browser stream`, "strava");
      return false;
    }
    markStravaStreamSeen(activityId);
    await send({
      type: "strava_streams",
      activity_id: activityId,
      request_url: requestUrl,
      http_status: resp.status,
      owner: stravaLoggedInOwner(),
      streams,
      point_count: pointCount,
    });
    clog("info", `activity ${activityId}: route ${pointCount} point(s) captured`, "strava");
    return true;
  } catch (e) {
    markStravaStreamAttempted(activityId);
    clog("warn", `activity ${activityId}: route stream fetch failed`, "strava");
    return false;
  }
}

export const strava = {
  id: "strava", host: "www.strava.com", label: "Strava",
  async recordActivityPage(activityId) {
    const key = "uc_strava_route_seen_" + activityId;
    const last = lsNum(key);
    if (Date.now() - last < STRAVA_ROUTE_VISIT_TTL_MS) return false;
    lsSet(key, String(Date.now()));
    await send({
      type: "stravaRouteVisit",
      activity_id: activityId,
      url: location.href,
      owner: stravaLoggedInOwner(),
      status: "page_loaded",
    }).catch(() => {});
    return true;
  },
  nextAllowedAt() {
    const nextAt = lsNum("uc_strava_route_next_at");
    if (nextAt && nextAt - Date.now() > STRAVA_ROUTE_NAV_MAX_WAIT_MS) {
      const capped = Date.now() + human(STRAVA_ROUTE_NAV_MIN_MS);
      lsSet("uc_strava_route_next_at", String(capped));
      return capped;
    }
    return nextAt;
  },
  setNextAllowed() {
    lsSet("uc_strava_route_next_at", String(Date.now() + human(STRAVA_ROUTE_NAV_MIN_MS)));
  },
  async nudgeRouteMapIntoView() {
    const selectors = [
      '[data-testid*="map" i]',
      '[class*="map" i]',
      ".leaflet-container",
      ".mapboxgl-map",
      "#map",
    ];
    for (const sel of selectors) {
      const node = document.querySelector(sel);
      if (node && typeof node.scrollIntoView === "function") {
        node.scrollIntoView({ behavior: "smooth", block: "center" });
        await hsleep(1800);
        return;
      }
    }
    window.scrollBy({ top: Math.round(window.innerHeight * 0.8), behavior: "smooth" });
    await hsleep(1800);
  },
  async runCycle() {
    const activityId = stravaActivityIdFromLocation();
    if (activityId) {
      const recorded = await this.recordActivityPage(activityId);
      if (recorded) clog("info", `activity ${activityId}: waiting for route stream`, "strava");
      await this.nudgeRouteMapIntoView();
      await hsleep(22000);
      if (!stravaStreamRecentlySeen(activityId)) {
        await captureStravaStreamsDirect(activityId);
        await hsleep(2500);
      }
    }

    const waitMs = this.nextAllowedAt() - Date.now();
    if (waitMs > 0) {
      clog("info", `route queue paused ${(waitMs / 60000).toFixed(1)}m before next activity`, "strava");
      return { targets: activityId ? 1 : 0, saved: 0, discovered: 0 };
    }

    const { queue, item } = await stravaQueueNext(activityId);
    if (!queue || queue.ok === false) {
      clog("warn", "route queue unavailable", "strava");
      return { targets: activityId ? 1 : 0, saved: 0, discovered: 0 };
    }
    if (queue.cooldown && queue.cooldown.active) {
      const until = queue.cooldown.until ? new Date(queue.cooldown.until).toLocaleTimeString() : "later";
      clog("warn", `route queue cooldown until ${until}`, "strava");
      return { targets: activityId ? 1 : 0, saved: 0, discovered: 0 };
    }
    if (!item || !item.activity_url) {
      clog("info", "route queue empty", "strava");
      return { targets: activityId ? 1 : 0, saved: 0, discovered: 0 };
    }

    this.setNextAllowed();
    await send({
      type: "stravaRouteVisit",
      activity_id: item.platform_activity_id,
      activity_url: item.activity_url,
      url: location.href,
      owner: stravaLoggedInOwner(),
      status: "navigate",
    }).catch(() => {});
    clog("info", `opening route candidate ${item.platform_activity_id} (${item.athlete_name || "unknown"})`, "strava");
    await hsleep(2000);
    location.href = item.activity_url;
    return { targets: 1, saved: 0, discovered: 0 };
  },
};

export async function nativeScrapeCycle(platform) {
  const stateResponse = await send({ type: "getNativeScrapeState", platform }, { retries: 1, timeoutMs: 10000 }).catch(() => null);
  const state = stateResponse && stateResponse.target ? stateResponse.target : null;
  let saved = 0;
  let targets = 0;

  if (state && Number.isInteger(Number(state.id))) {
    const matches = nativePageMatchesTarget(platform, location.href, String(state.url || ""));
    const items = matches ? extractNativePageItems(platform, document, location.href) : [];
    const result = await send({
      type: "nativeScrape",
      platform,
      target_id: Number(state.id),
      page_url: location.href,
      username: state.username || nativePageUsername(platform, location.href),
      status: matches ? "success" : "unavailable",
      items,
    }, { retries: 1, timeoutMs: 30000 }).catch(() => null);
    await send({ type: "clearNativeScrapeState" }, { retries: 0, timeoutMs: 5000 }).catch(() => null);
    if (result && result.ok) {
      targets += items.length;
      saved += Object.values(result.accepted || {}).reduce((sum, count) => sum + Number(count || 0), 0);
    }
  } else {
    const nextResponse = await send({ type: "getNativeScrapeTarget", platform }, { retries: 1, timeoutMs: 12000 }).catch(() => null);
    const target = nextResponse && nextResponse.target ? nextResponse.target : null;
    if (!target || !target.target_url) {
      const airbnbSeedPage = platform === "airbnb" && (
        isAirbnbWishlistPage(location.href) || isAirbnbHomePage(location.href)
      );
      if (airbnbSeedPage) {
        const wishlistPage = isAirbnbWishlistPage(location.href);
        const captureKey = wishlistPage
          ? "uc_airbnb_wishlist_last_capture_at"
          : "uc_airbnb_homepage_last_capture_at";
        const lastCaptureAt = lsNum(captureKey);
        if (Date.now() - lastCaptureAt < 15 * 60 * 1000) {
          return { targets, saved, discovered: 0 };
        }
        const items = extractNativePageItems(platform, document, location.href)
          .filter((item) => item.type === "listing");
        if (!items.length) return { targets, saved, discovered: 0 };
        const result = await send({
          type: "nativeScrape",
          platform,
          page_url: location.href,
          status: "success",
          items,
        }, { retries: 1, timeoutMs: 30000 }).catch(() => null);
        if (result && result.ok) {
          lsSet(captureKey, String(Date.now()));
          targets += items.length;
          saved += Number((result.accepted || {}).listing || 0);
          const source = wishlistPage ? "Wishlist" : "homepage";
          clog("info", `Airbnb ${source} captured ${saved} listing candidate(s)`, "airbnb");
        }
        return { targets, saved, discovered: 0 };
      }
      // These platforms have separate queue-backed collectors. Never ingest an
      // unclaimed home/recommendation page here: it bypasses follow-first
      // priority and can silently turn the user's home feed into a broad crawl.
      return { targets, saved, discovered: 0 };
    }
    if (nativePageMatchesTarget(platform, location.href, String(target.target_url))) {
      const items = extractNativePageItems(platform, document, location.href);
      const result = await send({
        type: "nativeScrape",
        platform,
        target_id: Number(target.id),
        page_url: location.href,
        username: target.username || nativePageUsername(platform, location.href),
        status: "success",
        items,
      }, { retries: 1, timeoutMs: 30000 }).catch(() => null);
      await send({ type: "clearNativeScrapeState" }, { retries: 0, timeoutMs: 5000 }).catch(() => null);
      if (result && result.ok) {
        targets += items.length;
        saved += Object.values(result.accepted || {}).reduce((sum, count) => sum + Number(count || 0), 0);
      }
    } else {
      await hsleep(2500);
      location.href = String(target.target_url);
      return { targets: targets + 1, saved, discovered: 0 };
    }
  }

  const nextResponse = await send({ type: "getNativeScrapeTarget", platform }, { retries: 1, timeoutMs: 12000 }).catch(() => null);
  const next = nextResponse && nextResponse.target ? nextResponse.target : null;
  if (next && next.target_url && !nativePageMatchesTarget(platform, location.href, String(next.target_url))) {
    await hsleep(2500);
    location.href = String(next.target_url);
    return { targets: targets + 1, saved, discovered: 0 };
  }
  return { targets, saved, discovered: 0 };
}

