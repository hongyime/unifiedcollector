// @ts-nocheck — TikTok collector + revisit (extracted from content.ts, split phase 2).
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

export function tiktokQueueDetailVisit(entries) {
  if (!entries || !entries.length) return;
  const key = "uc_tiktok_detail_visit_queue";
  let existing = [];
  try { existing = JSON.parse(localStorage.getItem(key) || "[]"); } catch (e) { existing = []; }
  const byId = new Map();
  for (const e of [...existing, ...entries]) {
    const entry = typeof e === "string" ? { id: e, author: null } : { id: String(e && e.id || ""), author: (e && e.author) || null };
    if (!entry.id) continue;
    const prev = byId.get(entry.id);
    byId.set(entry.id, { id: entry.id, author: entry.author || (prev && prev.author) || null });
  }
  localStorage.setItem(key, JSON.stringify([...byId.values()].slice(0, 50)));
}
export function tiktokPopDetailVisit() {
  const key = "uc_tiktok_detail_visit_queue";
  const queue = JSON.parse(localStorage.getItem(key) || "[]");
  if (!queue.length) return null;
  const next = queue.shift();
  localStorage.setItem(key, JSON.stringify(queue));
  return next;
}
export function tiktokShouldVisitDetail() {
  const key = "uc_tiktok_detail_visit_last";
  const last = Number(localStorage.getItem(key) || "0");
  const cooldown = 180000;  // 3 min between detail visits
  return Date.now() - last > cooldown;
}
export function tiktokMarkDetailVisit() {
  localStorage.setItem("uc_tiktok_detail_visit_last", String(Date.now()));
}

export function tiktokStructuredState(state, defaultAuthor) {
  const posts = [];
  const commentsByPost = new Map();
  const seenPosts = new Set();
  const seenComments = new Set();
  const visit = (value, depth = 0, postId = null) => {
    if (!value || depth > 8) return;
    if (Array.isArray(value)) { value.forEach((item) => visit(item, depth + 1, postId)); return; }
    if (typeof value !== "object") return;
    const authorObject = value.author && typeof value.author === "object" ? value.author : null;
    const id = value.id || value.awemeId || value.aweme_id;
    if (id && (value.video || value.imagePost || value.image_post) && !seenPosts.has(String(id)) &&
        !hasVerifiedCreator(value, "tiktok") && !embeddedPostExceedsEngagementLimit(value)) {
      const author = (authorObject && (authorObject.uniqueId || authorObject.unique_id)) ||
        (typeof value.author === "string" && value.author) || defaultAuthor;
      if (author) {
        const stats = value.stats || value.statistics || {};
        const music = value.music || {};
        const video = value.video || {};
        const cover = video.cover || video.originCover || video.dynamicCover || null;
        const coverUrl = typeof cover === "string" ? cover : (cover && (cover.urlList || cover.url_list || [])[0]) || null;
        const caption = value.desc || value.description || null;
        posts.push({
          platform_post_id: String(id), author_username: String(author),
          author_platform_id: authorObject && (authorObject.id || authorObject.uid) || null,
          caption, hashtags: caption ? (caption.match(/#([\w-]+)/g) || []).map((tag) => tag.slice(1)) : [],
          mentions: caption ? (caption.match(/@([\w.-]+)/g) || []).map((name) => name.slice(1)) : [],
          challenges: (value.challenges || []).map((challenge) => challenge && (challenge.title || challenge.chaName)).filter(Boolean),
          music_id: music.id || null, music_title: music.title || null, music_author: music.authorName || music.author || null,
          music_duration: music.duration || null, duet_enabled: !!value.duetEnabled, stitch_enabled: !!value.stitchEnabled,
          view_count: stats.playCount || stats.play_count || null, likes_count: stats.diggCount || stats.likeCount || null,
          comments_count: stats.commentCount || null, share_count: stats.shareCount || null,
          duration: video.duration || null, taken_at: value.createTime || value.create_time || null,
          video_url: video.playAddr || video.play_addr || null, cover_image_url: coverUrl,
          metadata: { source: "tiktok_embedded_state", page_url: location.href },
        });
        seenPosts.add(String(id));
        postId = String(id);
      }
    }
    const commentId = value.cid || value.commentId || value.comment_id;
    const commentUser = value.user && typeof value.user === "object" ? value.user : null;
    if (commentId && postId && commentUser && !seenComments.has(String(commentId))) {
      const text = value.text || value.commentText || null;
      if (text) {
        const row = {
          platform_comment_id: String(commentId), author_username: commentUser.uniqueId || commentUser.unique_id || null,
          author_nickname: commentUser.nickname || null, author_avatar_url: commentUser.avatarThumb || commentUser.avatar_thumb || null,
          text, like_count: value.diggCount || value.likeCount || null, reply_count: value.replyCommentTotal || value.reply_count || null,
          parent_comment_id: value.parentCommentId || value.parent_comment_id || null, created_at: value.createTime || value.create_time || null,
        };
        if (!commentsByPost.has(postId)) commentsByPost.set(postId, []);
        commentsByPost.get(postId).push(row);
        seenComments.add(String(commentId));
      }
    }
    Object.values(value).forEach((child) => { if (child && typeof child === "object") visit(child, depth + 1, postId); });
  };
  visit(state);
  return { posts, commentsByPost };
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

// TikTok moved video data from embedded state to API calls (2026-11).
// This function fetches the following feed API and extracts posts/comments.
export async function fetchTikTokFollowingFeed(owner) {
  try {
    // Find the API URL from performance entries
    const entries = performance.getEntriesByType('resource');
    const apiEntry = entries.find(e => e.name.includes('/api/following/item_list/'));
    if (!apiEntry) return null;
    
    const resp = await fetch(apiEntry.name, { credentials: 'include' });
    if (!resp.ok) return null;
    
    const data = await resp.json();
    const itemList = data.itemList || data.items || [];
    if (!itemList.length) return null;
    
    const posts = [];
    const commentsByPost = new Map();
    const media = [];
    
    for (const item of itemList) {
      if (!item.id || !item.video) continue;
      if (hasVerifiedCreator(item, "tiktok")) continue;
      if (embeddedPostExceedsEngagementLimit(item)) continue;
      
      const author = item.author?.uniqueId || item.author?.unique_id;
      if (!author) continue;
      
      const stats = item.stats || {};
      const music = item.music || {};
      const video = item.video || {};
      const cover = video.cover || video.originCover || video.dynamicCover || null;
      const coverUrl = typeof cover === "string" ? cover : (cover && (cover.urlList || cover.url_list || [])[0]) || null;
      const caption = item.desc || item.description || null;
      const videoUrl = video.downloadAddr || video.playAddr || video.play_addr || null;
      const postUrl = `https://www.tiktok.com/@${author}/video/${item.id}`;
      if (typeof videoUrl === "string" && /^https?:\/\//i.test(videoUrl)) {
        media.push({
          content_id: String(item.id) + "_video",
          content_type: "video",
          url: videoUrl,
          entity_name: String(author),
          kind: "post",
          browser_upload: true,
          browser_upload_only: true,
          meta: { tiktok_asset_role: "following_api_video", post_url: postUrl, author_username: String(author) },
        });
      }
      if (typeof coverUrl === "string" && /^https?:\/\//i.test(coverUrl)) {
        media.push({
          content_id: String(item.id) + "_cover_0",
          content_type: "photo",
          url: coverUrl,
          entity_name: String(author),
          kind: "post",
          meta: { tiktok_asset_role: "cover", post_url: postUrl, author_username: String(author) },
        });
      }
      
      posts.push({
        platform_post_id: String(item.id),
        author_username: String(author),
        author_platform_id: item.author?.id || item.author?.uid || null,
        caption,
        hashtags: caption ? (caption.match(/#[\w-]+/g) || []).map((tag) => tag.slice(1)) : [],
        mentions: caption ? (caption.match(/@[\w.-]+/g) || []).map((name) => name.slice(1)) : [],
        challenges: (item.challenges || []).map((c) => c && (c.title || c.chaName)).filter(Boolean),
        music_id: music.id || null,
        music_title: music.title || null,
        music_author: music.authorName || music.author || null,
        music_duration: music.duration || null,
        duet_enabled: !!item.duetEnabled,
        stitch_enabled: !!item.stitchEnabled,
        view_count: stats.playCount || stats.play_count || null,
        likes_count: stats.diggCount || stats.likeCount || null,
        comments_count: stats.commentCount || null,
        share_count: stats.shareCount || null,
        duration: video.duration || null,
        taken_at: item.createTime || item.create_time || null,
        video_url: video.playAddr || video.play_addr || null,
        cover_image_url: coverUrl,
        metadata: { source: "tiktok_following_api", page_url: location.href },
      });
      
      // Extract comments if present in the API response
      const comments = item.comments || item.commentList || [];
      if (comments.length) {
        const postComments = [];
        for (const c of comments) {
          const cid = c.cid || c.commentId || c.comment_id;
          const cuser = c.user || {};
          if (!cid || !c.text) continue;
          postComments.push({
            platform_comment_id: String(cid),
            author_username: cuser.uniqueId || cuser.unique_id || null,
            author_nickname: cuser.nickname || null,
            author_avatar_url: cuser.avatarThumb || cuser.avatar_thumb || null,
            text: c.text,
            like_count: c.diggCount || c.likeCount || null,
            reply_count: c.replyCommentTotal || c.reply_count || null,
            parent_comment_id: c.parentCommentId || c.parent_comment_id || null,
            created_at: c.createTime || c.create_time || null,
          });
        }
        if (postComments.length) {
          commentsByPost.set(String(item.id), postComments);
        }
      }
    }
    
    return { posts, commentsByPost, media };
  } catch (e) {
    clog("warn", `fetchTikTokFollowingFeed error: ${e.message}`, "tiktok");
    return null;
  }
}



// ===========================================================================
// TikTok — read the page's embedded state (SIGI_STATE / __UNIVERSAL_DATA__).
// Scroll to load more posts into that state, then harvest. No request signing.
// NOTE: video CDN URLs are short-lived/cookie-bound; covers + photo-posts are the
// reliable wins. Open a profile or your "Following" feed and leave it.
// ===========================================================================
export function tiktokRevisitKey() { return "uc_tiktok_revisit_active"; }



export const BROWSER_REVISIT_RESULT_TIMEOUT_MS = 10 * 60 * 1000;

export function currentTikTokRevisit() {
  try {
    const active = JSON.parse(localStorage.getItem(tiktokRevisitKey()) || "null");
    if (!active || !active.content_id) return null;
    return active;
  } catch (e) {
    localStorage.removeItem(tiktokRevisitKey());
    return null;
  }
}
export async function sendTikTokRevisitResult(active, result) {
  if (!active || !active.content_id) return false;
  const payload = result || active.result_pending || {
    type: "tiktokRevisitResult",
    content_id: active.content_id,
    claim_attempt: active.attempts ?? null,
    status: "failed",
    reason: "detail_result_missing",
    username: active.username || null,
  };
  const response = await send(payload, { retries: 2, timeoutMs: 12000 }).catch(() => null);
  if (response && response.ok) {
    localStorage.removeItem(tiktokRevisitKey());
    return true;
  }
  localStorage.setItem(tiktokRevisitKey(), JSON.stringify({ ...active, result_pending: payload }));
  return false;
}
export async function maybeStartTikTokRevisit(owner) {
  if (deferNavigationForForcedRecovery("tiktok")) return null;
  const active = currentTikTokRevisit();
  if (active) {
    if (active.result_pending) {
      await sendTikTokRevisitResult(active);
      return { ...active, navigating: true };
    }
    const activeUrl = active.url || active.post_url;
    if (!browserMediaRevisitUrlOk("tiktok", activeUrl)) {
      await sendTikTokRevisitResult(active, {
        type: "tiktokRevisitResult",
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
      const owner = await browserRevisitTabState(active.tab_id, "tiktok", activeUrl);
      const heartbeat = Number(active.owner_heartbeat_at || active.navigation_started_at || active.claimed_at || 0);
      const age = Date.now() - heartbeat;
      const ownerAtTarget = Boolean(owner && owner.exists && owner.at_target);
      const timeout = owner
        ? (ownerAtTarget ? BROWSER_REVISIT_RESULT_TIMEOUT_MS : BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS)
        : BROWSER_REVISIT_RESULT_TIMEOUT_MS;
      const reason = owner && owner.exists === false
        ? "detail_tab_closed"
        : age > timeout
          ? (owner ? (ownerAtTarget ? "detail_result_timeout" : "detail_navigation_timeout") : "detail_tab_owner_unresponsive")
          : null;
      if (reason) {
        await sendTikTokRevisitResult(active, {
          type: "tiktokRevisitResult",
          content_id: active.content_id,
          claim_attempt: active.attempts ?? null,
          status: "failed",
          reason,
          username: active.username || null,
        });
      }
      return { ...active, navigating: true };
    }
    if (active.tab_id == null) {
      if (!browserMediaRevisitPageMatches("tiktok", location.href, activeUrl)) {
        await sendTikTokRevisitResult(active, {
          type: "tiktokRevisitResult",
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
    localStorage.setItem(tiktokRevisitKey(), JSON.stringify(active));
    await armBrowserRevisitWatchdog("tiktok", "tiktok", active);
    if (!browserMediaRevisitPageMatches("tiktok", location.href, activeUrl) &&
        Date.now() - Number(active.navigation_started_at || active.claimed_at || Date.now()) > BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS) {
      await sendTikTokRevisitResult(active, {
        type: "tiktokRevisitResult",
        content_id: active.content_id,
        claim_attempt: active.attempts ?? null,
        status: "failed",
        reason: "detail_navigation_timeout",
        username: active.username || owner || null,
      });
      clog("warn", `TikTok detail navigation timed out for ${active.content_id}`, "tiktok");
      return { ...active, navigating: true };
    }
    if (!browserMediaRevisitPageMatches("tiktok", location.href, activeUrl)) {
      await sleep(jitter(900));
      location.href = activeUrl;
      return { ...active, url: activeUrl, navigating: true };
    }
    return active;
  }
  const tabId = await browserRevisitTabId();
  if (tabId === null) return null;
  let reply = null;
  try {
    reply = await send({ type: "getTikTokRevisitTarget", owner: owner || null }).catch(() => null);
  } catch (e) {
    return null;
  }
  const target = reply && reply.target;
  if (!target || !target.content_id) return null;
  const claim = { ...target, tab_id: tabId };
  const url = target.post_url;
  if (!browserMediaRevisitUrlOk("tiktok", url)) {
    await sendTikTokRevisitResult(claim, {
      type: "tiktokRevisitResult",
      content_id: target.content_id,
      claim_attempt: target.attempts ?? null,
      status: "unavailable",
      reason: "missing_revisit_url",
      username: target.username || null,
    });
    return { ...target, navigating: true };
  }
  const now = Date.now();
  const state = {
    ...claim,
    url,
    claimed_at: now,
    navigation_started_at: now,
    owner_heartbeat_at: now,
  };
  localStorage.setItem(tiktokRevisitKey(), JSON.stringify(state));
  await armBrowserRevisitWatchdog("tiktok", "tiktok", state);
  if (location.href !== url) {
    clog("info", `TikTok detail revisit queued for ${target.content_id}`, "tiktok");
    await sleep(jitter(900));
    location.href = url;
    return { ...state, navigating: true };
  }
  return state;
}
export async function finishTikTokRevisit(active, response, observed, username) {
  if (!active || !active.content_id) return;
  const stored = Number(response && response.upload && response.upload.stored || 0);
  const status = stored > 0 ? "success" : (observed > 0 ? "failed" : "no_media");
  const reason = stored > 0 ? "detail_page_harvested" : (observed > 0 ? "detail_page_zero_store" : "detail_page_no_media");
  await sendTikTokRevisitResult(active, {
    type: "tiktokRevisitResult",
    content_id: active.content_id,
    claim_attempt: active.attempts ?? null,
    status,
    reason,
    observed,
    stored,
    username: username || active.username || null,
  });
}
export function tiktokProgressKey() {
  return "uc_tiktok_zero_progress_" + location.pathname.replace(/[^A-Za-z0-9_/-]/g, "_").slice(0, 180);
}
export function tiktokBumpZeroProgress() {
  const key = tiktokProgressKey();
  const value = lsNum(key) + 1;
  lsSet(key, String(value));
  return value;
}
export function tiktokClearZeroProgress() {
  lsSet(tiktokProgressKey(), "0");
}
export async function tiktokReportPageHealth(status, reason, counts) {
  return send({
    type: "pageHealth",
    platform: "tiktok",
    label: "TikTok",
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









export const BROWSER_REVISIT_NAVIGATION_TIMEOUT_MS = 120000;




// TikTok comments were never wired to a real source: item_list and the
// rehydration state carry no comments, and the video page only calls
// /api/comment/list/ when the comment panel is opened. Fetch that first page
// (one same-origin GET, as opening the panel would) for:
//   - the video page the tab is on, and
//   - posts harvested from /following item_list (and embedded state) that
//     report comments. Most TikTok posts arrive through the /following feed,
//     not video pages, so gating comments on /@x/video/ alone left nearly
//     every post without comments (9 rows in 6h vs 68 posts).
// Skipped while TikTok is throttle-walled; each video is fetched at most once
// per TIKTOK_COMMENTS_REFETCH_MS (localStorage, survives tab rotation).
export const TIKTOK_COMMENTS_DONE_KEY = "uc_tiktok_comments_done_v2";
export const TIKTOK_COMMENTS_REFETCH_MS = 12 * 60 * 60 * 1000;
export const TIKTOK_COMMENTS_MAX_PER_CYCLE = 6;
export const TIKTOK_COMMENT_PAGES_MAX = 5;
export const TIKTOK_COMMENT_REPLIES_MAX_PER_VIDEO = 3;
export function tiktokCommentsDoneMap() {
  let done = {};
  try { done = JSON.parse(localStorage.getItem(TIKTOK_COMMENTS_DONE_KEY) || "{}"); } catch (e) { done = {}; }
  return done && typeof done === "object" && !Array.isArray(done) ? done : {};
}
export function tiktokCommentsClaim(videoId) {
  const done = tiktokCommentsDoneMap();
  const now = Date.now();
  if (Number(done[videoId] || 0) > now - TIKTOK_COMMENTS_REFETCH_MS) return false;
  done[videoId] = now;
  const entries = Object.entries(done)
    .filter(([, t]) => Number(t) > now - TIKTOK_COMMENTS_REFETCH_MS)
    .sort((a, b) => Number(b[1]) - Number(a[1]))
    .slice(0, 500);
  try { localStorage.setItem(TIKTOK_COMMENTS_DONE_KEY, JSON.stringify(Object.fromEntries(entries))); } catch (e) {}
  return true;
}
export async function fetchTikTokCommentJson(url, videoId) {
  const resp = await fetch(url, { credentials: "include" });
  if (resp.status === 403 || resp.status === 429) {
    await applyThrottleWall("tiktok", `comment-list-http-${resp.status}`);
    return { walled: true, json: null };
  }
  if (!resp.ok) {
    clog("warn", `tiktok comments HTTP ${resp.status} for video ${videoId}`, "tiktok");
    return { walled: false, json: null };
  }
  const text = await resp.text();
  if (!text) {
    clog("warn", `tiktok comments empty body for video ${videoId}`, "tiktok");
    return { walled: false, json: null };
  }
  try {
    return { walled: false, json: JSON.parse(text) };
  } catch (e) {
    await applyThrottleWall("tiktok", "comment-list-non-json");
    return { walled: true, json: null };
  }
}
export async function fetchAndSendTikTokComments(videoId, surface) {
  const comments = [];
  const seen = new Set();
  const addComments = (rows) => {
    for (const c of rows || []) {
      if (!c || !c.platform_comment_id || seen.has(c.platform_comment_id)) continue;
      seen.add(c.platform_comment_id);
      comments.push(c);
    }
  };
  let cursor = 0;
  for (let page = 0; page < TIKTOK_COMMENT_PAGES_MAX; page++) {
    const url = "/api/comment/list/?aid=1988&app_language=en&count=20&cursor=" + encodeURIComponent(String(cursor)) + "&aweme_id=" + encodeURIComponent(videoId);
    const res = await fetchTikTokCommentJson(url, videoId);
    if (res.walled || !res.json) break;
    const pageComments = tiktokCommentsFromApi(res.json);
    if (!pageComments.length) break;
    addComments(pageComments);
    const hasMore = res.json.has_more === true || Number(res.json.has_more || 0) === 1;
    if (!hasMore) break;
    const nextCursor = Number(res.json.cursor);
    cursor = Number.isFinite(nextCursor) && nextCursor > cursor ? nextCursor : cursor + 20;
    if (page + 1 < TIKTOK_COMMENT_PAGES_MAX) await sleep(jitter(1600));
  }
  const replyParents = comments
    .filter((c) => Number(c.reply_count || 0) > 0)
    .sort((a, b) => Number(b.reply_count || 0) - Number(a.reply_count || 0))
    .slice(0, TIKTOK_COMMENT_REPLIES_MAX_PER_VIDEO);
  for (const parent of replyParents) {
    const replyUrl = "/api/comment/list/reply/?aid=1988&app_language=en&count=20&cursor=0&item_id=" + encodeURIComponent(videoId) + "&comment_id=" + encodeURIComponent(parent.platform_comment_id);
    const res = await fetchTikTokCommentJson(replyUrl, videoId);
    if (res.walled || !res.json) break;
    const replies = tiktokCommentsFromApi(res.json).map((r) => ({ ...r, parent_comment_id: parent.platform_comment_id }));
    addComments(replies);
    await sleep(jitter(1400));
  }
  if (!comments.length) return 0;
  await send({ type: "comments", platform: "tiktok", post_id: videoId, comments, collection_surface: surface }, { timeoutMs: 20000 });
  clog("info", `tiktok · +${comments.length} comment(s) for video ${videoId}`, "tiktok");
  return comments.length;
}
export async function sendTikTokVideoPageComments(owner) {
  try {
    const m = (location.pathname || "").match(/^\/@[^/?#]+\/video\/(\d{6,25})/);
    if (!m) return 0;
    const videoId = m[1];
    if (wallLeftMs("tiktok", owner) > 0) return 0;
    if (!tiktokCommentsClaim(videoId)) return 0;
    return await fetchAndSendTikTokComments(videoId, "detail_page");
  } catch (e) {
    clog("warn", `TikTok video comments skipped: ${e && e.message ? e.message : e}`, "tiktok");
    return 0;
  }
}
export async function sendTikTokPostComments(owner, posts, surface) {
  let total = 0;
  let fetched = 0;
  const candidates = (Array.isArray(posts) ? posts : [])
    .filter((p) => p && /^\d{6,25}$/.test(String(p.platform_post_id || "")) && Number(p.comments_count || 0) > 0)
    .sort((a, b) => Number(b.comments_count || 0) - Number(a.comments_count || 0));
  for (const post of candidates) {
    if (fetched >= TIKTOK_COMMENTS_MAX_PER_CYCLE) break;
    if (wallLeftMs("tiktok", owner) > 0) break;
    const videoId = String(post.platform_post_id);
    if (!tiktokCommentsClaim(videoId)) continue;
    if (fetched) await sleep(jitter(1500));
    fetched += 1;
    try {
      total += await fetchAndSendTikTokComments(videoId, surface);
    } catch (e) {
      clog("warn", `TikTok post comments skipped for ${videoId}: ${e && e.message ? e.message : e}`, "tiktok");
    }
  }
  return total;
}

export const tiktok = {
  id: "tiktok", host: "www.tiktok.com", label: "TikTok",
  entity() { const m = location.pathname.match(/^\/@([^/?#]+)/); return m ? m[1] : "feed"; },
  async runCycle() {
    const entity = this.entity();
    const owner = ownerFromStoredOrDom("tiktok", () => {
      const state = parseEmbeddedState(["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "sigi-persisted-data"]);
      const scope = state && state.__DEFAULT_SCOPE__;
      return (scope && scope["webapp.app-context"] && scope["webapp.app-context"].user && scope["webapp.app-context"].user.uniqueId)
        || (state && state.AppContext && state.AppContext.user && state.AppContext.user.uniqueId)
        || "";
    });
    
    await sendTikTokVideoPageComments(owner);

    // EARLY API EXTRACTION: Extract posts from TikTok API BEFORE any blocking checks.
    // TikTok removed video data from embedded state (2026-11), so we must use the API.
    // This runs on /following pages regardless of sweep/revisit state.
    let earlyTikTokApiData = null;
    if (/\/following\/?$/.test(location.pathname)) {
      const apiData = await fetchTikTokFollowingFeed(owner);
      earlyTikTokApiData = apiData;
      if (apiData && apiData.posts.length) {
        clog("info", `TikTok early API extraction: ${apiData.posts.length} posts`, "tiktok");
        await send({ type: "posts", platform: "tiktok", username: entity, posts: apiData.posts, collection_surface: "following" });
        for (const [postId, comments] of apiData.commentsByPost) {
          if (comments.length) await send({ type: "comments", platform: "tiktok", post_id: postId, comments, collection_surface: "following" });
        }
      }
    }
    
    if (await maybeSweepFollowGraph({
      platform: "tiktok",
      owner,
      urls: {
        following: "https://www.tiktok.com/@" + encodeURIComponent(owner) + "/following",
        followers: "https://www.tiktok.com/@" + encodeURIComponent(owner) + "/followers",
        followingPath: new RegExp("^/@" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/following/?$", "i"),
        followersPath: new RegExp("^/@" + owner.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "/followers/?$", "i"),
      },
      homeUrl: "https://www.tiktok.com/following",
    })) return { targets: 1, saved: 0, discovered: 0 };
    const revisit = await maybeStartTikTokRevisit(owner);
    if (revisit && revisit.navigating) {
      if (/\/@[^/?#]+\/video\/\d+/.test(location.pathname)) {
        const dwellNow = Date.now();
        let dwell = null;
        try { dwell = (await chrome.storage.local.get("uc_tiktok_dwell")).uc_tiktok_dwell || null; } catch (e) { dwell = null; }
        const sameUrl = dwell && dwell.url === location.href;
        const cycles = sameUrl ? Number(dwell.cycles || 1) + 1 : 1;
        const since = sameUrl && Number(dwell.since || 0) > 0 ? Number(dwell.since) : dwellNow;
        if (sameUrl && (cycles > 2 || dwellNow - since > 8 * 60 * 1000)) {
          try { await chrome.storage.local.remove("uc_tiktok_dwell"); } catch (e) {}
          clog("info", `TikTok dwell guard: leaving ${location.pathname} for /following`, "tiktok");
          await sleep(jitter(1200));
          location.href = "https://www.tiktok.com/following";
          return { targets: 1, saved: 0, discovered: 0, navigating: true };
        }
        try { await chrome.storage.local.set({ uc_tiktok_dwell: { url: location.href, since, cycles } }); } catch (e) {}
      }
      return { targets: 1, saved: 0, discovered: 0 };
    }
    // After a detail page visit for structured extraction, return to /following
    const detailVisitKey = "uc_tiktok_detail_visit_last";
    const lastDetailVisit = Number(localStorage.getItem(detailVisitKey) || "0");
    const onDetailPage = /\/@[^/?#]+\/video\/\d+/.test(location.pathname);
    if (!revisit && onDetailPage && lastDetailVisit && Date.now() - lastDetailVisit < 60000) {
      // Just finished a detail visit, extract data then return to /following
      const state = parseEmbeddedState(["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "sigi-persisted-data"]);
      if (state) {
        const structured = tiktokStructuredState(state, "");
        if (structured.posts.length) {
          await send({ type: "posts", platform: "tiktok", username: entity, posts: structured.posts, collection_surface: "detail_page" });
          for (const [postId, comments] of structured.commentsByPost) {
            if (comments.length) await send({ type: "comments", platform: "tiktok", post_id: postId, comments, collection_surface: "detail_page" });
          }
        }
      }
      localStorage.removeItem(detailVisitKey);
      await sleep(jitter(1500));
      location.href = "https://www.tiktok.com/following";
      return { targets: 1, saved: 0, discovered: 0, navigating: true };
    }
    if (onDetailPage) {
      const dwellNow = Date.now();
      let dwell = null;
      try { dwell = (await chrome.storage.local.get("uc_tiktok_dwell")).uc_tiktok_dwell || null; } catch (e) { dwell = null; }
      const sameUrl = dwell && dwell.url === location.href;
      const cycles = sameUrl ? Number(dwell.cycles || 1) + 1 : 1;
      const since = sameUrl && Number(dwell.since || 0) > 0 ? Number(dwell.since) : dwellNow;
      if (sameUrl && (cycles > 2 || dwellNow - since > 8 * 60 * 1000)) {
        try { await chrome.storage.local.remove("uc_tiktok_dwell"); } catch (e) {}
        clog("info", `TikTok dwell guard: leaving ${location.pathname} for /following`, "tiktok");
        await sleep(jitter(1200));
        location.href = "https://www.tiktok.com/following";
        return { targets: 1, saved: 0, discovered: 0, navigating: true };
      }
      try { await chrome.storage.local.set({ uc_tiktok_dwell: { url: location.href, since, cycles } }); } catch (e) {}
    }
    const forcedRecovery = forcedRecoveryMode("tiktok");
    clog("info", `cycle start on @${entity}`, "tiktok");
    const sink = makeSink();
    let userCount = 0;
    await autoScroll(forcedRecovery ? 3 : 10, 1400, forcedRecovery ? 800 : 1800, {
      maxPauseMs: forcedRecovery ? 1500 : 3500,
    });
    const state = parseEmbeddedState(["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "sigi-persisted-data"]);
    // A profile-page-only canary. It reads rendered fields already supplied to
    // the page; it never opens a target, replays an endpoint, or guesses data.
    if (/^\/@[^/?#]+\/?$/.test(location.pathname || "")) {
      const avatar = document.querySelector('[data-e2e="user-avatar"] img, [data-e2e="user-avatar"] picture img');
      const profile = {
        username: entity,
        bio: textOf('[data-e2e="user-bio"]'),
        followers_count: compactCount(textOf('[data-e2e="followers-count"]')),
        profile_pic_url: avatar && (avatar.currentSrc || avatar.src) || null,
        metadata: { source: "tiktok_profile_dom_canary", page_url: location.href },
      };
      if (!hasVisibleVerifiedBadge(document.body) && !hasVisibleTikTokMerchantTag(document.body) &&
          (profile.followers_count === null || profile.followers_count <= INTIMATE_MAX_PROFILE_FOLLOWERS) &&
          (profile.bio || profile.followers_count != null || profile.profile_pic_url)) {
        sendSideEffect({ type: "profile", platform: "tiktok", profile }, "tiktok", `TikTok @${entity} profile canary`, { timeoutMs: 12000 });
      }
    }
    // Try embedded state first (legacy), then API-based extraction (2026-11 TikTok change)
    let structuredPosts = [];
    let structuredCommentsByPost = new Map();
    
    if (state) {
      deepCollectMedia(state, sink, entity, 0, "tiktok");
      const structured = tiktokStructuredState(state, entity === "feed" ? "" : entity);
      if (structured.posts.length) {
        structuredPosts = structured.posts;
        structuredCommentsByPost = structured.commentsByPost;
        clog("info", `TikTok embedded state: ${structuredPosts.length} posts`, "tiktok");
      }
    }
    
    // If no posts from embedded state, try API-based extraction
    if (earlyTikTokApiData && Array.isArray(earlyTikTokApiData.media)) {
      earlyTikTokApiData.media.forEach((m) => sink.add(m));
    }
    if (!structuredPosts.length && /\/following\/?$/.test(location.pathname)) {
      clog("info", `TikTok: attempting API extraction, owner=${owner}`, "tiktok");
      const apiData = earlyTikTokApiData || await fetchTikTokFollowingFeed(owner);
      clog("info", `TikTok: API result=${apiData ? apiData.posts.length : 'null'}`, "tiktok");
      if (apiData && apiData.posts.length) {
        structuredPosts = apiData.posts;
        structuredCommentsByPost = apiData.commentsByPost;
        if (Array.isArray(apiData.media)) apiData.media.forEach((m) => sink.add(m));
        clog("info", `TikTok API extraction: ${structuredPosts.length} posts`, "tiktok");
      }
    }
    
    if (structuredPosts.length) {
      clog("info", `Sending ${structuredPosts.length} TikTok posts to bridge`, "tiktok");
      await send({ type: "posts", platform: "tiktok", username: entity, posts: structuredPosts, collection_surface: "following" });
      for (const [postId, comments] of structuredCommentsByPost) {
        if (comments.length) await send({ type: "comments", platform: "tiktok", post_id: postId, comments, collection_surface: "following" });
      }
      await sendTikTokPostComments(owner, structuredPosts, /\/following\/?$/.test(location.pathname) ? "following" : "detail_page");
    }
    
    // Queue video IDs for detail page visits
    const videoIds = [];
    const collectVideoIds = (obj, depth = 0) => {
      if (!obj || depth > 6) return;
      if (Array.isArray(obj)) { obj.forEach((item) => collectVideoIds(item, depth + 1)); return; }
      if (typeof obj !== "object") return;
      const id = obj.id || obj.awemeId || obj.aweme_id;
      const authorObj = obj.author && typeof obj.author === "object" ? obj.author : null;
      const author = (authorObj && (authorObj.uniqueId || authorObj.unique_id)) || null;
      if (id && author && (obj.video || obj.imagePost) && !hasVerifiedCreator(obj, "tiktok") && !embeddedPostExceedsEngagementLimit(obj)) {
        videoIds.push({ id: String(id), author });
      }
      Object.values(obj).forEach((child) => { if (child && typeof child === "object") collectVideoIds(child, depth + 1); });
    };
    if (state) collectVideoIds(state);
    // Also collect from structuredPosts we extracted via API
    for (const post of structuredPosts) {
      if (post.platform_post_id && post.author_username) {
        videoIds.push({ id: String(post.platform_post_id), author: post.author_username });
      }
    }
    if (videoIds.length) {
      tiktokQueueDetailVisit(videoIds);
      // Proactively visit a detail page for structured post/comment extraction
      if (tiktokShouldVisitDetail() && /\/following\/?$/.test(location.pathname)) {
        const nextEntry = tiktokPopDetailVisit();
        const nextId = typeof nextEntry === "string" ? nextEntry : nextEntry && nextEntry.id;
        const nextAuthor = nextEntry && typeof nextEntry === "object" ? nextEntry.author : null;
        if (nextId) {
          const detailUrl = `https://www.tiktok.com/@${nextAuthor || "i"}/video/${nextId}`;
          clog("info", `TikTok detail visit for structured data: ${nextId}`, "tiktok");
          tiktokMarkDetailVisit();
          await sleep(jitter(1200));
          location.href = detailUrl;
          return { targets: 1, saved: sink.items.length, discovered: 0, navigating: true };
        }
      }
    }
    if (state) {
      const us = [];
      deepCollectUsers(state, us, 0, "tiktok");
      userCount = us.length;
      if (us.length) await send({ type: "users", platform: "tiktok", context: "seen", users: us });
    }
    // also harvest whatever the DOM rendered. TikTok playback URLs are
    // short-lived/cookie-bound, so videos go through browser_upload_only while
    // posters/covers can still use normal URL ingest.
    document.querySelectorAll("video").forEach((v, i) => {
      const card = v.closest(
        '[data-e2e="recommend-list-item-container"], [data-e2e="user-post-item"], [data-e2e="browse-video"], [data-e2e="video-card"], article'
      ) || v.parentElement;
      if (hasVisibleVerifiedBadge(card) || hasVisibleTikTokMerchantTag(card) || postEngagementExceedsLimit(card)) return;
      videoUrlsFromElement(v).forEach((u, sourceIndex) => {
        sink.add({
          content_id: "dom_video_" + urlId(u) + "_" + sourceIndex,
          content_type: "video",
          url: u,
          entity_name: entity,
          kind: "post",
          browser_upload: true,
          browser_upload_only: true,
          meta: { tiktok_asset_role: "dom_video", page_url: location.href },
        });
      });
      const poster = v.getAttribute("poster") || v.poster;
      if (poster && /^https?:/.test(poster)) {
        sink.add({
          content_id: "poster_" + urlId(poster),
          content_type: "photo",
          url: poster,
          entity_name: entity,
          kind: "post",
          meta: { tiktok_asset_role: "poster", page_url: location.href },
        });
      }
    });
    document.querySelectorAll("img").forEach((im) => {
      const u = im.currentSrc || im.src;
      if (!u || !/^https?:/.test(u)) return;
      if (!/tiktokcdn|tiktokv|byteimg|muscdn|p16|p19/i.test(u)) return;
      if (/avatar|emoji|icon|logo|profile/i.test(u)) return;
      const card = im.closest(
        '[data-e2e="recommend-list-item-container"], [data-e2e="user-post-item"], [data-e2e="browse-video"], [data-e2e="video-card"], article'
      ) || im.parentElement;
      if (hasVisibleVerifiedBadge(card) || hasVisibleTikTokMerchantTag(card) || postEngagementExceedsLimit(card)) return;
      const w = im.naturalWidth || im.width || 0;
      const h = im.naturalHeight || im.height || 0;
      if ((w && w < 160) || (h && h < 160)) return;
      sink.add({
        content_id: "img_" + urlId(u),
        content_type: "photo",
        url: u,
        entity_name: entity,
        kind: "post",
        meta: { tiktok_asset_role: "dom_image", width: w || null, height: h || null, page_url: location.href },
      });
    });
    const activeRevisit = currentTikTokRevisit();
    sink.items.forEach((it) => {
      it.meta = { ...(it.meta || {}), page_url: location.href };
      if (activeRevisit && activeRevisit.content_id) {
        it.meta.revisit_content_id = activeRevisit.content_id;
        it.meta.revisit_reason = activeRevisit.reason || null;
      }
    });
    const counts = pageContentCounts();
    const usefulNodes = Number(counts.articles || 0) + Number(counts.videos || 0) + Number(counts.images || 0);
    const progressCounts = {
      entity,
      media_candidates: sink.items.length,
      users: userCount,
      state_present: !!state,
      useful_nodes: usefulNodes,
    };
    const response = sink.items.length
      ? await send({ type: "ingest", platform: "tiktok", username: entity, items: sink.items })
      : await send({
          type: "ingest",
          platform: "tiktok",
          username: entity,
          items: [],
          record_empty: true,
          probe_reason: "no_dom_media_candidates",
          probe_meta: { ...progressCounts, content_counts: counts, page_url: location.href },
        }, { timeoutMs: 12000 }).catch(() => null);
    if (sink.items.length || userCount) {
      tiktokClearZeroProgress();
      await tiktokReportPageHealth("healthy", "tiktok_content_progress", progressCounts);
    } else {
      const zeroStreak = tiktokBumpZeroProgress();
      progressCounts.zero_progress_streak = zeroStreak;
      const blankShell = usefulNodes < 2 && Number(counts.links || 0) < 10;
      await tiktokReportPageHealth(
        blankShell || zeroStreak >= 2 ? "recoverable_error_shell" : "zero_content",
        blankShell ? "tiktok_blank_page" : "tiktok_zero_progress",
        progressCounts
      );
    }
    if (activeRevisit) await finishTikTokRevisit(activeRevisit, response, sink.items.length, entity);
    return { targets: 1, saved: sink.items.length, discovered: 0 };
  },
};

