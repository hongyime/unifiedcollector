// @ts-nocheck — X collector (extracted from content.ts, split phase 2).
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
  INTIMATE_MAX_POST_LIKES,
  allowForYouFeedPass,
  autoScroll,
  clog,
  compactCount,
  compactSample,
  currentBrowserMediaRevisit,
  elementLooksTooSmall,
  finishBrowserMediaRevisit,
  forcedRecoveryMode,
  imageLooksTooSmall,
  imageUrlsFromElement,
  jitter,
  makeSink,
  maybeStartBrowserMediaRevisit,
  maybeSweepFollowGraph,
  pageContentCounts,
  reportBrowserRecoveryProbe,
  send,
  sendSideEffect,
  sleep,
  textOf,
  urlId,
  urlsFromCssValue,
  visiblePageText,
  xVerifiedBadge,
} from "./shared.js";

// ===========================================================================
// Twitter / X — SPA with no static state dump; harvest rendered media from the
// timeline DOM (pbs.twimg.com images + video posters). Open Home / a profile's
// Media tab and leave it; scroll loads more.
// ===========================================================================
export function xStatusHref(root) {
  try {
    const link = root && root.querySelector && root.querySelector('a[href*="/status/"]');
    return (link && (link.getAttribute("href") || ""))
      .replace(/^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)/i, "")
      .split("?")[0];
  } catch (e) {
    return "";
  }
}







export function xTweetRoots() {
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
export function harvestXPosts(entity, feed) {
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

export function xPostExceedsEngagementLimit(root) {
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



// Click a named home-timeline tab ("Following" or "For you"). Following is the
// default; For You passes are opt-in via localStorage.
export async function xSelectTab(name) {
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





export function xProfileCount(handle, suffix) {
  try {
    const re = new RegExp("^/?" + handle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/" + suffix + "/?$", "i");
    const a = [...document.querySelectorAll("a[href]")]
      .find((el) => re.test((el.getAttribute("href") || "").replace(/^https?:\/\/(?:www\.)?x\.com/i, "")));
    return compactCount(a && a.innerText);
  } catch (e) { return null; }
}

export function xStatusContext(root) {
  try {
    const href = xStatusHref(root);
    const m = href.match(/^\/([A-Za-z0-9_]{1,20})\/status\/(\d+)/);
    if (m) return { author: m[1], post_id: m[2], href };
  } catch (e) {}
  return {};
}

export function normalizeXMediaUrl(raw) {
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

export function normalizeXVideoUrl(raw) {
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

export function addXMediaCandidate(sink, u, entity, role, context = {}) {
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

export function addXVideoCandidate(sink, u, entity, role, context = {}) {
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

export function xCollectMediaFromRoot(root, sink, entity, context = {}) {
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

export function scrapeXProfile(handle) {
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

export function xCaptureProfileHeaderBeforeRecovery() {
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

export function xIsStatusPage() {
  return /^\/[A-Za-z0-9_]{1,20}\/status\/\d+/.test(location.pathname);
}

export function xIsMediaTab() {
  return /^\/[A-Za-z0-9_]{1,20}\/media\/?$/.test(location.pathname);
}

export function xProfileUnavailable() {
  try {
    const body = document.body ? (document.body.innerText || "") : "";
    return /account doesn['’]t exist|profile not found|page doesn['’]t exist/i.test(body);
  } catch (e) {
    return false;
  }
}

export function xProgressKey() {
  return "uc_x_zero_progress_" + location.pathname.replace(/[^A-Za-z0-9_/-]/g, "_").slice(0, 180);
}

export let latestObservedXhrGet = null;
export function rememberObservedXhrGet(url) {
  try {
    const observed = new URL(String(url || ""), location.href);
    if (/^(?:www\.)?(?:x\.com|twitter\.com)$/i.test(observed.hostname) &&
        /^\/i\/api\/2\//.test(observed.pathname) && !/graphql/i.test(observed.pathname)) {
      latestObservedXhrGet = observed.href;
    }
  } catch (e) {}
}

export async function recoverWithObservedXhrGet() {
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

export function xProgressSample() {
  try {
    return compactSample(visiblePageText());
  } catch (e) {
    return document.title || "";
  }
}

export function xStatusLinkCount() {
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

export function xBumpZeroProgress() {
  const key = xProgressKey();
  const value = lsNum(key) + 1;
  lsSet(key, String(value));
  return value;
}

export function xClearZeroProgress() {
  lsSet(xProgressKey(), "0");
}

export async function xReportPageHealth(status, reason, counts) {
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

export async function xReportProfileTarget(username, status, reason, owner) {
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
export const X_PROFILE_VISIT_EVERY_MS = 8 * 60 * 1000;
export async function xQueuedProfileDue() {
  try {
    const r = await chrome.storage.local.get("uc_x_last_profile_visit");
    return Date.now() - Number(r.uc_x_last_profile_visit || 0) >= X_PROFILE_VISIT_EVERY_MS;
  } catch (e) { return false; }
}
export async function xMaybeVisitQueuedProfile(owner, cycle, { due = false } = {}) {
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

export async function xMaybeVisitTweetDetail(posts, cycle) {
  if (cycle % 5 !== 0 || !Array.isArray(posts) || !posts.length) return false;
  const post = posts.find((p) => p && p.metadata && p.metadata.url) || posts[0];
  const url = post && post.metadata && post.metadata.url;
  if (!url || !/^https:\/\/(?:x|twitter)\.com\/[A-Za-z0-9_]{1,20}\/status\/\d+/i.test(url)) return false;
  clog("info", "X → opening tweet detail for full media pass", "x");
  await sleep(jitter(2500));
  location.href = url;
  return true;
}

export const x = {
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


import { collectPermalinkAuthors } from "./dom.js";
