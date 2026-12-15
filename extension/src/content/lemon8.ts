// @ts-nocheck — Lemon8 collector (extracted from content.ts, split phase 2).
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
// Lemon8 — Next.js app: data lives in __NEXT_DATA__ + lazy-loaded into DOM.
// Photo-first platform, so image URLs download cleanly server-side.
// ===========================================================================
export function lemon8HandleFromHref(href) {
  try {
    const u = new URL(href || "", location.href);
    const parts = u.pathname.split("/").filter(Boolean);
    const reserved = new Set(["feed", "foryou", "fashion", "beauty", "food", "travel", "home", "topic", "search"]);
    for (const part of parts) {
      if (part.startsWith("@") && /^[A-Za-z0-9_.-]{2,64}$/.test(part.slice(1))) return part.slice(1);
    }
    if (parts[0] && !reserved.has(parts[0].toLowerCase()) && /^[A-Za-z0-9_.-]{2,64}$/.test(parts[0])) return parts[0];
  } catch (e) {}
  return "";
}

export function lemon8NoteIdFromHref(href) {
  try {
    const u = new URL(href || "", location.href);
    const m = u.pathname.match(/\/(\d{6,})(?:$|[/?#])/);
    return m ? m[1] : "";
  } catch (e) {
    return "";
  }
}

export function lemon8TopicFromHref(href) {
  try {
    const u = new URL(href || "", location.href);
    const parts = u.pathname.split("/").filter(Boolean);
    if ((parts[0] || "").toLowerCase() !== "topic" || !parts[1]) return "";
    const topic = decodeURIComponent(parts[1])
      .trim()
      .replace(/^#/, "")
      .replace(/[^A-Za-z0-9_.-]/g, "_")
      .slice(0, 80);
    return topic ? "topic_" + topic : "topic";
  } catch (e) {
    return "";
  }
}

export function lemon8MediaUrl(u) {
  if (!u || !/^https?:/i.test(u)) return false;
  if (!/lemon8|byteimg|ibytedtos|muscdn|p16|p19|tos-/i.test(u)) return false;
  if (/emoji|icon|logo|sprite|placeholder/i.test(u)) return false;
  return true;
}

export function lemon8CollectDomUsers() {
  const byUser = new Map();
  const add = (username, data = {}) => {
    username = String(username || "").trim().replace(/^@/, "");
    if (!/^[A-Za-z0-9_.-]{2,64}$/.test(username)) return;
    const prev = byUser.get(username) || { username };
    byUser.set(username, {
      ...prev,
      display_name: prev.display_name || data.display_name || null,
      profile_pic_url: prev.profile_pic_url || data.profile_pic_url || null,
    });
  };
  document.querySelectorAll('a[href*="/@"]').forEach((a) => {
    try {
      const username = lemon8HandleFromHref(a.getAttribute("href") || a.href || "");
      if (!username) return;
      const text = (a.innerText || a.textContent || "").trim().split(/\n+/)
        .map((s) => s.trim())
        .find((s) => s && !s.startsWith("@") && s.length < 80);
      const avatar = [...a.querySelectorAll("img")]
        .map((im) => ({
          im,
          urls: imageUrlsFromElement(im).filter((u) => lemon8MediaUrl(u)),
        }))
        .find(({ im, urls }) => {
          if (!urls.length) return false;
          if (urls.some((u) => /avatar|profile/i.test(u))) return true;
          try {
            const w = im.naturalWidth || im.width || 0;
            const h = im.naturalHeight || im.height || 0;
            const r = im.getBoundingClientRect && im.getBoundingClientRect();
            return (w && h && w <= 180 && h <= 180) ||
              (r && r.width && r.height && r.width <= 96 && r.height <= 96);
          } catch (e) {
            return false;
          }
        });
      const avatarUrl = avatar ? avatar.urls[0] : null;
      add(username, { display_name: text || null, profile_pic_url: avatarUrl });
    } catch (e) {}
  });
  return [...byUser.values()];
}

export function lemon8CardForElement(el) {
  try {
    return el.closest('a[href*="/@"], article, [role="article"], [data-e2e], [data-testid]') || el.parentElement;
  } catch (e) {
    return el.parentElement;
  }
}

export function lemon8CollectDomMedia(sink, pageEntity) {
  const addCandidate = (url, el, role = "dom_image", contentType = "photo") => {
    if (!lemon8MediaUrl(url)) return;
    if (contentType === "photo" && el && imageLooksTooSmall(el, 160)) return;
    if (/avatar/i.test(url) && role !== "video_poster") return;
    const card = lemon8CardForElement(el || document.body);
    if (postEngagementExceedsLimit(card)) return;
    const link = card && (card.matches && card.matches("a[href]") ? card : card.querySelector && card.querySelector('a[href*="/@"]'));
    const href = link ? (link.getAttribute("href") || link.href || "") : "";
    const author = lemon8HandleFromHref(href) || (/^(feed|foryou|fashion)$/i.test(pageEntity) ? "" : pageEntity);
    const noteId = lemon8NoteIdFromHref(href);
    let postUrl = null;
    try { postUrl = href ? new URL(href, location.href).href : null; } catch (e) {}
    let width = null, height = null;
    try {
      width = el.naturalWidth || el.videoWidth || el.clientWidth || null;
      height = el.naturalHeight || el.videoHeight || el.clientHeight || null;
    } catch (e) {}
    sink.add({
      content_id: ["lemon8", noteId || author || pageEntity || "feed", role, urlId(url)].filter(Boolean).join("_"),
      content_type: contentType,
      url,
      entity_name: author || pageEntity || "feed",
      kind: "post",
      meta: {
        source: "lemon8_dom",
        lemon8_asset_role: role,
        author_username: author || null,
        note_id: noteId || null,
        post_url: postUrl,
        width,
        height,
      },
    });
  };

  document.querySelectorAll("img").forEach((im) => {
    imageUrlsFromElement(im).forEach((u) => addCandidate(u, im, "dom_image", "photo"));
  });
  document.querySelectorAll('[style*="background"]').forEach((el) => {
    urlsFromCssValue(el.getAttribute("style") || "").forEach((u) => addCandidate(u, el, "css_background", "photo"));
  });
  document.querySelectorAll("video").forEach((v) => {
    try { if (v.poster) addCandidate(v.poster, v, "video_poster", "photo"); } catch (e) {}
    try {
      const src = v.currentSrc || v.src;
      if (src) addCandidate(src, v, "video", "video");
    } catch (e) {}
  });
}

export const lemon8 = {
  id: "lemon8", host: "www.lemon8-app.com", label: "Lemon8",
  entity() {
    const handle = lemon8HandleFromHref(location.href);
    if (handle) return handle;
    const topic = lemon8TopicFromHref(location.href);
    if (topic) return topic;
    const m = location.pathname.match(/\/([^/?#]+)/);
    return m ? m[1] : "feed";
  },
  async runCycle() {
    const entity = this.entity();
    if (/^\/@[^/?#]+\/?$/.test(location.pathname || "")) {
      const match = (document.body.innerText || "").match(/([\d.,]+\s*[KMB]?)\s+followers?/i);
      const followers = match && compactCount(match[1]);
      if (followers !== null && followers > INTIMATE_MAX_PROFILE_FOLLOWERS) {
        clog("info", "skip Lemon8 profile " + entity + ": follower cap", "lemon8");
        return { targets: 1, saved: 0, discovered: 0 };
      }
    }
    const forcedRecovery = forcedRecoveryMode("lemon8");
    const mediaRevisit = await maybeStartBrowserMediaRevisit("lemon8", entity);
    if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, discovered: 0 };
    clog("info", `cycle start on ${entity}`, "lemon8");
    const sink = makeSink();
    await reportBrowserRecoveryProbe("lemon8", entity, { entity });
    await autoScroll(forcedRecovery ? 4 : 18, 1400, forcedRecovery ? 900 : 1800, {
      maxPauseMs: forcedRecovery ? 1500 : 3500,
    });
    const state = parseEmbeddedState(["__NEXT_DATA__"]);
    const users = [];
    if (state) {
      deepCollectMedia(state, sink, entity, 0, "lemon8");
      deepCollectUsers(state, users, 0, "lemon8");
    }
    lemon8CollectDomMedia(sink, entity);
    lemon8CollectDomUsers().forEach((u) => users.push(u));
    let uniqueUserCount = 0;
    let uniqueUsers = [];
    if (users.length) {
      const seen = new Set();
      uniqueUsers = users.filter((u) => {
        const key = (u.username || u.user_id || "").toString().toLowerCase();
        if (!key || seen.has(key)) return false;
        seen.add(key);
        return true;
      });
      uniqueUserCount = uniqueUsers.length;
    }
    const activeMediaRevisit = await currentBrowserMediaRevisit("lemon8");
    markBrowserMediaRevisitItems("lemon8", sink, activeMediaRevisit);
    const ingestPayload = {
      type: "ingest",
      platform: "lemon8",
      username: entity,
      items: sink.items,
      record_empty: true,
      probe_reason: sink.items.length ? "media_candidates_found" : "no_dom_media_candidates",
      probe_meta: { users: uniqueUserCount },
    };
    const ingestResponse = forcedRecovery
      ? (sendSideEffect(
          ingestPayload,
          "lemon8",
          `Lemon8 ${entity} forced media write`,
          { timeoutMs: 30000 }
        ), null)
      : await send(ingestPayload, { timeoutMs: 45000 });
    if (activeMediaRevisit) {
      await finishBrowserMediaRevisit("lemon8", activeMediaRevisit, ingestResponse, sink.items.length, entity);
    }
    if (uniqueUsers.length) {
      const usersPayload = { type: "users", platform: "lemon8", context: "author", users: uniqueUsers };
      if (forcedRecovery) {
        sendSideEffect(usersPayload, "lemon8", "Lemon8 author write", { timeoutMs: 12000 });
      } else {
        await send(usersPayload, { timeoutMs: 25000 });
      }
    }
    return { targets: 1, saved: sink.items.length, discovered: users.length };
  },
};

