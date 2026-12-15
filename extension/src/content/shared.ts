// @ts-nocheck — shared content-script infrastructure extracted from
// content.ts (Phase 1 split, 2026-12-15). Pure move: no behavior change.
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
import { bridgeHeaders } from "../shared/ingest_client.js";
import { igCommentsFromJsonTexts, tiktokCommentsFromApi } from "../shared/social_comments.js";
import {
  extractNativePageItems,
  isAirbnbHomePage,
  isAirbnbWishlistPage,
  nativePageMatchesTarget,
  nativePageUsername,
} from "../native_scrapers.js";

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export const jitter = (base) => base + Math.random() * base;

// lsGet / lsSet / lsNum / lsBump / lsBoundedInt live in
// src/shared/storage_helpers.js — imported at the top of this file.
// They're the per-origin persisted state helpers: our following/foryou
// rotation + profile-visit queue survive the page reloads that navigation
// causes, so counters go through these (scoped to the platform's origin,
// so no cross-talk between sites).

// PERSISTENT throttle wall (anti-ban). Store by platform + visible owner where
// possible, with the old platform-only key as a legacy fallback.
// instagramLoggedInOwner / facebookLoggedInOwner / xLoggedInOwner /
// threadsLoggedInOwner / ownerFromStoredOrDom live in src/shared/cooldown.js
// and are imported at the top of this file. `cooldownIdentity` below wraps
// the shared implementation so Strava's DOM walk (which depends on this
// file's `stravaLoggedInOwner`) can still be plugged in.
// ---------------------------------------------------------------------------
// HUMAN PACING. A real person browsing is slow, irregular, and takes breaks.
// Scraping 257 profiles back-to-back is what got the IG account flagged for
// review. `human(base)` returns base x (0.8-2.2) and sometimes adds an extra
// pause or a longer rest. Use hsleep()
// everywhere instead of fixed sleeps, and keep per-cycle VOLUME small.
export function human(base) {
  let ms = base * (0.8 + Math.random() * 1.4);
  if (Math.random() < 0.18) ms += 5000 + Math.random() * 15000;
  if (Math.random() < 0.05) ms += 45000 + Math.random() * 105000;
  return Math.round(ms);
}
export const hsleep = (base) => sleep(human(base));
export function shuffle(a) { for (let i = a.length - 1; i > 0; i--) { const j = (Math.random() * (i + 1)) | 0; [a[i], a[j]] = [a[j], a[i]]; } return a; }

// ---------------------------------------------------------------------------
// messaging helper — retries once if the ephemeral SW tore down the channel
// (the classic MV3 "message channel closed before a response" race). Also
// bounds requests so a stuck service-worker fetch cannot pin a scraper forever.
// ---------------------------------------------------------------------------
export const DEFAULT_SEND_TIMEOUT_MS = 45000;
export const SEND_TIMEOUT_MS_BY_TYPE = {
  ingest: 120000,
  posts: 60000,
  comments: 60000,
  profile: 60000,
  users: 60000,
  seed: 60000,
  strava_streams: 60000,
  stravaRouteVisit: 60000,
  pageHealth: 20000,
  loopStatus: 15000,
  cycleReport: 20000,
  log: 10000,
  wall: 15000,
  tabReady: 15000,
};
export const RETRYABLE_SEND_TIMEOUT_TYPES = new Set([
  "getTargets",
  "getXProfileTarget",
  "getTikTokRevisitTarget",
  "getBrowserMediaRevisitTarget",
  "getStravaRouteQueue",
  "getNativeScrapeTarget",
  "getNativeScrapeState",
  "igCooldown",
]);

export function deadlineError(name, message) {
  const err = new Error(message);
  err.name = name;
  return err;
}

export async function withDeadline(promise, timeoutMs, message, name = "UCDeadlineTimeout") {
  let timer = null;
  try {
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => reject(deadlineError(name, message)), timeoutMs);
    });
    return await Promise.race([promise, timeout]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

export function sendTimeoutMs(msg, explicitTimeoutMs) {
  if (Number.isFinite(Number(explicitTimeoutMs)) && Number(explicitTimeoutMs) > 0) {
    return Number(explicitTimeoutMs);
  }
  const type = String((msg && msg.type) || "");
  return SEND_TIMEOUT_MS_BY_TYPE[type] || DEFAULT_SEND_TIMEOUT_MS;
}

export const DIRECT_INGEST_BASE = "http://127.0.0.1:8765";
// Page origins whose CSP `connect-src` blocks http://127.0.0.1:* — the page's
// own CSP will refuse the direct fetch with "Refused to connect" BEFORE
// preflight, generating a console error even if we .catch() the promise. For
// these platforms, skip the direct-fetch attempt entirely and route through
// the extension-origin SW proxy (chrome-extension:// is exempt from page CSP).
//
// Observed on Instagram: `connect-src *.instagram.com wss://edge-chat.instagram.com
// ... ws://localhost:* 'self' ...` — allows ws://localhost but NOT http://127.0.0.1.
// Threads and Facebook enforce the same policy (same Meta CSP template).
export const DIRECT_FETCH_CSP_BLOCKED = new Set(["instagram", "threads", "facebook"]);

export function directFetchAllowed() {
  const p = currentPlatform();
  return !(p && p.id && DIRECT_FETCH_CSP_BLOCKED.has(p.id));
}

export const DEFAULT_DIRECT_SEND_TIMEOUT_MS = 20000;
export const DIRECT_SEND_TIMEOUT_MS_BY_TYPE = {
  ingest: 45000,
  posts: 20000,
  comments: 20000,
  profile: 20000,
  users: 20000,
  strava_streams: 30000,
  nativeScrape: 30000,
  getNativeScrapeTarget: 10000,
  pageHealth: 15000,
  loopStatus: 10000,
  cycleReport: 10000,
  log: 7000,
};

export function directPlatform(msg) {
  const current = currentPlatform();
  const raw = String((msg && msg.platform) || "").trim().toLowerCase();
  if (current && current.id) {
    if (!raw || raw === String(current.label || "").toLowerCase()) return current.id;
    if (raw === current.id) return current.id;
  }
  return raw || (current && current.id) || "unknown";
}

export function withDirectVersion(payload) {
  return { ...payload, extension_version: UC_CONTENT_VERSION };
}

export function directSendTimeoutMs(msg) {
  const type = String((msg && msg.type) || "");
  return DIRECT_SEND_TIMEOUT_MS_BY_TYPE[type] || DEFAULT_DIRECT_SEND_TIMEOUT_MS;
}

export function directHeartbeatPayload(msg, error, status) {
  const p = currentPlatform() || {};
  return withDirectVersion({
    platform: directPlatform(msg),
    label: msg.label || p.label || msg.platform || null,
    running: msg.running !== false,
    url: msg.url || location.href,
    tab_id: "content_direct",
    health_status: status,
    health_reason: String(error && error.message ? error.message : error || "service_worker_unavailable").slice(0, 240),
    message_type: msg.type || null,
    cycle_targets: msg.targets ?? null,
    cycle_saved: msg.saved ?? null,
    cycle_discovered: msg.discovered ?? null,
    loop_running: msg.type === "loopStatus" ? !!msg.running : null,
    content_age_seconds: msg.content_age_seconds ?? null,
    stale_after_ms: msg.stale_after_ms ?? null,
    text_sample: msg.msg ? String(msg.msg).slice(0, 260) : null,
  });
}

export function directFallbackRequest(msg, error) {
  const type = String((msg && msg.type) || "");
  const platform = directPlatform(msg);
  if (type === "loopStatus") {
    return { path: "/social/browser-heartbeat", payload: directHeartbeatPayload(msg, error, "content_direct_loop") };
  }
  if (type === "tabReady") {
    return { path: "/social/browser-heartbeat", payload: directHeartbeatPayload(msg, error, "content_direct_tab_ready") };
  }
  if (type === "cycleReport") {
    return { path: "/social/browser-heartbeat", payload: directHeartbeatPayload(msg, error, "content_direct_cycle_report") };
  }
  if (type === "pageHealth") {
    return {
      path: "/social/browser-heartbeat",
      payload: withDirectVersion({
        platform,
        label: msg.label || platform,
        running: true,
        url: msg.url || location.href,
        tab_id: "content_direct",
        health_status: msg.status || "content_direct_page_health",
        health_reason: msg.reason || String(error && error.message ? error.message : error || "service_worker_unavailable").slice(0, 240),
        text_sample: msg.sample || null,
        content_counts: msg.content_counts || null,
      }),
    };
  }
  if (type === "log") {
    return { path: "/social/browser-heartbeat", payload: directHeartbeatPayload(msg, error, "content_direct_log") };
  }
  if (type === "ingest") {
    const allItems = Array.isArray(msg.items) ? msg.items : [];
    const urlItems = allItems.filter((it) => !(it && it.browser_upload_only === true));
    if (!urlItems.length && !msg.record_empty) return null;
    return {
      path: "/social/ingest",
      payload: withDirectVersion({
        platform,
        username: msg.username,
        collection_surface: msg.collection_surface || inferCollectionSurface(msg),
        items: urlItems,
        record_empty: !!msg.record_empty,
        probe_reason: msg.probe_reason || "content_direct_fallback",
        probe_meta: { ...(msg.probe_meta || {}), direct_fallback: true },
      }),
    };
  }
  const jsonRoutes = {
    discover: ["/social/discover", { platform, source: msg.source, hop: msg.hop, discovered: msg.discovered }],
    targetStatus: ["/social/target-status", { platform, username: msg.username, status: msg.status, reason: msg.reason || null }],
    posts: ["/social/posts", {
      platform, username: msg.username,
      collection_surface: msg.collection_surface || inferCollectionSurface(msg),
      posts: msg.posts,
    }],
    comments: ["/social/comments", { platform, post_id: msg.post_id, comments: msg.comments }],
    users: ["/social/users", { platform, context: msg.context || "seen", owner: msg.owner || null, users: msg.users }],
    tagged_in: ["/social/ig-tagged-in", { platform, username: msg.username || null, tagged_in: msg.tagged_in || [] }],
    profile: ["/social/profile", { platform, profile: msg.profile, owner: msg.owner || null }],
    seed: ["/social/seed", { platform, users: msg.users }],
    strava_streams: ["/social/strava-streams", {
      platform: "strava",
      activity_id: msg.activity_id,
      request_url: msg.request_url || msg.url || null,
      http_status: msg.http_status || null,
      owner: msg.owner || msg.account || null,
      streams: msg.streams || {},
      point_count: msg.point_count || null,
    }],
    nativeScrape: ["/social/native-scrape", {
      platform,
      target_id: msg.target_id ?? null,
      page_url: msg.page_url || location.href,
      username: msg.username || null,
      status: msg.status || "success",
      items: Array.isArray(msg.items) ? msg.items : [],
    }],
  };
  if (!jsonRoutes[type]) return null;
  return { path: jsonRoutes[type][0], payload: withDirectVersion(jsonRoutes[type][1]) };
}

export async function trySwFetchProxy(request) {
  try {
    const proxy = await withDeadline(
      chrome.runtime.sendMessage({
        type: "swFetchProxy",
        path: request.path,
        payload: request.payload,
      }),
      DIRECT_SEND_TIMEOUT_MS_BY_TYPE.swFetchProxy || 15000,
      "swFetchProxy message timed out after 15s",
      "UCSwFetchProxyTimeout"
    );
    if (proxy && proxy.ok !== undefined) {
      return {
        ok: !!proxy.ok,
        direct_fallback: true,
        proxied: true,
        status: proxy.status,
        ...(proxy.body || {}),
      };
    }
  } catch (_) {
    // channel closed / extension context invalidated — caller decides what to do
  }
  return null;
}

export async function directSendFallback(msg, error) {
  const request = directFallbackRequest(msg, error);
  if (!request) return null;
  const type = String((msg && msg.type) || "message");
  const timeoutMs = directSendTimeoutMs(msg);

  // SW proxy first on every platform: page-context direct fetches are
  // refused before CORS on most origins (CSP connect-src on Meta/TikTok,
  // Chrome LNA elsewhere) and only add console errors. The SW runs in
  // extension origin, exempt from page CSP/LNA. Direct fetch is last
  // resort only, for when the SW itself is unreachable, and skipped on
  // platforms whose CSP refuses it outright.
  const proxied = await trySwFetchProxy(request);
  if (proxied) return proxied;
  if (!directFetchAllowed()) return null;
  try {
    const response = await withDeadline(
      fetch(DIRECT_INGEST_BASE + request.path, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...(await bridgeHeaders()) },
        body: JSON.stringify(request.payload),
      }),
      timeoutMs,
      `${type} direct fallback timed out after ${Math.ceil(timeoutMs / 1000)}s`,
      "UCDirectSendTimeout"
    );
    const body = await response.json().catch(() => ({}));
    return { ok: response.ok, direct_fallback: true, status: response.status, ...body };
  } catch (directError) {
    throw directError;
  }
}

export async function send(msg, { retries = 1, timeoutMs = null } = {}) {
  if (msg && (msg.type === "posts" || msg.type === "ingest")) {
    msg = { ...msg, collection_surface: msg.collection_surface || inferCollectionSurface(msg) };
  }
  for (let i = 0; ; i++) {
    try {
      const ms = sendTimeoutMs(msg, timeoutMs);
      const type = (msg && msg.type) || "message";
      return await withDeadline(
        chrome.runtime.sendMessage(msg),
        ms,
        `${type} message timed out after ${Math.ceil(ms / 1000)}s`,
        "UCSendTimeout"
      );
    } catch (e) {
      const channelTransient = /message channel closed|Could not establish|Receiving end does not exist|Extension context invalidated/i.test(
        e.message || ""
      );
      const retryableTimeout = e.name === "UCSendTimeout" && RETRYABLE_SEND_TIMEOUT_TYPES.has(String((msg && msg.type) || ""));
      const transient = channelTransient || retryableTimeout;
      if (!transient || i >= retries) {
        const fallback = await directSendFallback(msg, e).catch(() => null);
        if (fallback) return fallback;
        if (/Extension context invalidated/i.test(e.message || "")) return null; // page outlived extension
        throw e;
      }
      await sleep(400); // let the worker respawn
    }
  }
}

export function inferCollectionSurface(msg) {
  const aliases = new Map([
    ["for you", "for_you"], ["foryou", "for_you"], ["fyp", "for_you"],
    ["home/foryou", "for_you"], ["home/for-you", "for_you"],
    ["following", "following"], ["home/following", "following"],
    ["explore", "explore"], ["topic", "topic"], ["search", "search"],
    ["home", "home"], ["profile", "profile"], ["message", "message_stream"],
    ["messages", "message_stream"], ["dm", "message_stream"],
  ]);
  const explicit = String(msg && (msg.collection_surface || msg.surface) || "").trim().toLowerCase();
  if (aliases.has(explicit)) return aliases.get(explicit);
  const hint = String(msg && msg.username || "").trim().toLowerCase().replace(/[_-]+/g, "/");
  if (aliases.has(hint)) return aliases.get(hint);
  const path = String(location.pathname || "").toLowerCase();
  if (/\/(explore|discover)(\/|$)/.test(path)) return "explore";
  if (/\/(search|hashtag)(\/|$)/.test(path)) return path.includes("hashtag") ? "topic" : "search";
  if (/\/(messages|direct)(\/|$)/.test(path)) return "message_stream";
  if (/\/community(\/|$)/.test(path)) return "community";
  if (/\/reels?(\/|$)/.test(path)) return "reels";
  if (/\/stories?(\/|$)/.test(path)) return "stories";
  if (/\/tagged(\/|$)/.test(path)) return "tagged";
  if (/\/(following)(\/|$)/.test(path)) return "following";
  if (/\/(foryou|fyp)(\/|$)/.test(path)) return "for_you";
  if (/\/(topic|tag)\//.test(path)) return "topic";
  const platform = String(msg && msg.platform || "").toLowerCase();
  if (platform === "facebook" && (/^\/(feed|home)(\/|$)/.test(path) || path === "/")) return "home";
  if (/^\/@[^/]+\/?$/.test(path) || /^\/[a-z0-9_.-]+\/?$/i.test(path)) return "profile";
  return "unknown";
}
export function clog(level, msg, platform) {
  send({ type: "log", level, msg, platform }).catch(() => {});
}

export function sendSideEffect(msg, platform, label, options = {}) {
  send(msg, options).catch((e) => {
    const detail = e && e.message ? e.message : String(e || "unknown error");
    if (label) clog("warn", `${label} skipped: ${detail}`, platform);
  });
}

export const PAGE_HEALTH_REPORT_GAP_MS = 60000;
export const WALL_LOG_GAP_MS = 10 * 60000;
export const LAST_PAGE_HEALTH_REPORT = {};
export const LAST_WALL_LOG_AT = {};
export const PAGE_RECOVERY_ENABLED = new Set(["facebook", "instagram", "lemon8", "tiktok", "threads", "x"]);
export const RECOVERABLE_PAGE_SHELL_PATTERNS = {
  facebook: [
    { reason: "login_shell", re: /\b(log\s*in\s+to\s+facebook|email\s+address\s+or\s+mobile\s+number|forgotten\s+password|create\s+new\s+account)\b/i, lowContent: true },
  ],
  instagram: [
    { reason: "login_shell", re: /\b(log\s*in\s+to\s+instagram|mobile\s+number,\s*username\s+or\s+email|log\s*in\s+with\s+facebook|create\s+new\s+account)\b/i, lowContent: true },
  ],
  tiktok: [
    { reason: "sorry_could_not_show_page", re: /sorry,?\s*we\s+couldn(?:'|\u2019)?t\s+show\s+that\s+page/i },
    { reason: "could_not_show_page", re: /couldn(?:'|\u2019)?t\s+show\s+(?:this|that)\s+page/i },
    { reason: "page_not_available", re: /this\s+page\s+isn(?:'|\u2019)?t\s+available/i },
    { reason: "page_not_found", re: /page\s+not\s+found/i },
    { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
    { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
    { reason: "no_internet_connection", re: /no\s+internet\s+connection/i, lowContent: true },
    { reason: "video_unavailable", re: /video\s+currently\s+unavailable/i, lowContent: true },
  ],
  lemon8: [
    { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
    { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
    { reason: "feed_empty_state", re: /\b(no\s+more|no\s+content|refresh)\b/i, lowContent: true },
    // Lemon8's SPA renders "Not found" when a /feed/<category> path is stale
    // (route removed by the app). The page is HTTP 200 so a plain reload keeps
    // the same broken URL — background.js runPageRecovery navigates the tab to
    // platform.url instead of reloading when the reason is "not_found".
    { reason: "not_found", re: /\bnot\s+found\b/i, lowContent: true },
  ],
  threads: [
    { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
    { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
    { reason: "page_not_available", re: /this\s+page\s+isn(?:'|\u2019)?t\s+available/i, lowContent: true },
    { reason: "login_shell", re: /\b(log\s*in|continue\s+with\s+instagram)\b/i, lowContent: true },
  ],
  default: [
    { reason: "page_not_available", re: /this\s+page\s+isn(?:'|\u2019)?t\s+available/i },
    { reason: "page_not_found", re: /page\s+not\s+found/i },
    { reason: "something_went_wrong", re: /something\s+went\s+wrong/i, lowContent: true },
    { reason: "try_again_empty_state", re: /\btry\s+again\b/i, lowContent: true },
    { reason: "no_internet_connection", re: /no\s+internet\s+connection/i, lowContent: true },
  ],
};

export function pageContentCounts() {
  try {
    return {
      articles: document.querySelectorAll("article").length,
      videos: document.querySelectorAll("video").length,
      images: document.querySelectorAll("img[src], img[srcset]").length,
      links: document.querySelectorAll("a[href]").length,
    };
  } catch (e) {
    return { articles: 0, videos: 0, images: 0, links: 0 };
  }
}
export function visiblePageText() {
  try {
    const focused = [...document.querySelectorAll('[role="alert"], [data-e2e*="error" i], [data-e2e*="empty" i], h1, h2, button')]
      .map((el) => (el.innerText || el.textContent || "").trim())
      .filter(Boolean)
      .slice(0, 80)
      .join("\n");
    const body = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 9000) : "";
    return [document.title || "", focused, body].filter(Boolean).join("\n");
  } catch (e) {
    return document.title || "";
  }
}
export function compactSample(text) {
  return String(text || "").replace(/\s+/g, " ").trim().slice(0, 260);
}
export function detectRecoverableUrlShell(platformId) {
  if (platformId === "x" && /[?&]failedScript(?:=|&|$)/i.test(location.search || "")) {
    return {
      reason: "failed_script_url",
      sample: compactSample(location.href),
      content_counts: pageContentCounts(),
    };
  }
  return null;
}
export function detectRecoverablePageShell(platformId) {
  if (!PAGE_RECOVERY_ENABLED.has(platformId)) return null;
  const urlShell = detectRecoverableUrlShell(platformId);
  if (urlShell) return urlShell;
  const counts = pageContentCounts();
  const text = visiblePageText();
  if (platformId === "x") {
    const pageAgeMs = (() => {
      try { return Number(performance.now && performance.now()) || 0; } catch (e) { return 0; }
    })();
    const blankSpaShell = (
      pageAgeMs > 20000
      && counts.articles === 0
      && counts.videos === 0
      && counts.links < 3
      && String(text || "").trim().length < 20
    );
    if (blankSpaShell) {
      return {
        reason: "x_blank_spa_shell",
        sample: compactSample(document.title || location.href),
        content_counts: counts,
      };
    }
  }
  if (!text) return null;
  const usefulNodes = counts.articles + counts.videos + counts.images;
  const lowContent = usefulNodes < 4 && counts.links < 40;
  const patterns = [...(RECOVERABLE_PAGE_SHELL_PATTERNS[platformId] || []), ...RECOVERABLE_PAGE_SHELL_PATTERNS.default];
  for (const pat of patterns) {
    if (pat.re.test(text) && (!pat.lowContent || lowContent)) {
      return { reason: pat.reason, sample: compactSample(text), content_counts: counts };
    }
  }
  return null;
}
export async function reportRecoverablePageShell(p, shell) {
  const key = `${p.id}:${shell.reason}:${location.href}`;
  const now = Date.now();
  if (LAST_PAGE_HEALTH_REPORT[key] && now - LAST_PAGE_HEALTH_REPORT[key] < PAGE_HEALTH_REPORT_GAP_MS) return null;
  LAST_PAGE_HEALTH_REPORT[key] = now;
  clog("warn", `${p.label} page looks stuck (${shell.reason}); asking extension to reload with backoff`, p.label);
  return send({
    type: "pageHealth",
    platform: p.id,
    label: p.label,
    status: "recoverable_error_shell",
    reason: shell.reason,
    url: location.href,
    title: document.title || "",
    sample: shell.sample,
    content_counts: shell.content_counts,
  }).catch(() => null);
}

export function recoverablePageActionIsSafe(platformId, el) {
  if (platformId !== "x") return true;
  if (!el || !el.matches) return false;
  if (el.matches("a[href]")) return false;
  if ((el.closest && el.closest("form")) || el.form) return false;
  return true;
}

export function findRecoverablePageActionButton(platformId) {
  const candidates = [
    ...document.querySelectorAll('button, [role="button"], a[href]'),
  ];
  return candidates.find((el) => {
    if (!recoverablePageActionIsSafe(platformId, el)) return false;
    const text = String(el.innerText || el.textContent || el.getAttribute("aria-label") || "")
      .replace(/\s+/g, " ")
      .trim();
    if (!text || text.length > 80) return false;
    return /^(try again|retry|reload|refresh)$/i.test(text)
      || /\b(try again|retry|reload|refresh)\b/i.test(text);
  }) || null;
}

export function switchXHostForRecoverableShell(shell) {
  if (!shell || !/failed_script|blank_spa|try_again|something_went_wrong|no_internet|page_not_available|page_not_found/i.test(shell.reason || "")) {
    return false;
  }
  const navKey = `uc_x_shell_nav_${shell.reason || "shell"}`;
  const stepKey = "uc_x_shell_global_step";
  const lastNav = lsNum(navKey);
  const minNavGapMs = /try_again/i.test(shell.reason || "") ? 5 * 60000 : 3 * 60000;
  if (lastNav && Date.now() - lastNav < minNavGapMs) return false;
  lsSet(navKey, String(Date.now()));
  const stamp = Math.floor(Date.now() / 1000);
  const owner = ownerFromStoredOrDom("x", xLoggedInOwner);
  const reason = String(shell.reason || "");
  const isGenericShell = /try_again|something_went_wrong|no_internet/i.test(reason);
  const targets = isGenericShell
    ? [
        `https://x.com/home?uc_recover=${stamp}`,
        `https://x.com/explore?uc_recover=${stamp}`,
        `https://x.com/home?uc_recover=${stamp}`,
      ]
    : [
        `https://x.com/explore?uc_recover=${stamp}`,
        `https://x.com/home?uc_recover=${stamp}`,
        ...(owner ? ["https://x.com/" + encodeURIComponent(owner) + "?uc_recover=" + stamp] : []),
      ];
  const step = lsNum(stepKey) % targets.length;
  lsSet(stepKey, String(step + 1));
  const target = targets[step] || `https://x.com/home?uc_recover=${stamp}`;
  clog("warn", `x page shell still stuck (${shell.reason}); navigating to ${target}`, "x");
  location.href = target;
  return true;
}


export let _xProfileHeaderCaptureHook: (() => void) | null = null;
export function setXProfileHeaderCaptureHook(fn: () => void): void {
  _xProfileHeaderCaptureHook = fn;
}


export let _oneShotReloadHook: ((p: any, reason: string) => void) | null = null;
export function setOneShotReloadHook(fn: (p: any, reason: string) => void): void {
  _oneShotReloadHook = fn;
}

export async function attemptRecoverablePageInteraction(platformId, shell) {
  if (!PAGE_RECOVERY_ENABLED.has(platformId) || !shell) return false;
  if (platformId === "x" && shell.reason === "failed_script_url") {
    const key = "uc_recover_click_x_failed_script_url";
    const last = lsNum(key);
    if (last && Date.now() - last < 2 * 60000) {
      if (switchXHostForRecoverableShell(shell)) return true;
    }
    lsSet(key, String(Date.now()));
    try {
      history.replaceState(null, "", "https://x.com/home");
    } catch (e) {}
    clog("warn", "x failedScript URL detected; returning to clean home", "x");
    location.href = "https://x.com/home?uc_recover=" + Math.floor(Date.now() / 1000);
    return true;
  }
  if (platformId === "x" && shell.reason === "try_again_empty_state") {
    // X throttles a profile's tweet timeline with this shell while the
    // profile header still renders. Save the header before recovering away,
    // or queued profile targets never produce an x_profiles row.
    _xProfileHeaderCaptureHook?.();
    // X's native retry can detach its form during the click's default action,
    // producing "Form submission canceled because the form is not connected".
    // Use the existing paced route recovery and never click that shell button.
    return switchXHostForRecoverableShell(shell);
  }
  const key = `uc_recover_click_${platformId}_${shell.reason || "shell"}`;
  const last = lsNum(key);
  if (platformId === "x") {
    if (last && Date.now() - last < 15000) return false;
    lsSet(key, String(Date.now()));
    // X may unmount a shell form during the native click's default action,
    // which produces "Form submission canceled because the form is not
    // connected" even when the button was connected immediately beforehand.
    // Use the paced route fallback for every X shell instead of clicking DOM
    // controls whose React-owned form lifecycle is outside our control.
    if (switchXHostForRecoverableShell(shell)) return true;
    return false;
  }
  if (last && Date.now() - last < 60000) return false;
  const button = findRecoverablePageActionButton(platformId);
  if (!button) {
    if (platformId === "x" && switchXHostForRecoverableShell(shell)) return true;
    return false;
  }
  lsSet(key, String(Date.now()));
  try {
    button.scrollIntoView({ block: "center", inline: "center" });
  } catch (e) {}
  await sleep(jitter(700));
  try {
    button.click();
    clog("warn", `${platformId} page shell action clicked (${shell.reason || "recoverable"})`, platformId);
    return true;
  } catch (e) {
    return false;
  }
}

// Capture is ALWAYS ON (user: "i want them on at all times"). Stories, highlights
// and comments are captured every cycle — no toggles. Pacing is handled by the
// human-paced loop + wall cooldown, not by disabling capture.
export const CAPTURE = { stories: true, highlights: true, comments: true };

// A login-wall / throttle returns an HTML doc with HTTP 200. Detect it so we can
// back off cleanly instead of crashing every target with "Unexpected token '<'".
class WallError extends Error {}
export async function fetchJson(url, opts) {
  const res = await fetch(url, opts);
  const ctype = res.headers.get("content-type") || "";
  if (!res.ok) {
    if (res.status === 429 || res.status === 401 || res.status === 403) throw new WallError("HTTP " + res.status);
    const err = new Error("HTTP " + res.status);
    err.status = res.status;
    throw err;
  }
  if (!/json/i.test(ctype)) {
    const head = (await res.text()).slice(0, 40).replace(/\s+/g, " ");
    if (/^<|doctype|<html/i.test(head)) throw new WallError("login/throttle wall");
    throw new Error("non-JSON response");
  }
  return res.json();
}

// Stable id from a media URL (origin+path, volatile query stripped) so the SAME
// image gets the SAME content_id across re-scrapes -> server dedups before
// downloading. Fixes the lemon8/tiktok re-download duplication.
export function urlId(u) {
  let s = u || "";
  try { const x = new URL(u); s = x.origin + x.pathname; } catch (e) {}
  let h = 5381;
  for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) >>> 0;
  return h.toString(36);
}

// Shared collector — dedups media items by content_id+url.
export function makeSink() {
  const seen = new Set();
  const items = [];
  return {
    items,
    add(it) {
      if (!it || !it.url || !it.content_id) return;
      const k = it.content_id + "|" + it.url;
      if (seen.has(k)) return;
      seen.add(k);
      items.push(it);
    },
  };
}

export function imageUrlsFromElement(im) {
  const out = [];
  const add = (u) => {
    if (u && /^https?:/i.test(u) && !out.includes(u)) out.push(u);
  };
  try { add(im.currentSrc); } catch (e) {}
  try { add(im.src); } catch (e) {}
  try {
    const srcset = im.getAttribute && im.getAttribute("srcset");
    if (srcset) {
      srcset.split(",").forEach((part) => {
        const u = part.trim().split(/\s+/)[0];
        add(u);
      });
    }
  } catch (e) {}
  return out;
}

export function urlsFromCssValue(value) {
  const out = [];
  const text = String(value || "");
  const re = /url\(["']?([^"')]+)["']?\)/gi;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m[1] && /^https?:/i.test(m[1]) && !out.includes(m[1])) out.push(m[1]);
  }
  return out;
}

export function videoUrlsFromElement(video) {
  const out = [];
  const add = (u) => {
    if (u && /^https?:/i.test(u) && !out.includes(u)) out.push(u);
  };
  try { add(video.currentSrc); } catch (e) {}
  try { add(video.src); } catch (e) {}
  try {
    video.querySelectorAll("source[src]").forEach((source) => add(source.src || source.getAttribute("src")));
  } catch (e) {}
  try {
    video.querySelectorAll("source[srcset]").forEach((source) => {
      String(source.getAttribute("srcset") || "").split(",").forEach((part) => {
        add(part.trim().split(/\s+/)[0]);
      });
    });
  } catch (e) {}
  return out;
}

export function elementLooksTooSmall(el, min = 120) {
  try {
    const r = el.getBoundingClientRect && el.getBoundingClientRect();
    if (r && r.width && r.height && (r.width < min || r.height < min)) return true;
  } catch (e) {}
  return false;
}

export function imageLooksTooSmall(im, min = 120) {
  try {
    const nw = im.naturalWidth || 0;
    const nh = im.naturalHeight || 0;
    if (nw && nh && (nw < min || nh < min)) return true;
    const r = im.getBoundingClientRect && im.getBoundingClientRect();
    if (r && r.width && r.height && (r.width < 48 || r.height < 48)) return true;
  } catch (e) {}
  return false;
}

// Walk an arbitrary embedded-state object collecting {url, type, id}. Used for
// TikTok/Lemon8 where the page ships its data as JSON in a <script> tag.
export function hasExplicitVerifiedFlag(value) {
  if (!value || typeof value !== "object") return false;
  return [
    "is_verified", "verified", "isVerified", "is_blue_verified", "isBlueVerified",
    "blue_verified", "blueVerified", "author_is_verified", "channel_is_verified",
    "is_verified_merchant", "isVerifiedMerchant", "verifiedMerchant", "verified_badge",
  ].some((key) => value[key] === true || value[key] === 1 ||
    (typeof value[key] === "string" && /^(true|1|yes)$/i.test(value[key].trim())));
}

export function hasVisibleVerifiedBadge(root) {
  if (!root || !root.querySelectorAll) return false;
  const candidates = [root, ...root.querySelectorAll("[aria-label],[title]")];
  return candidates.some((element) => [
    element.getAttribute && element.getAttribute("aria-label"),
    element.getAttribute && element.getAttribute("title"),
  ].some((label) => {
    const normalized = String(label || "").normalize("NFKC").trim().toLowerCase();
    if (/\bnot\b.{0,16}\bverified\b|\b(?:un|non)[\s-]*verified\b/.test(normalized)) return false;
    return /\bverified\b/.test(normalized);
  }));
}

export const INTIMATE_MAX_POST_LIKES = 500;
export const INTIMATE_MAX_PROFILE_FOLLOWERS = 2500;

export function countValue(value) {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  return compactCount(value);
}

export function objectCount(value, keys) {
  if (!value || typeof value !== "object") return null;
  for (const key of keys) {
    const count = countValue(value[key]);
    if (count !== null) return count;
  }
  return null;
}

export function embeddedPostExceedsEngagementLimit(value) {
  const stats = value && (value.statistics || value.stats || value.statistic) || {};
  const likes = objectCount(value, ["likeCount", "like_count", "likes_count", "diggCount", "digg_count", "likes"])
    ?? objectCount(stats, ["likeCount", "like_count", "likes_count", "diggCount", "digg_count", "likes"]);
  return likes !== null && likes > INTIMATE_MAX_POST_LIKES;
}

export function postEngagementExceedsLimit(root) {
  if (!root) return false;
  try {
    const text = (root.innerText || root.textContent || "").replace(/,/g, "");
    const match = text.match(/([\d.]+\s*[KMB]?)\s+(?:likes?|reactions?)/i)
      || text.match(/(?:and|liked by [^\n]+ and)\s+([\d.]+\s*[KMB]?)\s+others/i);
    return !!match && (compactCount(match[1]) || 0) > INTIMATE_MAX_POST_LIKES;
  } catch (e) {
    return false;
  }
}

export function hasTikTokMerchantFlag(value) {
  if (!value || typeof value !== "object") return false;
  return ["is_merchant", "isMerchant", "merchant", "merchant_account", "is_business_account", "isBusinessAccount"]
    .some((key) => value[key] === true || value[key] === 1 ||
      (typeof value[key] === "string" && /^(true|1|yes)$/i.test(value[key].trim())));
}

export function hasVisibleTikTokMerchantTag(root) {
  try {
    return /\b(?:merchant|shop)\b/i.test(root && (root.innerText || root.textContent || ""));
  } catch (e) {
    return false;
  }
}

export function creatorExcludedByIntimateProfile(value, platform) {
  if (!value || typeof value !== "object") return false;
  const candidates = [value, value.author, value.user, value.creator, value.profile].filter(Boolean);
  return candidates.some((creator) => {
    const followers = objectCount(creator, ["followerCount", "followers_count", "follower_count", "followers"]);
    if (followers !== null && followers > INTIMATE_MAX_PROFILE_FOLLOWERS) return true;
    return platform === "tiktok" && (hasExplicitVerifiedFlag(creator) || hasTikTokMerchantFlag(creator));
  });
}

export function hasVerifiedCreator(value, platform) {
  if (platform !== "tiktok" && platform !== "lemon8") return false;
  if (!value || typeof value !== "object") return false;
  if ((value.uniqueId || value.unique_id || value.username || value.handle) && creatorExcludedByIntimateProfile(value, platform)) return true;
  // `owner` can refer to the logged-in account rather than the creator of this item.
  return [value.author, value.user, value.creator, value.profile]
    .some((creator) => creatorExcludedByIntimateProfile(creator, platform));
}

export function deepCollectMedia(obj, sink, entity, depth = 0, platform = "") {
  if (!obj || depth > 8) return;
  if (Array.isArray(obj)) {
    for (const v of obj) deepCollectMedia(v, sink, entity, depth + 1, platform);
    return;
  }
  if (typeof obj !== "object") return;
  if (hasVerifiedCreator(obj, platform)) return;
  if ((platform === "tiktok" || platform === "lemon8") && embeddedPostExceedsEngagementLimit(obj)) return;
  // Full video node (TikTok). These URLs usually 403 outside Chrome, so send
  // them through the browser-upload path rather than the server URL fetcher.
  const vid = obj.video || obj.Video;
  if (vid && (vid.playAddr || vid.downloadAddr || vid.PlayAddr)) {
    const url = vid.downloadAddr || vid.playAddr || vid.PlayAddr;
    if (typeof url === "string") {
      sink.add({
        content_id: String(obj.id || obj.awemeId || url) + "_video",
        content_type: "video",
        url,
        entity_name: entity,
        kind: "post",
        browser_upload: true,
        browser_upload_only: true,
        meta: { tiktok_asset_role: "video_playaddr" },
      });
    }
  }
  // cover/poster node (tiktok). TikTok video CDN URLs are often short-lived
  // and cookie-bound when fetched server-side; cover images survive much more
  // reliably and still preserve the post as media evidence.
  const coverSources = [
    obj.cover,
    obj.originCover,
    obj.dynamicCover,
    obj.video && obj.video.cover,
    obj.video && obj.video.originCover,
    obj.video && obj.video.dynamicCover,
    obj.Video && obj.Video.cover,
    obj.Video && obj.Video.originCover,
    obj.Video && obj.Video.dynamicCover,
  ];
  coverSources.forEach((cover, i) => {
    const u = typeof cover === "string"
      ? cover
      : cover && (
          (cover.urlList && cover.urlList[0]) ||
          (cover.url_list && cover.url_list[0]) ||
          cover.url ||
          cover.imageUrl ||
          cover.image_url
        );
    if (typeof u === "string" && /^https?:/.test(u)) {
      sink.add({
        content_id: String(obj.id || obj.awemeId || obj.postId || u) + "_cover_" + i,
        content_type: "photo",
        url: u,
        entity_name: entity,
        kind: "post",
        meta: { tiktok_asset_role: "cover" },
      });
    }
  });
  // image post (tiktok photo mode / lemon8)
  const imgs = (obj.imagePost && obj.imagePost.images) || obj.images || obj.imageList || obj.imageInfo;
  if (Array.isArray(imgs)) {
    imgs.forEach((im, i) => {
      const u =
        (im.imageURL && (im.imageURL.urlList || [])[0]) ||
        (im.urlList || [])[0] ||
        im.url || im.imageUrl || (im.imageInfos && im.imageInfos[0] && im.imageInfos[0].url);
      if (typeof u === "string") sink.add({ content_id: String(obj.id || obj.postId || u) + "_" + i, content_type: "photo", url: u, entity_name: entity });
    });
  }
  for (const k in obj) {
    const v = obj[k];
    if (v && typeof v === "object") deepCollectMedia(v, sink, entity, depth + 1, platform);
  }
}

// Scan embedded state for user objects (TikTok uniqueId/nickname, Lemon8 handles)
// so we record every creator/commenter we come across into social_users.
export function deepCollectUsers(obj, users, depth = 0, platform = "") {
  if (!obj || depth > 8 || users.length > 800) return;
  if (Array.isArray(obj)) { for (const v of obj) deepCollectUsers(v, users, depth + 1, platform); return; }
  if (typeof obj !== "object") return;
  if (hasVerifiedCreator(obj, platform)) return;
  const uname = obj.uniqueId || obj.unique_id || obj.handle || (obj.author && obj.author.uniqueId);
  if (typeof uname === "string" && uname && uname.length < 40) {
    users.push({
      user_id: obj.id || obj.uid || obj.userId || null, username: uname,
      display_name: obj.nickname || obj.nick_name || obj.name || null,
      profile_pic_url: obj.avatarThumb || obj.avatar_thumb || obj.avatarMedium || obj.avatar || null,
    });
  }
  for (const k in obj) { const v = obj[k]; if (v && typeof v === "object") deepCollectUsers(v, users, depth + 1, platform); }
}

// TikTok detail page structured data extraction — proactively visit video pages for comments
export async function autoScroll(times = 8, dist = 1400, pause = 1800, options = {}) {
  const maxPauseMs = options && options.maxPauseMs;
  const scrollPasses = Math.max(0, Math.min(18, Math.floor(Number(times) || 0)));
  for (let i = 0; i < scrollPasses; i++) {
    window.scrollBy(0, dist * (0.7 + Math.random() * 0.6));
    await sleep(cappedHuman(pause, maxPauseMs)); // human, irregular scroll cadence
  }
}

export const FOLLOW_SWEEP_TTL_MS = 12 * 60 * 60 * 1000;

// ownerFromStoredOrDom lives in src/shared/cooldown.js — imported at the
// top of this file.

export function collectFollowHandlesFromDom(platform, owner) {
  const users = [];
  const seen = new Set();
  const ownerLc = String(owner || "").toLowerCase();
  const reserved = /^(home|explore|search|notifications|messages|settings|i|intent|share|privacy|about|tos|login|signup)$/i;
  const patterns = platform === "threads"
    ? [/^\/@([A-Za-z0-9._]{1,30})\/?$/]
    : platform === "tiktok"
      ? [/^\/@([A-Za-z0-9._]{1,32})\/?$/]
      : [/^\/([A-Za-z0-9_]{1,20})\/?$/];
  for (const a of document.querySelectorAll("a[href]")) {
    const href = (a.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com|threads\.com|tiktok\.com)/i, "");
    let handle = "";
    for (const re of patterns) {
      const m = href.match(re);
      if (m) { handle = m[1]; break; }
    }
    if (!handle || reserved.test(handle) || handle.toLowerCase() === ownerLc) continue;
    const key = handle.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    const row = a.closest('[role="listitem"], [data-e2e], div');
    const img = row && row.querySelector && row.querySelector("img");
    users.push({
      username: handle,
      display_name: (a.innerText || "").split("\n").map((s) => s.trim()).filter(Boolean)[0] || null,
      profile_pic_url: img && (img.currentSrc || img.src) || null,
    });
  }
  return users.slice(0, 800);
}

export async function maybeSweepFollowGraph({ platform, owner, urls, homeUrl }) {
  owner = (owner || "").trim().replace(/^@/, "");
  if (!owner || !urls) return false;
  if (deferNavigationForForcedRecovery(platform)) return false;
  const stateKey = "uc_" + platform + "_follow_sweep_state";
  const lastKey = "uc_" + platform + "_follow_sweep_last_" + owner.toLowerCase();
  const active = (() => { try { return JSON.parse(localStorage.getItem(stateKey) || "null"); } catch (e) { return null; } })();
  const now = Date.now();
  const sideFromPath = (() => {
    const p = location.pathname;
    if (urls.followingPath && urls.followingPath.test(p)) return "following";
    if (urls.followersPath && urls.followersPath.test(p)) return "followers";
    return "";
  })();
  if (active && active.owner === owner && active.side && sideFromPath === active.side) {
    await autoScroll(active.side === "following" ? 10 : 8, 1200, 1800, { maxPauseMs: 3500 });
    const context = active.side === "followers" ? "follower" : "follow";
    const users = collectFollowHandlesFromDom(platform, owner);
    if (users.length) {
      await send({ type: "users", platform, context, owner: { username: owner }, users }).catch(() => {});
      clog("info", `${platform} owner graph @${owner}: ${active.side} +${users.length}`, platform);
    }
    if (active.side === "following") {
      if (!lsSet(stateKey, JSON.stringify({ owner, side: "followers" }))) return false;
      await sleep(jitter(2500));
      location.href = urls.followers;
    } else {
      if (!lsRemove(stateKey) || !lsSet(lastKey, String(now))) return false;
      await sleep(jitter(2500));
      location.href = homeUrl;
    }
    return true;
  }
  const last = parseInt(lsGet(lastKey, "0"), 10) || 0;
  if (!active && now - last > FOLLOW_SWEEP_TTL_MS) {
    if (!lsSet(stateKey, JSON.stringify({ owner, side: "following" }))) return false;
    await sleep(jitter(1500));
    location.href = urls.following;
    return true;
  }
  return false;
}


export function cappedHuman(base, maxMs) {
  const ms = human(base);
  return Number.isFinite(Number(maxMs)) && Number(maxMs) > 0
    ? Math.min(ms, Number(maxMs))
    : ms;
}

export function compactCount(s) {
  const m = String(s || "").replace(/,/g, "").match(/([\d.]+)\s*([KMB])?/i);
  if (!m) return null;
  const mult = ({ K: 1e3, M: 1e6, B: 1e9 })[(m[2] || "").toUpperCase()] || 1;
  const n = Number(m[1]) * mult;
  return Number.isFinite(n) ? Math.round(n) : null;
}

export function deferNavigationForForcedRecovery(platform) {
  if (!ONE_SHOT_RUNNING) return false;
  return /browser_content_stale|stale/i.test(ONE_SHOT_REASON || "");
}

export function forcedRecoveryMode(platform) {
  return deferNavigationForForcedRecovery(platform);
}

let _platforms: any[] = [];
export function setPlatforms(list: any[]): void { _platforms = list || []; }
export function currentPlatform() {
  const host = location.hostname;
  if (host === "twitter.com" || host.endsWith(".twitter.com")) return _platforms.find((p) => p.id === "x") || null;
  return _platforms.find((p) => [p.host, ...((p.aliasHosts) || [])]
    .filter(Boolean)
    .some((candidate) => host === candidate || host.endsWith("." + candidate))) || null;
}


export async function browserRevisitTabId() {
  const response = await send({ type: "getBrowserTabId" }, { retries: 0, timeoutMs: 5000 }).catch(() => null);
  if (!response || response.tab_id == null) return null;
  const tabId = response && Number(response.tab_id);
  return Number.isInteger(tabId) && tabId >= 0 ? tabId : null;
}

export async function browserRevisitTabState(tabId, platform, url) {
  const id = Number(tabId);
  if (!Number.isInteger(id) || id < 0) return null;
  const response = await send({
    type: "getBrowserRevisitTabState",
    tab_id: id,
    platform,
    url,
  }, { retries: 0, timeoutMs: 5000 }).catch(() => null);
  return response && response.ok ? response : null;
}

export function browserMediaRevisitPageMatches(platform, actualUrl, targetUrl) {
  try {
    const actual = new URL(actualUrl);
    const target = new URL(targetUrl);
    if (actual.pathname.replace(/\/$/, "") !== target.pathname.replace(/\/$/, "")) return false;
    const hosts = {
      instagram: new Set(["instagram.com", "www.instagram.com"]),
      threads: new Set(["threads.com", "www.threads.com", "threads.net", "www.threads.net"]),
      tiktok: new Set(["tiktok.com", "www.tiktok.com"]),
      x: new Set(["x.com", "www.x.com", "twitter.com", "www.twitter.com"]),
      facebook: new Set(["facebook.com", "www.facebook.com", "m.facebook.com"]),
      lemon8: new Set(["lemon8-app.com", "www.lemon8-app.com", "lemon8.com", "www.lemon8.com"]),
    }[platform];
    const hostOk = (hostname) => {
      const host = hostname.toLowerCase();
      if (hosts && hosts.has(host)) return true;
      if (platform === "instagram") return host === "instagram.com" || host.endsWith(".instagram.com");
      if (platform === "facebook") return host === "facebook.com" || host.endsWith(".facebook.com");
      return false;
    };
    return hostOk(actual.hostname) && hostOk(target.hostname);
  } catch (e) {
    return false;
  }
}

export async function armBrowserRevisitWatchdog(queue, platform, active) {
  if (!active || !active.content_id) return;
  await send({
    type: "browserRevisitNavigationStarted",
    queue,
    platform,
    content_id: active.content_id,
    claim_attempt: active.attempts ?? null,
    url: active.url || active.post_url || null,
    navigation_started_at: active.navigation_started_at || active.claimed_at || Date.now(),
  }, { retries: 1, timeoutMs: 8000 }).catch(() => null);
}

export function browserMediaRevisitKey(platform) { return "uc_browser_media_revisit_active_" + platform; }

export async function currentBrowserMediaRevisit(platform) {
  const key = browserMediaRevisitKey(platform);
  try {
    const stored = await chrome.storage.local.get([key]);
    const active = stored && stored[key] ? stored[key] : null;
    if (active && active.content_id && active.platform === platform) return active;
    if (active) await chrome.storage.local.remove([key]).catch(() => {});
  } catch (_) {}
  try {
    const legacy = JSON.parse(localStorage.getItem(key) || "null");
    if (legacy && legacy.content_id && legacy.platform === platform) {
      await chrome.storage.local.set({ [key]: legacy }).catch(() => {});
      lsRemove(key);
      return legacy;
    }
    lsRemove(key);
  } catch (e) {
    lsRemove(key);
  }
  return null;
}

export async function saveBrowserMediaRevisitState(platform, value) {
  const key = browserMediaRevisitKey(platform);
  try {
    await chrome.storage.local.set({ [key]: value });
    lsRemove(key);
    return true;
  } catch (e) {
    return false;
  }
}

export async function clearBrowserMediaRevisitState(platform) {
  const key = browserMediaRevisitKey(platform);
  try { await chrome.storage.local.remove([key]); } catch (_) {}
  lsRemove(key);
}

export async function reportBrowserRecoveryProbe(platform, username, meta = {}) {
  if (!forcedRecoveryMode(platform)) return null;
  send({
    type: "ingest",
    platform,
    username: username || "unknown",
    items: [],
    record_empty: true,
    probe_reason: "forced_recovery_started",
    probe_meta: {
      url: location.href,
      content_counts: pageContentCounts(),
      ...meta,
    },
  }, { timeoutMs: 8000 }).catch(() => null);
  return null;
}

export function browserMediaRevisitUrlOk(platform, url) {
  if (!url || !/^https?:\/\//i.test(url)) return false;
  try {
    const u = new URL(url);
    if (platform === "x") {
      return /^(x|twitter)\.com$/i.test(u.hostname.replace(/^www\./, "")) &&
        /^\/[A-Za-z0-9_]{1,20}\/status\/\d+/.test(u.pathname);
    }
    if (platform === "threads") {
      return /^(threads\.com|threads\.net)$/i.test(u.hostname.replace(/^www\./, "")) &&
        /^\/@[^/]+\/post\//.test(u.pathname);
    }
    if (platform === "instagram") {
      return /(^|\.)instagram\.com$/i.test(u.hostname) &&
        /^\/(?:p|reel|reels|tv|stories)\//.test(u.pathname);
    }
    if (platform === "tiktok") {
      return /^(?:www\.)?tiktok\.com$/i.test(u.hostname) &&
        /^\/@[^/]+\/(?:video|photo)\/\d+\/?$/i.test(u.pathname);
    }
    if (platform === "facebook") {
      return /(^|\.)facebook\.com$/i.test(u.hostname) &&
        (/\/(posts|photos|videos)\//.test(u.pathname) ||
          /^\/(?:photo|permalink|story)\.php/i.test(u.pathname));
    }
    if (platform === "lemon8") {
      return /lemon8/i.test(u.hostname) &&
        (/\/@[^/]+/.test(u.pathname) || /\/\d{6,}/.test(u.pathname));
    }
  } catch (e) {}
  return false;
}

export async function sendBrowserMediaRevisitResult(platform, active, result) {
  if (!active || !active.content_id) return false;
  const payload = result || active.result_pending || {
    type: "browserMediaRevisitResult",
    platform,
    content_id: active.content_id,
    claim_attempt: active.attempts ?? null,
    status: "failed",
    reason: "detail_result_missing",
    username: active.username || null,
  };
  const response = await send(payload, { retries: 2, timeoutMs: 12000 }).catch(() => null);
  if (response && response.ok) {
    await clearBrowserMediaRevisitState(platform);
    return true;
  }
  await saveBrowserMediaRevisitState(platform, {
    ...active,
    platform,
    result_pending: payload,
  });
  return false;
}


export let _igRevisitBudgetHooks: {
  has?: () => boolean;
  consume?: () => boolean;
} | null = null;
export function setInstagramRevisitBudgetHooks(hooks: {
  has?: () => boolean;
  consume?: () => boolean;
}): void {
  _igRevisitBudgetHooks = hooks;
}

export async function maybeStartBrowserMediaRevisit(platform, owner, { allowNew = true } = {}) {
  if (!BROWSER_MEDIA_REVISIT_PLATFORMS.has(platform)) return null;
  if (deferBrowserMediaRevisitForForcedRecovery(platform)) return null;
  const active = await currentBrowserMediaRevisit(platform);
  if (active) {
    if (active.result_pending) {
      await sendBrowserMediaRevisitResult(platform, active);
      return { ...active, navigating: true };
    }
    const activeUrl = active.url || active.post_url;
    if (!browserMediaRevisitUrlOk(platform, activeUrl)) {
      await sendBrowserMediaRevisitResult(platform, active, {
        type: "browserMediaRevisitResult",
        platform,
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status: "unavailable",
        reason: "missing_revisit_url",
        username: active.username || owner || null,
      });
      return { ...active, navigating: true };
    }
    const tabId = await browserRevisitTabId();
    if (tabId === null) return { ...active, navigating: true };
    if (active.tab_id != null && Number(active.tab_id) !== tabId) {
      const ownerTab = await browserRevisitTabState(active.tab_id, platform, activeUrl);
      const heartbeat = Number(active.owner_heartbeat_at || active.navigation_started_at || active.claimed_at || 0);
      const age = Date.now() - heartbeat;
      const ownerAtTarget = Boolean(ownerTab && ownerTab.exists && ownerTab.at_target);
      const timeout = ownerTab
        ? (ownerAtTarget ? BROWSER_REVISIT_RESULT_TIMEOUT_MS : BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS)
        : BROWSER_REVISIT_RESULT_TIMEOUT_MS;
      const reason = ownerTab && ownerTab.exists === false
        ? "detail_tab_closed"
        : age > timeout
          ? (ownerTab ? (ownerAtTarget ? "detail_result_timeout" : "detail_navigation_timeout") : "detail_tab_owner_unresponsive")
          : null;
      if (reason) {
        await sendBrowserMediaRevisitResult(platform, active, {
          type: "browserMediaRevisitResult",
          platform,
          content_id: active.content_id,
          claim_attempt: active.attempts ?? null,
          status: "failed",
          reason,
          username: active.username || owner || null,
        });
      }
      return { ...active, navigating: true };
    }
    if (active.tab_id == null) {
      if (!browserMediaRevisitPageMatches(platform, location.href, activeUrl)) {
        await sendBrowserMediaRevisitResult(platform, active, {
          type: "browserMediaRevisitResult",
          platform,
          content_id: active.content_id,
          claim_attempt: active.attempts ?? null,
          status: "failed",
          reason: "detail_tab_owner_missing",
          username: active.username || owner || null,
        });
        return { ...active, navigating: true };
      }
      active.tab_id = tabId;
    }
    active.owner_heartbeat_at = Date.now();
    if (!(await saveBrowserMediaRevisitState(platform, active))) {
      await sendBrowserMediaRevisitResult(platform, active, {
        type: "browserMediaRevisitResult",
        platform,
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status: "deferred",
        reason: "browser_storage_unavailable",
        username: active.username || owner || null,
      });
      return null;
    }
    await armBrowserRevisitWatchdog("browser", platform, active);
    if (!browserMediaRevisitPageMatches(platform, location.href, activeUrl) &&
        Date.now() - Number(active.navigation_started_at || active.claimed_at || Date.now()) > BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS) {
      await sendBrowserMediaRevisitResult(platform, active, {
        type: "browserMediaRevisitResult",
        platform,
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status: "failed",
        reason: "detail_navigation_timeout",
        username: active.username || owner || null,
      });
      clog("warn", `${platform.toUpperCase()} detail navigation timed out for ${active.content_id}`, platform);
      return { ...active, navigating: true };
    }
    if (!browserMediaRevisitPageMatches(platform, location.href, activeUrl)) {
      clog("info", `${platform.toUpperCase()} detail revisit resuming for ${active.content_id}`, platform);
      await sleep(jitter(900));
      location.href = activeUrl;
      return { ...active, url: activeUrl, navigating: true };
    }
    return active;
  }
  if (!allowNew) return null;
  const tabId = await browserRevisitTabId();
  if (tabId === null) return null;
  if (platform === "instagram" && _igRevisitBudgetHooks?.has && !_igRevisitBudgetHooks.has()) return null;
  const reply = await send(
    { type: "getBrowserMediaRevisitTarget", platform, owner: owner || null },
    { retries: 0, timeoutMs: 8000 }
  ).catch(() => null);
  const target = reply && reply.target;
  if (!target || !target.content_id) return null;
  const claim = { ...target, platform, tab_id: tabId };
  if (platform === "instagram" && _igRevisitBudgetHooks?.consume && !_igRevisitBudgetHooks.consume()) {
    await sendBrowserMediaRevisitResult(platform, claim, {
      type: "browserMediaRevisitResult",
      platform,
      content_id: target.content_id,
      claim_attempt: target.attempts ?? null,
      status: "deferred",
      reason: "instagram_revisit_budget_race",
      username: target.username || owner || null,
    });
    return { ...target, platform, navigating: true };
  }
  const url = target.post_url;
  if (!browserMediaRevisitUrlOk(platform, url)) {
    await sendBrowserMediaRevisitResult(platform, claim, {
      type: "browserMediaRevisitResult",
      platform,
      content_id: target.content_id,
      claim_attempt: target.attempts ?? null,
      status: "unavailable",
      reason: "missing_revisit_url",
      username: target.username || owner || null,
    });
    return { ...target, platform, navigating: true };
  }
  const now = Date.now();
  const state = {
    ...claim,
    url,
    claimed_at: now,
    navigation_started_at: now,
    owner_heartbeat_at: now,
  };
  if (!(await saveBrowserMediaRevisitState(platform, state))) {
    await sendBrowserMediaRevisitResult(platform, claim, {
      type: "browserMediaRevisitResult",
      platform,
      content_id: target.content_id,
      claim_attempt: target.attempts ?? null,
      status: "deferred",
      reason: "browser_storage_unavailable",
      username: target.username || owner || null,
    });
    return null;
  }
  await armBrowserRevisitWatchdog("browser", platform, state);
  if (location.href !== url) {
    clog("info", `${platform.toUpperCase()} detail revisit queued for ${target.content_id}`, platform);
    await sleep(jitter(900));
    location.href = url;
    return { ...state, navigating: true };
  }
  return state;
}

export async function finishBrowserMediaRevisit(platform, active, response, observed, username) {
  if (!active || !active.content_id) return;
  const upload = response && response.upload ? response.upload : {};
  const attempted = Number(upload.attempted || 0);
  const deferred = Number(upload.deferred || 0);
  const accepted = Number(upload.accepted ?? upload.stored ?? 0);
  const stored = Number(upload.stored ?? accepted ?? 0);
  const allDeferred = observed > 0 && accepted === 0 && deferred > 0;
  const status = allDeferred
    ? "deferred"
    : (observed > 0 && (!attempted || accepted > 0) ? "success" : (observed > 0 ? "failed" : "no_media"));
  const reason = allDeferred
    ? "deferred_upload_budget"
    : (observed > 0
      ? (attempted && accepted <= 0 ? "detail_page_upload_failed" : "detail_page_harvested")
      : "detail_page_no_media");
  await sendBrowserMediaRevisitResult(platform, active, {
    type: "browserMediaRevisitResult",
    platform,
    content_id: active.content_id,
    claim_attempt: active.attempts ?? null,
    status,
    reason,
    observed,
    stored,
    username: username || active.username || null,
  });
}

export function markBrowserMediaRevisitItems(platform, sink, active) {
  if (!active || !active.content_id || !sink || !Array.isArray(sink.items)) return;
  const hasVideo = sink.items.some((it) =>
    it && (String(it.content_type || "").toLowerCase() === "video" || it.browser_upload_only === true)
  );
  sink.items.forEach((it) => {
    const isVideo = String(it && it.content_type || "").toLowerCase() === "video" || (it && it.browser_upload_only === true);
    const isTarget = it && it.content_id && String(it.content_id) === String(active.content_id);
    if (!hasVideo || isVideo || isTarget) {
      it.browser_upload = true;
    }
    it.meta = {
      ...(it.meta || {}),
      revisit_content_id: active.content_id,
      revisit_reason: active.reason || null,
      revisit_platform: platform,
    };
  });
}

export const BROWSER_MEDIA_REVISIT_PLATFORMS = new Set(["instagram", "x", "threads", "facebook", "lemon8"]);

export async function fbWalkGet(key, dflt) {
  try { const r = await chrome.storage.local.get(key); return r[key] ?? dflt; } catch (e) { return dflt; }
}

export async function fbWalkSet(key, value) {
  try { await chrome.storage.local.set({ [key]: value }); } catch (e) {}
}

export function deferBrowserMediaRevisitForForcedRecovery(platform) {
  if (!ONE_SHOT_RUNNING) return false;
  if (!BROWSER_MEDIA_REVISIT_PLATFORMS.has(platform)) return false;
  return /browser_content_stale|manual|stale/i.test(ONE_SHOT_REASON || "");
}

export function parseEmbeddedState(ids) {
  for (const id of ids) {
    const el = document.getElementById(id);
    if (el && el.textContent) {
      try { return JSON.parse(el.textContent); } catch (e) {}
    }
  }
  return null;
}

export function textOf(sel, root = document) {
  try {
    const el = root.querySelector(sel);
    return el ? (el.innerText || el.textContent || "").trim() : null;
  } catch (e) { return null; }
}

export function instagramVerifiedBadge(root) {
  if (!root || !root.querySelectorAll) return false;
  const elements = [root, ...root.querySelectorAll("svg[aria-label], [title], header, a")];
  return elements.some((element) => [
    element.getAttribute && element.getAttribute("aria-label"),
    element.getAttribute && element.getAttribute("title"),
    element.textContent,
  ].some((label) => {
    const normalized = String(label || "").normalize("NFKC").trim().toLowerCase();
    if (/\bnot\b.{0,16}\bverified\b|\b(?:un|non)[\s-]*verified\b/.test(normalized)) return false;
    return /\bverified\b/.test(normalized) || /\bsponsored\b/.test(normalized) || /\bsuggested for you\b/.test(normalized);
  }));
}

export function threadsVerifiedBadge(root) {
  if (!root || !root.querySelectorAll) return false;
  const authorLink = root.matches && root.matches('a[href*="/@"]')
    ? root : root.querySelector('a[href*="/@"]');
  if (!authorLink) return false;
  const authorRegion = authorLink.closest("header") || authorLink.parentElement;
  if (!authorRegion) return false;
  const elements = [authorRegion, ...authorRegion.querySelectorAll("[aria-label],[title]")];
  return elements.some((element) => [
    element.getAttribute && element.getAttribute("aria-label"),
    element.getAttribute && element.getAttribute("title"),
  ].some((label) => {
    const normalized = String(label || "").normalize("NFKC").trim().toLowerCase();
    if (/\bnot\b.{0,16}\bverified\b|\b(?:un|non)[\s-]*verified\b/.test(normalized)) return false;
    return /\bverified\b/.test(normalized);
  }));
}

export function xVerifiedBadge(root) {
  if (!root || root.nodeType === 9) return false;
  const nameRegion = root.matches && root.matches('[data-testid="User-Name"],[data-testid="UserName"]')
    ? root
    : root.querySelector && root.querySelector('[data-testid="User-Name"],[data-testid="UserName"]');
  if (!nameRegion) return false;
  return Boolean(nameRegion.querySelector(
    '[data-testid="icon-verified"], [aria-label="Verified account"], [aria-label="Verified"]'
  ));
}

export function allowForYouFeedPass(platform) {
  try {
    return lsGet("uc_allow_for_you_feed", "0") === "1"
      || lsGet("uc_" + platform + "_allow_for_you_feed", "0") === "1";
  } catch (e) {
    return false;
  }
}
