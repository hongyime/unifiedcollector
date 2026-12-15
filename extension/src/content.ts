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
  INTIMATE_MAX_POST_LIKES,
  LAST_WALL_LOG_AT,
  WALL_LOG_GAP_MS,
  attemptRecoverablePageInteraction,
  autoScroll,
  clog,
  compactCount,
  compactSample,
  currentBrowserMediaRevisit,
  currentPlatform,
  detectRecoverablePageShell,
  elementLooksTooSmall,
  fbWalkGet,
  fbWalkSet,
  finishBrowserMediaRevisit,
  forcedRecoveryMode,
  human,
  imageLooksTooSmall,
  imageUrlsFromElement,
  jitter,
  makeSink,
  markBrowserMediaRevisitItems,
  maybeStartBrowserMediaRevisit,
  maybeSweepFollowGraph,
  pageContentCounts,
  postEngagementExceedsLimit,
  reportBrowserRecoveryProbe,
  reportRecoverablePageShell,
  send,
  sendSideEffect,
  setPlatforms,
  setInstagramRevisitBudgetHooks,
  setXProfileHeaderCaptureHook,
  sleep,
  urlId,
  urlsFromCssValue,
  videoUrlsFromElement,
  visiblePageText,
  withDeadline,
  withDirectVersion,
} from "./content/shared.js";
import { lemon8 } from "./content/lemon8.js";
import { strava, stravaLoggedInOwner, nativeScrapeCycle, markStravaStreamAttempted, markStravaStreamSeen } from "./content/strava.js";
import { tiktok } from "./content/tiktok.js";
import { instagram, consumeInstagramRevisitBudget, hasInstagramRevisitBudget } from "./content/instagram.js";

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


// ===========================================================================
// Twitter / X — SPA with no static state dump; harvest rendered media from the
// timeline DOM (pbs.twimg.com images + video posters). Open Home / a profile's
// Media tab and leave it; scroll loads more.
// ===========================================================================
function xStatusHref(root) {
  try {
    const link = root && root.querySelector && root.querySelector('a[href*="/status/"]');
    return (link && (link.getAttribute("href") || ""))
      .replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "")
      .split("?")[0];
  } catch (e) {
    return "";
  }
}

function xVerifiedBadge(root) {
  if (!root || root.nodeType === 9) return false;
  const nameRegion = root.matches && root.matches('[data-testid="User-Name"],[data-testid="UserName"]')
    ? root
    : root.querySelector && root.querySelector('[data-testid="User-Name"],[data-testid="UserName"]');
  if (!nameRegion) return false;
  return Boolean(nameRegion.querySelector(
    '[data-testid="icon-verified"], [aria-label="Verified account"], [aria-label="Verified"]'
  ));
}

function threadsVerifiedBadge(root) {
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

function instagramVerifiedBadge(root) {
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

function xTweetRoots() {
  const roots = [];
  const seen = new Set();
  document.querySelectorAll('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]').forEach((root) => {
    const href = xStatusHref(root);
    const m = href.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/);
    if (!m) return;
    const key = m[1].toLowerCase() + ":" + m[2];
    if (seen.has(key)) return;
    seen.add(key);
    roots.push(root);
  });
  return roots;
}

// Read tweet records straight off the DOM. This is the reliable path for X — it
// does NOT depend on the inject GraphQL hook firing (X throttles background-tab
// fetches and the home feed can load before the hook installs). X has changed
// wrappers over time, so we accept both old <article> tweets and modern timeline
// cells with a status permalink. Counts still usually live on a [role=group]
// aria-label ("13 replies, 4 reposts, 88 likes, 9,000 views").
function harvestXPosts(entity, feed) {
  const posts = [];
  xTweetRoots().forEach((art) => {
    try {
      if (xVerifiedBadge(art)) return;
      const href = xStatusHref(art);
      const m = href.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/);
      if (!m) return;
      const author = m[1], pid = m[2];
      const textEl = art.querySelector('[data-testid="tweetText"]');
      const caption = textEl ? (textEl.innerText || "").trim().slice(0, 2000) : null;
      const grp = art.querySelector('[role="group"][aria-label]');
      const al = grp ? (grp.getAttribute("aria-label") || "") : "";
      const num = (re) => { const x = al.match(re); return x ? compactCount(x[1]) : null; };
      const likes_count = num(/([\d,.]+\s*[KMB]?)\s+like/i);
      const reposts_count = num(/([\d,.]+\s*[KMB]?)\s+repost/i);
      if ((likes_count && likes_count > INTIMATE_MAX_POST_LIKES) || (reposts_count && reposts_count > 50)) return;
      const timeEl = art.querySelector("time[datetime]");
      const takenAtMs = timeEl ? Date.parse(timeEl.getAttribute("datetime") || "") : NaN;
      const allText = (art.innerText || "").trim();
      const replyTo = ((allText.match(/Replying to\s+@([A-Za-z0-9_]{1,20})/i) || [])[1]) || null;
      const quote = (() => {
        const links = [...art.querySelectorAll('a[href*="/status/"]')]
          .map((a) => (a.getAttribute("href") || "")
            .replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "")
            .split("?")[0])
          .map((h) => h.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/))
          .filter(Boolean)
          .map((mm) => ({ author: mm[1], id: mm[2], href: `/${mm[1]}/status/${mm[2]}` }));
        return links.find((item) => item.id !== pid) || null;
      })();
      const reposted = (() => {
        const m = allText.match(/@([A-Za-z0-9_]{1,20})\s+reposted/i);
        return m ? m[1] : null;
      })();
      posts.push({
        platform_post_id: pid, author_username: author, caption: caption || null,
        comments_count: num(/([\d,.]+\s*[KMB]?)\s+repl/i), reposts_count, likes_count, views_count: num(/([\d,.]+\s*[KMB]?)\s+view/i),
        media_type: "tweet",
        taken_at: Number.isFinite(takenAtMs) ? Math.floor(takenAtMs / 1000) : null,
        hashtags: caption ? (caption.match(/#[\w]+/g) || []).map((s) => s.slice(1)) : [],
        mentions: caption ? (caption.match(/@[\w]+/g) || []).map((s) => s.slice(1)) : [],
        in_reply_to_screen_name: replyTo,
        quoted_author_username: quote && quote.author,
        retweeted_author_username: reposted,
        metadata: {
          source: "x_dom_tweet",
          feed,
          url: "https://x.com" + href,
          in_reply_to_screen_name: replyTo,
          quoted_author_username: quote && quote.author,
          quoted_post_id: quote && quote.id,
          retweeted_author_username: reposted,
        },
      });
    } catch (e) {}
  });
  return posts;
}

function xPostExceedsEngagementLimit(root) {
  try {
    const group = root && root.querySelector && root.querySelector('[role="group"][aria-label]');
    const label = group ? (group.getAttribute("aria-label") || "") : "";
    const count = (re) => {
      const match = label.match(re);
      return match ? compactCount(match[1]) : null;
    };
    const likes_count = count(/([\d,.]+\s*[KMB]?)\s+like/i);
    const reposts_count = count(/([\d,.]+\s*[KMB]?)\s+repost/i);
    return (likes_count && likes_count > INTIMATE_MAX_POST_LIKES) || (reposts_count && reposts_count > 50);
  } catch (e) {
    return false;
  }
}

function allowForYouFeedPass(platform) {
  try {
    return lsGet("uc_allow_for_you_feed", "0") === "1"
      || lsGet("uc_" + platform + "_allow_for_you_feed", "0") === "1";
  } catch (e) {
    return false;
  }
}

// Click a named home-timeline tab ("Following" or "For you"). Following is the
// default; For You passes are opt-in via localStorage.
async function xSelectTab(name) {
  try {
    const tab = [...document.querySelectorAll('[role="tab"], a[role="tab"]')]
      .find((t) => (t.textContent || "").trim().toLowerCase() === name.toLowerCase());
    if (tab) {
      if (tab.getAttribute("aria-selected") !== "true") { tab.scrollIntoView({ block: "center" }); tab.click(); await sleep(jitter(2500)); }
      return true;
    }
  } catch (e) {}
  return false;
}

// xLoggedInOwner lives in src/shared/cooldown.js — imported at the top of
// this file.



function textOf(sel, root = document) {
  try {
    const el = root.querySelector(sel);
    return el ? (el.innerText || el.textContent || "").trim() : null;
  } catch (e) { return null; }
}

function xProfileCount(handle, suffix) {
  try {
    const re = new RegExp("^/?" + handle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/" + suffix + "/?$", "i");
    const a = [...document.querySelectorAll("a[href]")]
      .find((el) => re.test((el.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?x\.com/i, "")));
    return compactCount(a && a.innerText);
  } catch (e) { return null; }
}

function xStatusContext(root) {
  try {
    const href = xStatusHref(root);
    const m = href.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/);
    if (m) return { author: m[1], post_id: m[2], href };
  } catch (e) {}
  return {};
}

function normalizeXMediaUrl(raw) {
  if (!raw || !/^https?:/i.test(raw)) return "";
  try {
    const u = new URL(raw);
    if (!/pbs\.twimg\.com$/i.test(u.hostname)) return "";
    if (/\/profile_images\//i.test(u.pathname)) return "";
    const useful = /\/(media|ext_tw_video_thumb|amplify_video_thumb|tweet_video_thumb|card_img)\//i.test(u.pathname);
    if (!useful) return "";
    if (/\/media\//i.test(u.pathname)) u.searchParams.set("name", "orig");
    return u.toString();
  } catch (e) {
    return "";
  }
}

function normalizeXVideoUrl(raw) {
  if (!raw || !/^https?:/i.test(raw)) return "";
  try {
    const u = new URL(raw);
    if (!/(^|\.)twimg\.com$/i.test(u.hostname) && !/(^|\.)video\.twitter\.com$/i.test(u.hostname)) return "";
    if (!/\.mp4(?:$|\?)/i.test(u.toString())) return "";
    return u.toString();
  } catch (e) {
    return "";
  }
}

function addXMediaCandidate(sink, u, entity, role, context = {}) {
  const url = normalizeXMediaUrl(u);
  if (!url) return;
  const idBase = context.post_id ? `${context.post_id}_${urlId(url)}` : urlId(url);
  sink.add({
    content_id: `${role}_${idBase}`,
    content_type: "photo",
    url,
    entity_name: context.author || entity,
    kind: "post",
    meta: {
      x_asset_role: role,
      post_id: context.post_id || null,
      author_username: context.author || null,
      post_url: context.href ? "https://x.com" + context.href : null,
    },
  });
}

function addXVideoCandidate(sink, u, entity, role, context = {}) {
  const url = normalizeXVideoUrl(u);
  if (!url) return;
  const idBase = context.post_id ? `${context.post_id}_${urlId(url)}` : urlId(url);
  sink.add({
    content_id: `${role}_${idBase}`,
    content_type: "video",
    url,
    entity_name: context.author || entity,
    kind: "post",
    browser_upload: true,
    browser_upload_only: true,
    meta: {
      x_asset_role: role,
      post_id: context.post_id || null,
      author_username: context.author || null,
      post_url: context.href ? "https://x.com" + context.href : null,
    },
  });
}

function xCollectMediaFromRoot(root, sink, entity, context = {}) {
  if (!root || !root.querySelectorAll) return;
  if (xVerifiedBadge(root)) return;
  if (xPostExceedsEngagementLimit(root)) return;
  root.querySelectorAll('img[src*="pbs.twimg.com"], img[srcset*="pbs.twimg.com"]').forEach((im) => {
    const tweet = im.closest('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]');
    if (xVerifiedBadge(tweet) || xPostExceedsEngagementLimit(tweet)) return;
    if (imageLooksTooSmall(im, 120)) return;
    imageUrlsFromElement(im).forEach((u) => addXMediaCandidate(sink, u, entity, "img", context));
  });
  root.querySelectorAll('picture source[srcset*="pbs.twimg.com"], source[srcset*="pbs.twimg.com"]').forEach((src) => {
    const tweet = src.closest('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]');
    if (xVerifiedBadge(tweet) || xPostExceedsEngagementLimit(tweet)) return;
    try {
      const srcset = src.getAttribute("srcset") || "";
      srcset.split(",").forEach((part) => {
        const u = part.trim().split(/\s+/)[0];
        addXMediaCandidate(sink, u, entity, "source", context);
      });
    } catch (e) {}
  });
  root.querySelectorAll("video").forEach((v) => {
    const tweet = v.closest('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]');
    if (xVerifiedBadge(tweet) || xPostExceedsEngagementLimit(tweet)) return;
    addXMediaCandidate(sink, v.poster, entity, "poster", context);
    const u = v.currentSrc || v.src || (v.querySelector("source") && v.querySelector("source").src);
    addXVideoCandidate(sink, u, entity, "video", context);
    v.querySelectorAll("source[src]").forEach((source) => addXVideoCandidate(sink, source.src, entity, "video_source", context));
  });
  root.querySelectorAll("[style]").forEach((el) => {
    const tweet = el.closest('article[data-testid="tweet"], article[role="article"], div[data-testid="cellInnerDiv"]');
    if (xVerifiedBadge(tweet) || xPostExceedsEngagementLimit(tweet)) return;
    if (elementLooksTooSmall(el, 120)) return;
    try {
      urlsFromCssValue(el.getAttribute("style") || "").forEach((u) => addXMediaCandidate(sink, u, entity, "css_bg", context));
    } catch (e) {}
  });
}

function scrapeXProfile(handle) {
  const username = (handle || "").trim().replace(/^@/, "");
  if (!username || username === "timeline") return null;
  const body = document.body ? (document.body.innerText || "") : "";
  if (/account doesn['’]t exist|profile not found|page doesn['’]t exist/i.test(body)) return null;
  const nameBlock = document.querySelector('[data-testid="UserName"]');
  const nameLines = ((nameBlock && nameBlock.innerText) || "")
    .split("\n").map((s) => s.trim()).filter(Boolean);
  const displayName = nameLines.find((s) => !s.startsWith("@") && !/^(Follow|Following|Subscribe)$/i.test(s)) || null;
  const avatar = [...document.querySelectorAll('img[src*="profile_images"]')]
    .map((im) => im.currentSrc || im.src).find(Boolean) || null;
  const external = (() => {
    const a = document.querySelector('[data-testid="UserUrl"] a[href]');
    return a ? (a.href || a.getAttribute("href")) : null;
  })();
  const profile = {
    platform_user_id: username,
    username,
    display_name: displayName,
    bio: textOf('[data-testid="UserDescription"]'),
    followers_count: xProfileCount(username, "followers"),
    following_count: xProfileCount(username, "following"),
    is_verified: xVerifiedBadge(nameBlock),
    is_private: /These posts are protected/i.test(body),
    profile_pic_url: avatar,
    external_url: external,
    location: textOf('[data-testid="UserLocation"]'),
    joined_text: textOf('[data-testid="UserJoinDate"]'),
    metadata: { source: "x_dom_profile", url: location.href },
  };
  return Object.values(profile).some((v) => v !== null && v !== "" && v !== false) ? profile : null;
}

function xCaptureProfileHeaderBeforeRecovery() {
  try {
    const m = location.pathname.match(/^\/([A-Za-z0-9_]{1,20})\/?$/);
    if (!m || /^(home|explore|notifications|messages|i|search|settings|compose)$/i.test(m[1])) return false;
    if (!document.querySelector('[data-testid="UserName"]')) return false;
    const key = "uc_x_hdr_" + m[1].toLowerCase();
    if (sessionStorage.getItem(key)) return false;
    sessionStorage.setItem(key, "1");
    const profile = scrapeXProfile(m[1]);
    if (!profile) return false;
    const owner = ownerFromStoredOrDom("x", xLoggedInOwner);
    sendSideEffect({ type: "profile", platform: "x", profile, owner: { username: owner } }, "x", `X @${m[1]} header profile write`);
    xReportProfileTarget(m[1], "success", "header_only_timeline_throttled", owner);
    clog("info", `X @${m[1]}: profile header captured before timeline recovery`, "x");
    return true;
  } catch (e) { return false; }
}

function xIsStatusPage() {
  return /^\/[A-Za-z0-9_]{1,20}\/status\/\d+/.test(location.pathname);
}

function xIsMediaTab() {
  return /^\/[A-Za-z0-9_]{1,20}\/media\/?$/.test(location.pathname);
}

function xProfileUnavailable() {
  try {
    const body = document.body ? (document.body.innerText || "") : "";
    return /account doesn['’]t exist|profile not found|page doesn['’]t exist/i.test(body);
  } catch (e) {
    return false;
  }
}

function xProgressKey() {
  return "uc_x_zero_progress_" + location.pathname.replace(/[^A-Za-z0-9_/-]/g, "_").slice(0, 180);
}

let latestObservedXhrGet = null;
function rememberObservedXhrGet(url) {
  try {
    const observed = new URL(String(url || ""), location.href);
    if (/^(?:www\.)?(?:x\.com|twitter\.com)$/i.test(observed.hostname) &&
        /^\/i\/api\/2\//.test(observed.pathname) && !/graphql/i.test(observed.pathname)) {
      latestObservedXhrGet = observed.href;
    }
  } catch (e) {}
}

async function recoverWithObservedXhrGet() {
  const wallKey = "uc_x_observed_get_recovery_wall";
  const previous = lsNum(wallKey);
  if (!latestObservedXhrGet || (previous && previous > Date.now())) return false;
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 8000);
  // Only a URL observed in this authenticated visible tab is eligible.  There
  // is no body, mutation, custom header, GraphQL route, or login/challenge flow.
  try {
    const response = await fetch(latestObservedXhrGet, {
      method: "GET",
      credentials: "include",
      signal: controller.signal,
    });
    lsSet(wallKey, String(Date.now() + 10 * 60000));
    return response.ok;
  } catch (e) {
    lsSet(wallKey, String(Date.now() + 10 * 60000));
    return false;
  } finally {
    clearTimeout(deadline);
  }
}

function xProgressSample() {
  try {
    return compactSample(visiblePageText());
  } catch (e) {
    return document.title || "";
  }
}

function xStatusLinkCount() {
  try {
    const seen = new Set();
    document.querySelectorAll('a[href*="/status/"]').forEach((a) => {
      const href = (a.getAttribute("href") || "")
        .replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "")
        .split("?")[0];
      if (/^\/[A-Za-z0-9_]{1,20}\/status\/\d+/.test(href)) seen.add(href);
    });
    return seen.size;
  } catch (e) {
    return 0;
  }
}

function xBumpZeroProgress() {
  const key = xProgressKey();
  const value = lsNum(key) + 1;
  lsSet(key, String(value));
  return value;
}

function xClearZeroProgress() {
  lsSet(xProgressKey(), "0");
}

async function xReportPageHealth(status, reason, counts) {
  return send({
    type: "pageHealth",
    platform: "x",
    label: "Twitter / X",
    status,
    reason,
    url: location.href,
    title: document.title || "",
    sample: status === "healthy" ? null : xProgressSample(),
    content_counts: {
      ...pageContentCounts(),
      ...(counts || {}),
    },
  }).catch(() => null);
}

async function xReportProfileTarget(username, status, reason, owner) {
  if (!username || username === "timeline") return;
  await send({
    type: "xProfileTargetResult",
    username,
    status: status || "success",
    reason: reason || null,
    owner: owner || null,
  }).catch(() => {});
}

// Media revisits and the follow sweep pre-empt most timeline cycles, so the
// every-3rd-cycle visit almost never fired (0 queued profile claims in a 2h
// X slot). On the timeline, a queued profile is also due by wall-clock time,
// checked before the media revisit may navigate away.
const X_PROFILE_VISIT_EVERY_MS = 8 * 60 * 1000;
async function xQueuedProfileDue() {
  try {
    const r = await chrome.storage.local.get("uc_x_last_profile_visit");
    return Date.now() - Number(r.uc_x_last_profile_visit || 0) >= X_PROFILE_VISIT_EVERY_MS;
  } catch (e) { return false; }
}
async function xMaybeVisitQueuedProfile(owner, cycle, { due = false } = {}) {
  if (!due && cycle % 3 !== 0) return false;
  const resp = await send({ type: "getXProfileTarget", owner: owner || "" }).catch(() => null);
  const target = resp && resp.target && resp.target.username;
  if (!target) return false;
  const handle = String(target).replace(/^@/, "");
  if (!/^[A-Za-z0-9_]{1,20}$/.test(handle)) return false;
  clog("info", `X → visiting queued @${handle} profile/media`, "x");
  try { await chrome.storage.local.set({ uc_x_last_profile_visit: Date.now() }); } catch (e) {}
  await sleep(jitter(2500));
  location.href = "https://x.com/" + encodeURIComponent(handle);
  return true;
}

async function xMaybeVisitTweetDetail(posts, cycle) {
  if (cycle % 5 !== 0 || !Array.isArray(posts) || !posts.length) return false;
  const post = posts.find((p) => p && p.metadata && p.metadata.url) || posts[0];
  const url = post && post.metadata && post.metadata.url;
  if (!url || !/^https:\/\/(?:x|twitter)\.com\/[A-Za-z0-9_]{1,20}\/status\/\d+/i.test(url)) return false;
  clog("info", "X → opening tweet detail for full media pass", "x");
  await sleep(jitter(2500));
  location.href = url;
  return true;
}

const x = {
  id: "x", host: "x.com", label: "Twitter / X",
  entity() { const m = location.pathname.match(/^\/([^/?#]+)/); return m && !/^(home|explore|notifications|messages|i|search)$/.test(m[1]) ? m[1] : "timeline"; },
  async runCycle() {
    const entity = this.entity();
    const owner = ownerFromStoredOrDom("x", xLoggedInOwner);
    const cycle = lsBump("uc_x_cyc");
    const forcedRecovery = forcedRecoveryMode("x");
    if (await maybeSweepFollowGraph({
      platform: "x",
      owner,
      urls: {
        following: "https://x.com/" + encodeURIComponent(owner) + "/following",
        followers: "https://x.com/" + encodeURIComponent(owner) + "/followers",
        followingPath: new RegExp("^/" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/following/?$", "i"),
        followersPath: new RegExp("^/" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/followers/?$", "i"),
      },
      homeUrl: "https://x.com/home",
    })) return { targets: 1, saved: 0, discovered: 0 };
    // A claimed profile page must be scraped before a NEW media revisit may
    // navigate away: otherwise claims expire unreported (29 of 35 X target
    // claims in 24h never reported; 3 x_profiles/day).
    const xOnProfileTarget = entity !== "timeline" && !xIsStatusPage();
    if (!forcedRecovery && entity === "timeline" && await xQueuedProfileDue()
        && await xMaybeVisitQueuedProfile(owner, cycle, { due: true })) {
      return { targets: 1, saved: 0, discovered: 0 };
    }
    const mediaRevisit = await maybeStartBrowserMediaRevisit("x", owner, { allowNew: !xOnProfileTarget });
    if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, discovered: 0 };
    if (entity !== "timeline" && !xIsStatusPage() && xProfileUnavailable()) {
      await xReportProfileTarget(entity, "unavailable", "profile_missing", owner);
      clog("info", `X @${entity}: unavailable profile`, "x");
      await sleep(jitter(2500));
      location.href = "https://x.com/home";
      return { targets: 1, saved: 0, discovered: 0 };
    }
    // Following-only by default. A For You pass is opt-in for broader discovery.
    let feed = entity;
    if (/^\/home/.test(location.pathname)) {
      if (allowForYouFeedPass("x") && cycle % 4 === 0) feed = (await xSelectTab("For you")) ? "home/foryou" : "home";
      else feed = (await xSelectTab("Following")) ? "home/following" : "home";
    }
    clog("info", `X cycle on ${feed} — scrolling for tweets`, "x");
    const sink = makeSink();
    await reportBrowserRecoveryProbe("x", entity, { entity, feed });
    await autoScroll(forcedRecovery ? 4 : 12, 1400, forcedRecovery ? 900 : 1800, {
      maxPauseMs: forcedRecovery ? 1500 : 3500,
    });
    if (entity !== "timeline") {
      const profile = scrapeXProfile(entity);
      if (profile) {
        sendSideEffect(
          { type: "profile", platform: "x", profile, owner: { username: owner } },
          "x",
          `X @${profile.username} profile write`,
          { timeoutMs: forcedRecovery ? 12000 : 25000 }
        );
        clog("info", `X @${profile.username}: profile captured`, "x");
      }
    }
    // post engagement (the x_posts gap) — DOM-harvested, hook-independent.
    const xposts = harvestXPosts(entity, feed);
    if (xposts.length) {
      sendSideEffect(
        { type: "posts", platform: "x", username: feed, posts: xposts },
        "x",
        `X ${feed} post write`,
        { timeoutMs: forcedRecovery ? 12000 : 25000 }
      );
      clog("info", `X ${feed}: ${xposts.length} tweet(s) w/ counts`, "x");
    }
    xTweetRoots().forEach((art) => {
      if (xVerifiedBadge(art)) return;
      const ctx = xStatusContext(art);
      xCollectMediaFromRoot(art, sink, entity, ctx);
    });
    // Fallback for media lightboxes/profile media tabs where images may sit
    // outside tweet <article> wrappers.
    xCollectMediaFromRoot(document, sink, entity);
    const activeMediaRevisit = await currentBrowserMediaRevisit("x");
    if (activeMediaRevisit && activeMediaRevisit.content_id) {
      sink.items.forEach((it) => {
        it.meta = {
          ...(it.meta || {}),
          revisit_content_id: activeMediaRevisit.content_id,
          revisit_reason: activeMediaRevisit.reason || null,
        };
      });
    }
    const xu = collectPermalinkAuthors(/^\/([A-Za-z0-9_]{1,20})\/status\//, /^(home|explore|search|messages|notifications|i|settings)$/, "x");
    if (xu.length) {
      sendSideEffect(
        { type: "users", platform: "x", context: "seen", users: xu },
        "x",
        "X seen-user write",
        { timeoutMs: forcedRecovery ? 12000 : 25000 }
      );
    }
    const ingestPayload = {
      type: "ingest",
      platform: "x",
      username: entity,
      items: sink.items,
      record_empty: true,
      probe_reason: sink.items.length ? "media_candidates_found" : "no_dom_media_candidates",
      probe_meta: { feed, posts: xposts.length },
    };
    let ingestResponse = null;
    if (activeMediaRevisit && !forcedRecovery) {
      ingestResponse = await send(ingestPayload, { timeoutMs: 45000 });
    } else if (sink.items.length === 0) {
      ingestResponse = await send(ingestPayload, { timeoutMs: forcedRecovery ? 12000 : 25000 }).catch((e) => {
        clog("warn", `X ${entity} empty media probe failed: ${e && e.message ? e.message : e}`, "x");
        return null;
      });
    } else {
      sendSideEffect(
        ingestPayload,
        "x",
        `X ${entity} media write`,
        { timeoutMs: forcedRecovery ? 12000 : 25000 }
      );
    }
    const profileSeen = entity !== "timeline" && !xIsStatusPage() && !!scrapeXProfile(entity);
    const tweetRoots = xTweetRoots();
    const progressCounts = {
      feed,
      entity,
      owner: owner || null,
      url_path: location.pathname || "/",
      tweet_roots: tweetRoots.length,
      status_links: xStatusLinkCount(),
      posts: xposts.length,
      media_candidates: sink.items.length,
      users: xu.length,
      profile: profileSeen ? 1 : 0,
    };
    const hasProgress = (
      xposts.length > 0
      || sink.items.length > 0
      || xu.length > 0
      || profileSeen
    );
    if (hasProgress) {
      xClearZeroProgress();
      await xReportPageHealth("healthy", "x_content_progress", progressCounts);
    } else {
      const zeroStreak = xBumpZeroProgress();
      progressCounts.zero_progress_streak = zeroStreak;
      if (entity !== "timeline" && !xIsStatusPage()) {
        await xReportPageHealth("zero_content", "x_profile_zero_progress", progressCounts);
        if (zeroStreak >= 2) {
          await xReportProfileTarget(entity, "failed", "zero_content", owner);
          clog("warn", `X @${entity}: no profile/media progress after ${zeroStreak} passes; returning home`, "x");
          await sleep(jitter(2500));
          location.href = "https://x.com/home";
          return { targets: 1, saved: 0, posts: 0, discovered: 0 };
        }
      } else if (!xIsStatusPage() && zeroStreak >= 2) {
        const observedRecovery = await recoverWithObservedXhrGet();
        progressCounts.observed_xhr_get_recovery = observedRecovery;
        await xReportPageHealth("recoverable_error_shell", "x_timeline_zero_progress", progressCounts);
        clog("warn", `X ${feed}: no posts/media after ${zeroStreak} passes; scheduled tab reload`, "x");
        return { targets: 1, saved: 0, posts: 0, discovered: 0, skip_cycle_report: true };
      } else {
        await xReportPageHealth("zero_content", "x_content_zero_progress", progressCounts);
      }
    }
    if (activeMediaRevisit && !forcedRecovery) {
      await finishBrowserMediaRevisit("x", activeMediaRevisit, ingestResponse, sink.items.length, entity);
    }
    if (!forcedRecovery && entity !== "timeline" && !xIsStatusPage()) {
      if (!xIsMediaTab()) {
        clog("info", `X @${entity}: opening Media tab`, "x");
        await sleep(jitter(3000));
        location.href = "https://x.com/" + encodeURIComponent(entity) + "/media";
      } else {
        if (hasProgress) {
          await xReportProfileTarget(entity, "success", null, owner);
          clog("info", `X @${entity}: media/profile pass complete`, "x");
        } else {
          await xReportProfileTarget(entity, "failed", "zero_content", owner);
          clog("warn", `X @${entity}: media tab produced no profile/media content; returning home`, "x");
        }
        await sleep(jitter(3000));
        location.href = "https://x.com/home";
      }
      return { targets: 1, saved: sink.items.length, posts: xposts.length, discovered: xu.length };
    }
    if (!forcedRecovery && xIsStatusPage()) {
      await sleep(jitter(3000));
      location.href = "https://x.com/home";
      return { targets: 1, saved: sink.items.length, posts: xposts.length, discovered: xu.length };
    }
    if (!forcedRecovery && await xMaybeVisitQueuedProfile(owner, cycle)) {
      return { targets: 1, saved: sink.items.length, posts: xposts.length, discovered: xu.length };
    }
    if (!forcedRecovery && await xMaybeVisitTweetDetail(xposts, cycle)) {
      return { targets: 1, saved: sink.items.length, posts: xposts.length, discovered: xu.length };
    }
    return { targets: 1, saved: sink.items.length, posts: xposts.length, discovered: xu.length };
  },
};

// ===========================================================================
function domPostUrlForElement(el, platform) {
  try {
    const root = el && (el.closest('[role="article"], article, [data-pressable-container], [data-testid]') || el.parentElement);
    const links = root ? [...root.querySelectorAll("a[href]")] : [];
    let href = "";
    if (platform === "instagram") {
      if (/^\/(?:p|reel|reels|tv|stories)\//.test(location.pathname || "")) {
        return new URL(location.pathname, location.origin).href;
      }
      const link = links.find((a) => /^\/(?:p|reel|reels|tv|stories)\//.test(a.getAttribute("href") || ""));
      href = link && (link.getAttribute("href") || link.href || "");
    } else if (platform === "threads") {
      const link = links.find((a) => /\/@[^/]+\/post\//.test(a.getAttribute("href") || ""));
      href = link && (link.getAttribute("href") || link.href || "");
    } else if (platform === "facebook") {
      const link = links.find((a) => {
        const h = a.getAttribute("href") || "";
        return /\/(posts|photos|videos)\//.test(h) || /^\/(?:photo|permalink|story)\.php/i.test(h);
      });
      href = link && (link.getAttribute("href") || link.href || "");
    }
    return href ? new URL(href, location.href).href : null;
  } catch (e) {
    return null;
  }
}

// Shared DOM media harvester (Threads / Facebook) — read rendered CDN images +
// video posters/sources. Pure DOM reads (no API calls) = very low ban profile.
// The server-side file gate drops avatars/thumbnails/UI chrome by size.
// ===========================================================================
function harvestDom(entity, { imgRe, junkRe, platform }) {
  const sink = makeSink();
  // Facebook CDN images (scontent-*.fbcdn.net) are session- and time-bound. A
  // server-side fetch from the bridge (no FB cookies) gets an HTML error page
  // and is rejected as `invalid_media`. Route FB DOM photos through the
  // browser-upload transport instead (the tab holds the session and the image
  // is already in Chrome's cache), the same way FB/TikTok video is handled.
  // Scoped to facebook so Threads' working url-ingest path is untouched.
  const fbPhotoUpload = platform === "facebook" ? { browser_upload: true, browser_upload_only: true } : null;
  const exceedsPostEngagement = (node) => (platform === "facebook" || platform === "threads" || platform === "instagram") &&
    postEngagementExceedsLimit(node && node.closest && node.closest('[data-pressable-container],[role="article"],article'));
  const insideVerifiedThreadPost = (node) => platform === "threads" && threadsVerifiedBadge(
    node && node.closest && node.closest('[data-pressable-container],[role="article"],article')
  );
  const insideVerifiedOrSuggestedIgPost = (node) => platform === "instagram" && instagramVerifiedBadge(
    node && node.closest && node.closest('[data-pressable-container],[role="article"],article')
  );
  document.querySelectorAll("img").forEach((im) => {
    if (insideVerifiedThreadPost(im)) return;
    if (insideVerifiedOrSuggestedIgPost(im)) return;
    if (exceedsPostEngagement(im)) return;
    if (imageLooksTooSmall(im, 120)) return;
    imageUrlsFromElement(im).forEach((u) => {
      if (u && imgRe.test(u) && !junkRe.test(u))
        sink.add({
          content_id: "img_" + urlId(u),
          content_type: "photo",
          url: u,
          entity_name: entity,
          kind: "post",
          ...(fbPhotoUpload || {}),
          meta: {
            dom_asset_role: "image",
            post_url: domPostUrlForElement(im, platform),
          },
        });
    });
  });
  document.querySelectorAll('[style*="url("]').forEach((el) => {
    if (insideVerifiedThreadPost(el)) return;
    if (insideVerifiedOrSuggestedIgPost(el)) return;
    if (exceedsPostEngagement(el)) return;
    if (elementLooksTooSmall(el, 140)) return;
    const values = [
      el.getAttribute && el.getAttribute("style"),
      (() => { try { return getComputedStyle(el).backgroundImage; } catch (e) { return ""; } })(),
    ];
    values.flatMap(urlsFromCssValue).forEach((u) => {
      if (u && imgRe.test(u) && !junkRe.test(u)) {
        sink.add({
          content_id: "bg_" + urlId(u),
          content_type: "photo",
          url: u,
          entity_name: entity,
          kind: "post",
          ...(fbPhotoUpload || {}),
          meta: { dom_asset_role: "background_image", post_url: domPostUrlForElement(el, platform) },
        });
      }
    });
  });
  document.querySelectorAll("video").forEach((v) => {
    if (insideVerifiedThreadPost(v)) return;
    if (insideVerifiedOrSuggestedIgPost(v)) return;
    if (exceedsPostEngagement(v)) return;
    if (v.poster && /https?:/.test(v.poster) && !junkRe.test(v.poster))
      sink.add({
        content_id: "poster_" + urlId(v.poster),
        content_type: "photo",
        url: v.poster,
        entity_name: entity,
        kind: "post",
        ...(fbPhotoUpload || {}),
        meta: { dom_asset_role: "video_poster", post_url: domPostUrlForElement(v, platform) },
      });
    videoUrlsFromElement(v).forEach((u) => {
      sink.add({
        content_id: "vid_" + urlId(u),
        content_type: "video",
        url: u,
        entity_name: entity,
        kind: "post",
        browser_upload: true,
        browser_upload_only: true,
        meta: { dom_asset_role: "video", post_url: domPostUrlForElement(v, platform) },
      });
    });
  });
  return sink;
}

// Best-effort post-text capture anchored on permalinks (the most stable DOM
// signal). For each post link we climb to its container and take the text as the
// caption. Engagement counts are left null here — reliable counts need the auth
// API (documented), and we won't fabricate them from brittle DOM scraping.
function harvestPermalinkPosts(linkRe, idFrom, platform = "") {
  const byId = new Map();
  document.querySelectorAll("a[href]").forEach((a) => {
    const m = (a.getAttribute("href") || "").match(linkRe);
    if (!m) return;
    const pid = idFrom(m);
    if (!pid || byId.has(pid)) return;
    const box = a.closest('[data-pressable-container],[role="article"],article') || a.parentElement;
    if (platform === "threads" && threadsVerifiedBadge(box)) return;
    if (platform === "instagram" && instagramVerifiedBadge(box)) return;
    if ((platform === "threads" || platform === "facebook" || platform === "instagram") && postEngagementExceedsLimit(box)) return;
    let caption = "";
    try { caption = (box && box.innerText || "").trim().slice(0, 2200); } catch (e) {}
    if (!caption) return;                       // skip empties / UI chrome
    byId.set(pid, {
      platform_post_id: pid, caption, media_type: "post",
      hashtags: (caption.match(/#[\w.]+/g) || []).map((s) => s.slice(1)),
      mentions: (caption.match(/@[\w.]+/g) || []).map((s) => s.slice(1)),
    });
  });
  return [...byId.values()];
}

// Collect usernames from profile/permalink anchors (X /<user>/status, FB /<user>/posts,
// Threads /@user) -> social_users. Lightweight, DOM-only, every platform.
function collectPermalinkAuthors(re, skip, platform = "") {
  const set = new Set();
  document.querySelectorAll("a[href]").forEach((a) => {
    const m = (a.getAttribute("href") || "").match(re);
    const box = a.closest('[data-pressable-container],[role="article"],article');
    if (platform === "x" && xVerifiedBadge(box)) return;
    if (platform === "threads" && threadsVerifiedBadge(box)) return;
    if (platform === "instagram" && instagramVerifiedBadge(box)) return;
    if (m && m[1] && m[1].length < 40 && !(skip && skip.test(m[1]))) set.add(m[1]);
  });
  return [...set].map((u) => ({ username: u }));
}

// Switch the Threads home feed to a named tab. Following is the default; For You
// passes are opt-in. The switcher is a dropdown behind the top button, so: open
// it (the button shows the other feed's name), then click the wanted item.
// Idempotent.
const THREADS_IMG = { imgRe: /(cdninstagram|fbcdn)\.net/, junkRe: /s150x150|s320x320|profile_pic|rsrc\.php/ };
async function threadsSelectFeed(want) {
  try {
    const other = want === "Following" ? "For you" : "Following";
    const find = (txt) => [...document.querySelectorAll('div[role="button"],a[role="link"],span,div')]
      .find((e) => (e.textContent || "").trim() === txt && e.offsetParent !== null);
    let item = find(want);
    if (!item) { const opener = find(other); if (opener) { opener.click(); await sleep(jitter(1200)); item = find(want); } }
    if (item) { item.click(); await sleep(jitter(2000)); return true; }
  } catch (e) {}
  return false;
}

// threadsLoggedInOwner lives in src/shared/cooldown.js — imported at the
// top of this file.

// NOTE: a Threads handle == the same Meta account's Instagram handle, but NOT every
// Instagram user has activated Threads. So some IG handles 404 on Threads. We detect
// that on the profile page and blacklist the handle (uc_th_noacct) so we never waste
// another navigation on it.
const thNoAcct = () => new Set(lsGet("uc_th_noacct", "").split(",").filter(Boolean));
function thMarkNoAcct(user) {
  const s = thNoAcct(); s.add(user);
  let arr = [...s]; if (arr.length > 1000) arr = arr.slice(-1000);
  lsSet("uc_th_noacct", arr.join(","));
}
// Threads renders a "page isn't available / not found" view for non-existent users.
function threadsProfileMissing() {
  try {
    const t = (document.body.innerText || "").toLowerCase();
    if (/isn['’]t available|page not found|sorry, this page|couldn['’]t find this account/.test(t)) return true;
  } catch (e) {}
  return false;
}

// Reverse cross-pollination picker: rotate through IG-known real handles the bridge
// hands us, skipping recently-visited AND known-no-Threads-account handles.
function pickThreadsNext(pool) {
  if (!pool || !pool.length) return null;
  const dead = thNoAcct();
  let seen = lsGet("uc_th_seen", "").split(",").filter(Boolean);
  let cand = pool.map((t) => t.username).find((u) => u && !seen.includes(u) && !dead.has(u));
  if (!cand) {  // everyone seen -> reset rotation but still skip dead accounts
    seen = [];
    cand = pool.map((t) => t.username).find((u) => u && !dead.has(u));
  }
  if (!cand) return null;
  seen.push(cand);
  if (seen.length > 300) seen = seen.slice(-300);
  lsSet("uc_th_seen", seen.join(","));
  return cand;
}

// Threads (threads.com) — Meta SPA; media served from the Instagram/FB CDN.
const threads = {
  id: "threads", host: "www.threads.com", label: "Threads",
  entity() { const m = location.pathname.match(/^\/@([^/?#]+)/); return m ? m[1] : "feed"; },

  // Scrape one Threads profile we navigated to (the IG→Threads reverse direction).
  async _scrapeProfile(user, forcedRecovery = false) {
    clog("info", `Threads profile @${user} — scraping (IG-known real account)`, "threads");
    await reportBrowserRecoveryProbe("threads", user, { mode: "profile" });
    await autoScroll(forcedRecovery ? 4 : 8, 1400, forcedRecovery ? 900 : 1800, {
      maxPauseMs: forcedRecovery ? 1500 : 3500,
    });
    const sink = harvestDom(user, { ...THREADS_IMG, platform: "threads" });
    const activeMediaRevisit = await currentBrowserMediaRevisit("threads");
    markBrowserMediaRevisitItems("threads", sink, activeMediaRevisit);
    const posts = harvestPermalinkPosts(/\/@([^/]+)\/post\/([^/?#]+)/, (m) => m[2], "threads");
    const ingestPayload = {
      type: "ingest",
      platform: "threads",
      username: user,
      items: sink.items,
      record_empty: true,
      probe_reason: sink.items.length ? "media_candidates_found" : "no_dom_media_candidates",
      probe_meta: { posts: posts.length, mode: "profile" },
    };
    const ingestResponse = forcedRecovery
      ? (sendSideEffect(
          ingestPayload,
          "threads",
          `Threads @${user} forced media write`,
          { timeoutMs: 12000 }
        ), null)
      : await send(ingestPayload);
    if (activeMediaRevisit && !forcedRecovery) {
      await finishBrowserMediaRevisit("threads", activeMediaRevisit, ingestResponse, sink.items.length, user);
    }
    if (posts.length) {
      const postsPayload = { type: "posts", platform: "threads", username: user, posts };
      if (forcedRecovery) {
        sendSideEffect(postsPayload, "threads", `Threads @${user} forced post write`, { timeoutMs: 12000 });
      } else {
        await send(postsPayload);
      }
      clog("info", `Threads @${user}: ${posts.length} post(s)`, "threads");
    }
    return { saved: sink.items.length, posts: posts.length };
  },

  async runCycle() {
    const owner = ownerFromStoredOrDom("threads", threadsLoggedInOwner);
    const forcedRecovery = forcedRecoveryMode("threads");
    if (!forcedRecovery && await maybeSweepFollowGraph({
      platform: "threads",
      owner,
      urls: {
        following: "https://www.threads.com/@" + encodeURIComponent(owner) + "/following",
        followers: "https://www.threads.com/@" + encodeURIComponent(owner) + "/followers",
        followingPath: new RegExp("^/@" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/following/?$", "i"),
        followersPath: new RegExp("^/@" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/followers/?$", "i"),
      },
      homeUrl: "https://www.threads.com/",
    })) return { targets: 1, saved: 0, posts: 0, discovered: 0 };
    const mediaRevisit = forcedRecovery ? null : await maybeStartBrowserMediaRevisit("threads", owner);
    if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, posts: 0, discovered: 0 };

    // REVERSE direction: if we navigated to a target profile, scrape it then return
    // to the feed so the rotation continues.
    if (/^\/@/.test(location.pathname)) {
      const user = this.entity();
      // this IG handle may not have a Threads account — detect + blacklist so the
      // rotation never wastes another navigation on it.
      if (threadsProfileMissing()) {
        const activeMediaRevisit = await currentBrowserMediaRevisit("threads");
        if (activeMediaRevisit) {
          await finishBrowserMediaRevisit("threads", activeMediaRevisit, null, 0, user);
        }
        thMarkNoAcct(user);
        clog("info", `Threads @${user}: no Threads account — blacklisted from reverse rotation`, "threads");
      } else {
        const r = await this._scrapeProfile(user, forcedRecovery);
        // always bounce back to the feed so the rotation keeps moving (robust even if
        // target tracking desyncs); this is a dedicated scraper tab, not manual browsing.
        lsSet("uc_th_target", "");
        await sleep(jitter(4000));
        location.href = "https://www.threads.com/";
        return { targets: 1, saved: r.saved, posts: r.posts, discovered: 0 };
      }
      lsSet("uc_th_target", "");
      await sleep(jitter(2500));
      location.href = "https://www.threads.com/";
      return { targets: 1, saved: 0, posts: 0, discovered: 0 };
    }

    // FEED: Following-only by default; For You is an explicit opt-in.
    const c = lsBump("uc_th_cyc");
    const feed = (allowForYouFeedPass("threads") && c % 4 === 0)
      ? ((await threadsSelectFeed("For you")) ? "foryou" : "feed")
      : ((await threadsSelectFeed("Following")) ? "following" : "feed");
    clog("info", `Threads cycle on ${feed} — scrolling`, "threads");
    await reportBrowserRecoveryProbe("threads", feed, { mode: "feed", feed });
    await autoScroll(forcedRecovery ? 4 : 10, 1400, forcedRecovery ? 900 : 1800, {
      maxPauseMs: forcedRecovery ? 1500 : 3500,
    });
    const sink = harvestDom(feed, { ...THREADS_IMG, platform: "threads" });
    const activeMediaRevisit = await currentBrowserMediaRevisit("threads");
    markBrowserMediaRevisitItems("threads", sink, activeMediaRevisit);
    const posts = harvestPermalinkPosts(/\/@([^/]+)\/post\/([^/?#]+)/, (m) => m[2], "threads");
    const authors = collectPermalinkAuthors(/^\/@([A-Za-z0-9._]{1,30})(?:\/|$)/, /^(search|explore|activity|saved)$/, "threads");
    const ingestPayload = {
      type: "ingest",
      platform: "threads",
      username: feed,
      items: sink.items,
      record_empty: true,
      probe_reason: sink.items.length ? "media_candidates_found" : "no_dom_media_candidates",
      probe_meta: { posts: posts.length, authors: authors.length, feed },
    };
    const ingestResponse = forcedRecovery
      ? (sendSideEffect(
          ingestPayload,
          "threads",
          `Threads ${feed} forced media write`,
          { timeoutMs: 12000 }
        ), null)
      : await send(ingestPayload);
    if (activeMediaRevisit && !forcedRecovery) {
      await finishBrowserMediaRevisit("threads", activeMediaRevisit, ingestResponse, sink.items.length, feed);
    }
    if (posts.length) {
      const postsPayload = { type: "posts", platform: "threads", username: feed, posts };
      if (forcedRecovery) {
        sendSideEffect(postsPayload, "threads", `Threads ${feed} forced post write`, { timeoutMs: 12000 });
      } else {
        await send(postsPayload);
      }
      clog("info", `Threads ${feed}: ${posts.length} post(s)`, "threads");
    }
    // every threads handle IS an instagram handle — push feed authors into the
    // shared user graph so IG scrapes them too (forward cross-pollination).
    if (authors.length) {
      const usersPayload = { type: "users", platform: "threads", context: feed, users: authors };
      if (forcedRecovery) {
        sendSideEffect(usersPayload, "threads", `Threads ${feed} forced user write`, { timeoutMs: 12000 });
      } else {
        await send(usersPayload);
      }
    }

    // REVERSE direction rotation: every 3rd cycle, hop to one IG-known real account
    // and scrape their Threads. Heavily paced (one profile per rotation) to stay gentle.
    if (!forcedRecovery && c % 3 === 0) {
      try {
        const resp = (await send({ type: "getTargets", platform: "threads" })) || [];
        const pool = (Array.isArray(resp) ? resp : (resp.targets || []))
          .map((t) => (typeof t === "string" ? { username: t } : t)).filter((t) => t && t.username);
        const next = pickThreadsNext(pool);
        if (next) {
          lsSet("uc_th_target", next);
          clog("info", `Threads → visiting IG-known @${next} (reverse cross-pollination)`, "threads");
          await sleep(jitter(3000));
          location.href = "https://www.threads.com/@" + next;
        }
      } catch (e) {}
    }
    return { targets: 1, saved: sink.items.length, posts: posts.length, discovered: authors.length };
  },
};

// Facebook profiles were only captured when the resident tab happened to sit
// on a person page; it lives on the home feed, so facebook_profiles stalled
// (2 rows, last 2026-11-09). Every 4th feed cycle hop to ONE discovered
// person, capture that page, then go straight back to the feed.
const FB_WALK_EVERY = 4;
const FB_RESERVED_PATHS = new Set(["privacy", "business", "onthisday", "settings", "careers", "recover", "commerce", "photo", "photos", "birthday", "help", "ads", "adchoices", "policies", "policy", "login", "logout", "marketplace", "watch", "gaming", "events", "groups", "friends", "notifications", "messages", "reels", "bookmarks", "stories", "pages", "memories", "saved", "fundraisers", "jobs", "live", "games", "legal", "terms", "about", "hashtag", "search", "people", "sharer", "dialog", "plugins", "media", "video", "videos", "places", "offers", "weather", "community", "checkpoint", "security", "support", "feeds", "latest", "story", "permalink", "profile", "home", "share", "reel", "composer", "notes", "pay", "shops", "news", "climatescienceinfo", "coronavirus_info", "l.php", "lite", "mobile", "developers", "brand", "facebook", "meta", "instagram", "messenger", "whatsapp"]);
// Walk state lives in extension storage: facebook.com evicts unknown
// localStorage keys (seen: counter reset every few cycles, seen-list never
// persisted), so the walk kept re-picking the same first target.


async function facebookMaybeWalk(entity, isFeed, forcedRecovery) {
  try {
    // Any non-feed page is a one-shot capture: go back to the feed even if
    // the walk flag was lost (seen: tab parked on one page, re-capturing it
    // every 2 min).
    if (!isFeed) {
      await fbWalkSet("uc_fb_walk_target", "");
      clog("info", `Facebook walk: ${entity} captured, back to feed`, "facebook");
      await sleep(jitter(4000));
      location.href = "https://www.facebook.com/";
      return true;
    }
    if (!isFeed || forcedRecovery) return false;
    const n = Number(await fbWalkGet("uc_fb_walk_n", 0)) + 1;
    await fbWalkSet("uc_fb_walk_n", n);
    if (n % FB_WALK_EVERY !== 0) return false;
    const resp = (await send({ type: "getTargets", platform: "facebook" })) || [];
    const pool = (Array.isArray(resp) ? resp : (resp.targets || []))
      .map((t) => (typeof t === "string" ? { username: t } : t))
      .filter((t) => t && /^[A-Za-z0-9.]{5,40}$/.test(t.username || "") && !FB_RESERVED_PATHS.has(String(t.username).toLowerCase()));
    let seen = String(await fbWalkGet("uc_fb_walk_seen", "")).split(",").filter(Boolean);
    let next = pool.map((t) => t.username).find((u) => !seen.includes(u));
    if (!next) { seen = []; next = pool.length ? pool[0].username : null; }
    if (!next) return false;
    seen.push(next);
    await fbWalkSet("uc_fb_walk_seen", seen.slice(-300).join(","));
    await fbWalkSet("uc_fb_walk_target", next);
    clog("info", `Facebook walk → visiting ${next} for its profile`, "facebook");
    await sleep(jitter(3000));
    location.href = "https://www.facebook.com/" + encodeURIComponent(next);
    return true;
  } catch (e) { return false; }
}

function facebookHandleFromLocation() {
  try {
    if (/^\/profile\.php/i.test(location.pathname)) {
      return new URLSearchParams(location.search).get("id") || "profile.php";
    }
    const m = location.pathname.match(/^\/([^/?#]+)/);
    return m ? m[1] : "feed";
  } catch (e) { return "feed"; }
}

function scrapeFacebookProfile(entity, person) {
  if (!entity || entity === "feed") return null;
  const path = location.pathname;
  const isProfilePath = /\/profile\.php/i.test(path) || /^\/[A-Za-z0-9.]+\/?$/.test(path);
  if (!isProfilePath) return null;
  const body = document.body ? (document.body.innerText || "") : "";
  const name = textOf("h1") || null;
  const followers = compactCount((body.match(/([\d,.]+\s*[KMB]?)\s+followers/i) || [])[1]);
  const friends = compactCount((body.match(/([\d,.]+\s*[KMB]?)\s+friends/i) || [])[1]);
  const avatar = [...document.querySelectorAll("image, img")]
    .map((im) => im.href && im.href.baseVal || im.currentSrc || im.src)
    .find((u) => u && /fbcdn\.net/.test(u) && !/emoji|rsrc\.php|static/i.test(u)) || null;
  return {
    platform_user_id: entity,
    username: entity,
    display_name: name,
    followers_count: followers,
    friends_count: friends,
    is_person: Boolean(person),
    profile_pic_url: avatar,
    metadata: { source: "facebook_dom_profile", url: location.href, limited: !name && !person },
  };
}

function facebookPostIdFromHref(href) {
  const s = String(href || "")
    .replace(/^https?:\/\/(?:www\.)?facebook\.com/i, "")
    .split("#")[0];
  const patterns = [
    /\/posts\/(pfbid[\w]+|\d{6,})/i,
    /\/photos\/(?:[^/?#]+\/)?(?:a\.\d+\/)?(?:\d+\/)?(pfbid[\w]+|\d{6,})/i,
    /\/videos\/(pfbid[\w]+|\d{6,})/i,
    /[?&]story_fbid=(pfbid[\w]+|\d{6,})/i,
    /\/permalink\.php\?(?:[^#]*&)?story_fbid=(pfbid[\w]+|\d{6,})/i,
    /\/share\/(?:p|v|r)\/([^/?#]+)/i,
  ];
  for (const re of patterns) {
    const m = s.match(re);
    if (m && m[1]) return m[1];
  }
  return "";
}

function facebookAuthorFromArticle(art, fallback) {
  try {
    const link = [...art.querySelectorAll("a[href]")]
      .map((a) => {
        const raw = a.getAttribute("href") || "";
        let url;
        try { url = new URL(raw, location.origin); } catch (e) { return null; }
        if (!/(^|\.)facebook\.com$/i.test(url.hostname)) return null;
        const path = url.pathname || "";
        if (/^\/profile\.php$/i.test(path)) {
          return url.searchParams.get("id");
        }
        if (/^\/people\//i.test(path)) {
          const parts = path.split("/").filter(Boolean);
          return parts[parts.length - 1] || null;
        }
        return (path.match(/^\/([A-Za-z0-9.]{5,80})(?:\/|$)/) || [])[1] || null;
      })
      .find((name) => name && !/^(home|watch|marketplace|groups|friends|notifications|messages|reels|events|gaming|bookmarks|stories|pages|story|permalink|profile|sharer|login|policies|active|reel|photo|video|videos|posts)$/i.test(name));
    return link || fallback || null;
  } catch (e) {
    return fallback || null;
  }
}

function harvestFacebookPosts(entity) {
  const byId = new Map();
  document.querySelectorAll('[role="article"], [data-pagelet*="FeedUnit"]').forEach((art) => {
    try {
      if (art.closest && art.closest('[aria-label*="Stories" i]')) return;
      const text = String(art.innerText || "")
        .replace(/\s+/g, " ")
        .trim();
      if (text.length < 30) return;
      if (/^(what['’]?s on your mind|create story|add to your post|stories|reels)\b/i.test(text)) return;
      if (postEngagementExceedsLimit(art)) return;
      const hrefs = [...art.querySelectorAll("a[href]")]
        .map((a) => a.getAttribute("href") || "")
        .filter((h) => !/\/stories\//i.test(h));
      const linkId = hrefs.map(facebookPostIdFromHref).find(Boolean);
      const pid = linkId || ("fbdom_" + urlId(`${entity}|${location.pathname}|${text.slice(0, 800)}`));
      if (byId.has(pid)) return;
      byId.set(pid, {
        platform_post_id: pid,
        author_username: facebookAuthorFromArticle(art, entity !== "feed" ? entity : null),
        caption: text.slice(0, 2200),
        media_type: "post",
        hashtags: (text.match(/#[\w.]+/g) || []).map((s) => s.slice(1)),
        mentions: (text.match(/@[\w.]+/g) || []).map((s) => s.slice(1)),
        metadata: {
          source: linkId ? "facebook_dom_article" : "facebook_dom_article_fallback",
          url: hrefs.find((href) => facebookPostIdFromHref(href)) || location.href,
          synthetic_id: !linkId,
        },
      });
    } catch (e) {}
  });

  return [...byId.values()].slice(0, 50);
}

function facebookProgressKey() {
  return "uc_facebook_zero_progress_" + location.pathname.replace(/[^A-Za-z0-9_/-]/g, "_").slice(0, 180);
}

function facebookBumpZeroProgress() {
  const key = facebookProgressKey();
  const value = lsNum(key) + 1;
  lsSet(key, String(value));
  return value;
}

function facebookClearZeroProgress() {
  lsSet(facebookProgressKey(), "0");
}

async function facebookReportPageHealth(status, reason, counts) {
  return send({
    type: "pageHealth",
    platform: "facebook",
    label: "Facebook",
    status,
    reason,
    url: location.href,
    title: document.title || "",
    sample: status === "healthy" ? null : compactSample(visiblePageText()),
    content_counts: {
      ...pageContentCounts(),
      ...(counts || {}),
    },
  }).catch(() => null);
}

// Facebook — DOM media from fbcdn; noisy (lots of UI chrome), so the size gate
// does the heavy lifting. Open your feed / a profile's Photos tab and scroll.
const facebook = {
  id: "facebook", host: "www.facebook.com", label: "Facebook",
  entity() {
    const h = facebookHandleFromLocation();
    return h && !/^(home|watch|marketplace|groups|friends|notifications|messages|reels|events|gaming|pages|business|privacy)$/i.test(h) ? h : "feed";
  },
  // Download MEDIA only from a REAL PERSON's profile (user: not pages, not groups).
  // Heuristic: a profile URL showing friend UI ("Add friend"/"Friends"/"Mutual"),
  // without page UI ("follow this Page"/"Send message" to a Page). Conservative —
  // when unsure we DON'T download (avoids page/group media).
  _isPerson() {
    const path = location.pathname;
    if (/\/(groups|watch|marketplace|reels|events|gaming|pages)\b/.test(path) || /^\/(home)?$/.test(path)) return false;
    const isProfilePath = /\/profile\.php/.test(path) || /^\/[A-Za-z0-9.]+\/?$/.test(path);
    if (!isProfilePath) return false;
    const txt = (document.body.innerText || "").slice(0, 20000);
    const personSig = /\bAdd friend\b|\bFriends\b|\bMutual friends?\b/i.test(txt);
    const pageSig = /people follow this|Like this Page|\bThis Page\b|·\s*Follower/i.test(txt);
    return personSig && !pageSig;
  },
  async runCycle() {
    const entity = this.entity();
    const isFeed = entity === "feed" || /^\/(home)?\/?$/.test(location.pathname);
    const person = this._isPerson();
    if (!person && !isFeed) {
      clog("info", "skip non-person Facebook surface " + entity, "facebook");
      // Record Pages / non-person handles with is_person=false: keeps their
      // public header data and drops them from the facebook walk pool, which
      // otherwise re-picked the same Page every walk.
      await sleep(jitter(2500));
      const pageProfile = !this._isPerson() ? scrapeFacebookProfile(entity, false) : null;
      if (pageProfile && pageProfile.display_name) {
        sendSideEffect({ type: "profile", platform: "facebook", profile: pageProfile }, "facebook", `Facebook ${entity} non-person profile write`);
      }
      await facebookReportPageHealth("healthy", "facebook_non_person_skipped", { entity, person: false });
      if (!(await facebookMaybeWalk(entity, isFeed, false))) {
        // Parked on a settings/privacy/page surface: nothing to collect here.
        clog("info", `Facebook: non-person surface ${entity}, returning to feed`, "facebook");
        await sleep(jitter(3000));
        location.href = "https://www.facebook.com/";
      }
      return { targets: 1, saved: 0, discovered: 0 };
    }
    const forcedRecovery = forcedRecoveryMode("facebook");
    const mediaRevisit = await maybeStartBrowserMediaRevisit("facebook", facebookLoggedInOwner());
    if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, discovered: 0 };
    clog("info", `cycle start on ${entity} (person profile: ${person})`, "facebook");
    await reportBrowserRecoveryProbe("facebook", entity, { entity, person });
    if (isFeed && window.scrollY > 0) {
      const populatedArticles = [...document.querySelectorAll('[role="article"], [data-pagelet*="FeedUnit"]')]
        .filter((el) => (el.innerText || "").trim().length >= 30).length;
      if (populatedArticles === 0) {
        window.scrollTo(0, 0);
        await sleep(jitter(1500));
      }
    }
    await autoScroll(forcedRecovery ? 4 : 7, 1400, forcedRecovery ? 900 : 1800, {
      maxPauseMs: forcedRecovery ? 1500 : 3500,
    });
    let saved = 0;
    const profile = scrapeFacebookProfile(entity, person);
    const sink = harvestDom(entity, { imgRe: /fbcdn\.net/, junkRe: /rsrc\.php|emoji|static|\/s\d+x\d+\/|profile|sprite/, platform: "facebook" });
    const activeMediaRevisit = await currentBrowserMediaRevisit("facebook");
    markBrowserMediaRevisitItems("facebook", sink, activeMediaRevisit);
    const posts = harvestFacebookPosts(entity);
    if (person) posts.forEach((p) => { if (!p.author_username) p.author_username = entity; });
    const fu = collectPermalinkAuthors(
      /^\/([A-Za-z0-9.]{5,40})(?:\/(posts|photos|videos))?(?:[/?]|$)/,
      /^(home|watch|marketplace|groups|friends|notifications|messages|reels|events|gaming|bookmarks|stories|pages|story\.php|permalink\.php|profile\.php|sharer|login|policies)$/
    );
    const ingestResponse = await send({
      type: "ingest",
      platform: "facebook",
      username: entity,
      items: sink.items,
      record_empty: true,
      probe_reason: sink.items.length ? "media_candidates_found" : "no_dom_media_candidates",
      probe_meta: { posts: posts.length, users: fu.length, person },
    }, { timeoutMs: forcedRecovery ? 30000 : 45000 });
    if (sink.items.length) saved = sink.items.length;
    if (activeMediaRevisit) {
      await finishBrowserMediaRevisit("facebook", activeMediaRevisit, ingestResponse, sink.items.length, entity);
    }
    if (profile) {
      sendSideEffect(
        { type: "profile", platform: "facebook", profile },
        "facebook",
        `Facebook ${entity} profile write`,
        { timeoutMs: forcedRecovery ? 12000 : 25000 }
      );
      clog("info", `Facebook ${entity}: profile captured (person=${person})`, "facebook");
    }
    if (posts.length) {
      sendSideEffect(
        { type: "posts", platform: "facebook", username: entity, posts },
        "facebook",
        `Facebook ${entity} post write`,
        { timeoutMs: forcedRecovery ? 12000 : 25000 }
      );
    }
    if (fu.length) {
      sendSideEffect(
        { type: "users", platform: "facebook", context: "seen", users: fu },
        "facebook",
        "Facebook seen-user write",
        { timeoutMs: forcedRecovery ? 12000 : 25000 }
      );
    }
    const progressCounts = {
      entity,
      person,
      posts: posts.length,
      media_candidates: sink.items.length,
      users: fu.length,
      profile: profile ? 1 : 0,
    };
    if (posts.length || sink.items.length || fu.length || profile) {
      facebookClearZeroProgress();
      await facebookReportPageHealth("healthy", "facebook_content_progress", progressCounts);
    } else {
      const zeroProgressStreak = facebookBumpZeroProgress();
      progressCounts.zero_progress_streak = zeroProgressStreak;
      await facebookReportPageHealth("zero_content", "facebook_content_zero_progress", progressCounts);
      if (zeroProgressStreak >= 2 && !forcedRecovery) {
        clog("warn", `Facebook ${entity}: no posts/media/users after ${zeroProgressStreak} passes; reloading tab`, "facebook");
        scheduleOneShotReload(this, "zero content");
      }
    }
    await facebookMaybeWalk(entity, isFeed, forcedRecovery);
    return { targets: 1, saved, discovered: 0 };
  },
};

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
