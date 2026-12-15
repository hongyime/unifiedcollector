// @ts-nocheck — Generic DOM harvest + Threads/Facebook collectors (extracted from content.ts, split phase 2).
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
  allowForYouFeedPass,
  autoScroll,
  clog,
  compactCount,
  compactSample,
  currentBrowserMediaRevisit,
  elementLooksTooSmall,
  fbWalkGet,
  fbWalkSet,
  finishBrowserMediaRevisit,
  forcedRecoveryMode,
  imageLooksTooSmall,
  imageUrlsFromElement,
  instagramVerifiedBadge,
  jitter,
  makeSink,
  markBrowserMediaRevisitItems,
  maybeStartBrowserMediaRevisit,
  maybeSweepFollowGraph,
  pageContentCounts,
  postEngagementExceedsLimit,
  reportBrowserRecoveryProbe,
  send,
  sendSideEffect,
  sleep,
  textOf,
  threadsVerifiedBadge,
  urlId,
  urlsFromCssValue,
  videoUrlsFromElement,
  visiblePageText,
  xVerifiedBadge,
} from "./shared.js";

// ===========================================================================
export function domPostUrlForElement(el, platform) {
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
export function harvestDom(entity, { imgRe, junkRe, platform }) {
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
export function harvestPermalinkPosts(linkRe, idFrom, platform = "") {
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
export function collectPermalinkAuthors(re, skip, platform = "") {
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
export const THREADS_IMG = { imgRe: /(cdninstagram|fbcdn)\.net/, junkRe: /s150x150|s320x320|profile_pic|rsrc\.php/ };
export async function threadsSelectFeed(want) {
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
export const thNoAcct = () => new Set(lsGet("uc_th_noacct", "").split(",").filter(Boolean));
export function thMarkNoAcct(user) {
  const s = thNoAcct(); s.add(user);
  let arr = [...s]; if (arr.length > 1000) arr = arr.slice(-1000);
  lsSet("uc_th_noacct", arr.join(","));
}
// Threads renders a "page isn't available / not found" view for non-existent users.
export function threadsProfileMissing() {
  try {
    const t = (document.body.innerText || "").toLowerCase();
    if (/isn['’]t available|page not found|sorry, this page|couldn['’]t find this account/.test(t)) return true;
  } catch (e) {}
  return false;
}

// Reverse cross-pollination picker: rotate through IG-known real handles the bridge
// hands us, skipping recently-visited AND known-no-Threads-account handles.
export function pickThreadsNext(pool) {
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
export const threads = {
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
export const FB_WALK_EVERY = 4;
export const FB_RESERVED_PATHS = new Set(["privacy", "business", "onthisday", "settings", "careers", "recover", "commerce", "photo", "photos", "birthday", "help", "ads", "adchoices", "policies", "policy", "login", "logout", "marketplace", "watch", "gaming", "events", "groups", "friends", "notifications", "messages", "reels", "bookmarks", "stories", "pages", "memories", "saved", "fundraisers", "jobs", "live", "games", "legal", "terms", "about", "hashtag", "search", "people", "sharer", "dialog", "plugins", "media", "video", "videos", "places", "offers", "weather", "community", "checkpoint", "security", "support", "feeds", "latest", "story", "permalink", "profile", "home", "share", "reel", "composer", "notes", "pay", "shops", "news", "climatescienceinfo", "coronavirus_info", "l.php", "lite", "mobile", "developers", "brand", "facebook", "meta", "instagram", "messenger", "whatsapp"]);
// Walk state lives in extension storage: facebook.com evicts unknown
// localStorage keys (seen: counter reset every few cycles, seen-list never
// persisted), so the walk kept re-picking the same first target.


export async function facebookMaybeWalk(entity, isFeed, forcedRecovery) {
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

export function facebookHandleFromLocation() {
  try {
    if (/^\/profile\.php/i.test(location.pathname)) {
      return new URLSearchParams(location.search).get("id") || "profile.php";
    }
    const m = location.pathname.match(/^\/([^/?#]+)/);
    return m ? m[1] : "feed";
  } catch (e) { return "feed"; }
}

export function scrapeFacebookProfile(entity, person) {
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

export function facebookPostIdFromHref(href) {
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

export function facebookAuthorFromArticle(art, fallback) {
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

export function harvestFacebookPosts(entity) {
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

export function facebookProgressKey() {
  return "uc_facebook_zero_progress_" + location.pathname.replace(/[^A-Za-z0-9_/-]/g, "_").slice(0, 180);
}

export function facebookBumpZeroProgress() {
  const key = facebookProgressKey();
  const value = lsNum(key) + 1;
  lsSet(key, String(value));
  return value;
}

export function facebookClearZeroProgress() {
  lsSet(facebookProgressKey(), "0");
}

export async function facebookReportPageHealth(status, reason, counts) {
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
export const facebook = {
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
        _oneShotReloadHook?.(this, "zero content");
      }
    }
    await facebookMaybeWalk(entity, isFeed, forcedRecovery);
    return { targets: 1, saved, discovered: 0 };
  },
};

