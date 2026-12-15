// @ts-nocheck — Instagram collector (extracted from content.ts, split phase 2).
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
  autoScroll,
  clog,
  currentBrowserMediaRevisit,
  fbWalkGet,
  fbWalkSet,
  fetchJson,
  finishBrowserMediaRevisit,
  forcedRecoveryMode,
  hsleep,
  human,
  makeSink,
  markBrowserMediaRevisitItems,
  maybeStartBrowserMediaRevisit,
  reportBrowserRecoveryProbe,
  send,
  sendSideEffect,
  shuffle,
  sleep,
} from "./shared.js";

// ===========================================================================
// Instagram (same-origin API; full media + 2-hop spider)
// ===========================================================================
export const IG_APP_ID = "936619743392459";
// Persisted query ids read from the IG web bundle (2026-12-05). If IG rotates
// them, the REST fallbacks still run and the cycle logs the GraphQL error.
export const IG_GQL = {
  storyReels: "39989351314045574",      // PolarisStoriesV3ReelPageStandaloneQuery
  profile: "29367295022924226",         // PolarisProfilePageContentQuery
  profilePosts: "40324269663887674",    // PolarisProfilePostsQuery
  highlightsTray: "26970053832668570",  // PolarisProfileStoryHighlightsTrayContentQuery
  taggedPosts: "29462508743399625",     // PolarisProfileTaggedTabContentQuery
};
export function igRelayProviders(names) {
  const out = {};
  names.forEach((n) => { out["__relay_internal__pv__Polaris" + n + "relayprovider"] = false; });
  return out;
}
export const SPIDER_FOLLOWS_PER_SIDE = 35;     // fewer graph calls per profile
export const IG_MAX_ITEMS = 180;               // cap media pages per profile
// Bounded local knobs. Override from the Instagram tab DevTools console with
// localStorage.setItem("ucIgStorySweepCap", "8"), etc. Bounds are deliberate:
// one visible tab, human-paced cycles, and no throughput increase while 429 /
// checkpoint signals are active.
export function igStorySweepCap() { return lsBoundedInt("ucIgStorySweepCap", 6, 5, 8); }
export function igDeepProfileCap() { return lsBoundedInt("ucIgDeepProfileCap", 3, 2, 5); }
export function igRestWindowMs() { return lsBoundedInt("ucIgRestWindowMinutes", 10, 8, 22) * 60000; }
export function igFamousFollowerCap() { return lsBoundedInt("ucIgFamousFollowerCap", 2500, 500, 2500); }
export function igRevisitHourlyCap() { return lsBoundedInt("ucIgRevisitHourlyCap", 11, 0, 11); }
// Per-cycle target budget: a human checks a HANDFUL of profiles, not 257.
// Randomised each cycle; the rest are picked up on later cycles (round-robin).
export function igTargetBudget() {
  const cap = igDeepProfileCap();
  return Math.max(2, Math.min(cap, 2 + ((Math.random() * Math.max(1, cap - 1)) | 0)));
}
export function consumeInstagramRevisitBudget() {
  const cap = igRevisitHourlyCap();
  if (cap <= 0) return false;
  const key = "ucIgRevisitHourlyBudget";
  const bucket = Math.floor(Date.now() / 3600000);
  let state = null;
  try { state = JSON.parse(localStorage.getItem(key) || "null"); } catch (e) {}
  if (!state || state.bucket !== bucket) state = { bucket, count: 0 };
  if (state.count >= cap) return false;
  state.count += 1;
  lsSet(key, JSON.stringify(state));
  return true;
}
export function hasInstagramRevisitBudget() {
  const cap = igRevisitHourlyCap();
  if (cap <= 0) return false;
  const key = "ucIgRevisitHourlyBudget";
  const bucket = Math.floor(Date.now() / 3600000);
  try {
    const state = JSON.parse(localStorage.getItem(key) || "null");
    return !state || state.bucket !== bucket || Number(state.count || 0) < cap;
  } catch (e) {
    return true;
  }
}
export const IG_SEEDED_ACCOUNTS = new Set();  // ds_user_ids self-seeded this session (re-seeds on account switch)

export const instagram = {
  id: "instagram", host: "www.instagram.com", label: "Instagram",
  csrf() { const m = document.cookie.match(/csrftoken=([^;]+)/); return m ? m[1] : ""; },
  headers() { return { "x-ig-app-id": IG_APP_ID, "x-csrftoken": this.csrf(), "x-requested-with": "XMLHttpRequest" }; },

  // Since ~2026-10-16 the web REST endpoints the deep pass used 404 or 500
  // (web_profile_info, feed/user, highlights_tray, reels_media). The web app
  // reads the same data through persisted GraphQL queries; call those with
  // the page's own fb_dtsg/lsd tokens. REST stays as the fallback.
  _gqlTokens() {
    const html = document.documentElement ? document.documentElement.innerHTML : "";
    const dtsg = (html.match(/"DTSGInitialData",\[\],\{"token":"([^"]+)"/) || [])[1] || "";
    const lsd = (html.match(/"LSD",\[\],\{"token":"([^"]+)"/) || [])[1] || "";
    return { dtsg, lsd };
  },
  async gql(docId, friendlyName, variables) {
    const { dtsg, lsd } = this._gqlTokens();
    if (!dtsg) throw new Error("ig graphql: no fb_dtsg on page");
    const body = new URLSearchParams({
      doc_id: docId, variables: JSON.stringify(variables), fb_dtsg: dtsg, lsd,
      fb_api_caller_class: "RelayModern", fb_api_req_friendly_name: friendlyName, server_timestamps: "true",
    });
    // /api/graphql answers "text/javascript", which fetchJson rejects as
    // non-JSON; parse the body here instead.
    const res = await fetch("https://www.instagram.com/api/graphql", {
      method: "POST", credentials: "include", body,
      headers: { ...this.headers(), "content-type": "application/x-www-form-urlencoded", "x-fb-lsd": lsd, "x-fb-friendly-name": friendlyName },
    });
    if (res.status === 429 || res.status === 401 || res.status === 403) throw new WallError("HTTP " + res.status);
    if (!res.ok) { const err = new Error("HTTP " + res.status); err.status = res.status; throw err; }
    const text = (await res.text()).replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
    if (/^\s*</.test(text)) throw new WallError("login/throttle wall");
    let j;
    try { j = JSON.parse(text); } catch (e) { throw new Error("ig graphql " + friendlyName + ": unparseable response"); }
    if (!j || !j.data) throw new Error("ig graphql " + friendlyName + ": " + JSON.stringify((j && j.errors) || j).slice(0, 120));
    return j.data;
  },
  // Same shape as the REST reels_media response ({reels: {<reel id>: reel}}).
  async reelsMedia(reelIds, isHighlight = false) {
    try {
      const d = await this.gql(IG_GQL.storyReels, "PolarisStoriesV3ReelPageStandaloneQuery", {
        reel_ids_arr: reelIds.map(String), media_id: null, is_highlight: isHighlight, ...igRelayProviders(["CommunityNoteStoriesLabelEnabled"]),
      });
      const list = (d.xdt_api__v1__feed__reels_media && d.xdt_api__v1__feed__reels_media.reels_media) || [];
      const reels = {};
      list.forEach((r) => { if (r && r.id != null) reels[String(r.id)] = r; });
      return { reels };
    } catch (e) {
      if (e instanceof WallError) throw e;
      const qs = reelIds.map((id) => "reel_ids=" + encodeURIComponent(id)).join("&");
      return fetchJson("https://www.instagram.com/api/v1/feed/reels_media/?" + qs, { headers: this.headers(), credentials: "include" });
    }
  },
  async _profilePostsPage(username, after) {
    const d = await this.gql(IG_GQL.profilePosts, "PolarisProfilePostsQuery", {
      data: { count: 12, include_reel_media_seen_timestamp: true, include_relationship_info: true, latest_besties_reel_media: true, latest_reel_media: true },
      username, ...(after ? { after, first: 12 } : {}),
      ...igRelayProviders(["ProductTagIndicatorEnabled", "MultiCaptionCarouselEnabled", "ShortDramaEnabled", "SEOIsCrawler", "ThreadsStyleCommentsEnabled", "ReelsRecoDebugOverlayEnabled"]),
    });
    return d.xdt_api__v1__feed__user_timeline_graphql_connection || null;
  },
  // Profile via the profile page's GraphQL query, normalized to the old
  // web_profile_info shape (edge_* counts + first timeline page).
  async _getProfileGql(username) {
    const res = await fetch("https://www.instagram.com/" + encodeURIComponent(username) + "/", { credentials: "include" });
    if (res.status === 429) throw new WallError("HTTP 429");
    if (!res.ok) return null;
    const pk = ((await res.text()).match(/"profile_id":"(\d+)"/) || [])[1];
    if (!pk) return null;
    await hsleep(2000);
    const d = await this.gql(IG_GQL.profile, "PolarisProfilePageContentQuery", {
      id: pk, enable_integrity_filters: true,
      ...igRelayProviders(["CannesGuardianExperienceEnabled", "CASB976ProfileEnabled", "ProfileInformTreatmentBannerEnabled", "WebSchoolsEnabled", "ProfileRingsGradientEnabled", "DSA16EntrypointEnabled", "RepostsConsumptionEnabled", "ShortDramaEnabled"]),
    });
    const u = d && d.user;
    if (!u || !u.username) return null;
    const user = {
      ...u, id: String(u.pk || u.id || pk), _gql: true,
      edge_followed_by: { count: u.follower_count ?? null },
      edge_follow: { count: u.following_count ?? null },
      profile_pic_url_hd: (u.hd_profile_pic_url_info && u.hd_profile_pic_url_info.url) || u.profile_pic_url,
      edge_owner_to_timeline_media: { count: u.media_count ?? null, edges: [], page_info: { has_next_page: false } },
    };
    if (u.is_verified !== true && !(u.is_private && !(u.friendship_status && u.friendship_status.following))) {
      try {
        await hsleep(2000);
        const c = await this._profilePostsPage(u.username);
        if (c) user.edge_owner_to_timeline_media = { count: u.media_count ?? null, edges: c.edges || [], page_info: c.page_info || {} };
      } catch (e) { if (e instanceof WallError) throw e; }
    }
    return user;
  },

  async getProfile(username) {
    const url = "https://www.instagram.com/api/v1/users/web_profile_info/?username=" + encodeURIComponent(username);
    try {
      const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
      return j && j.data && j.data.user;
    } catch (e) {
      if (e && (e.status === 400 || e.status === 404)) {
        const viaGql = await this._getProfileGql(username).catch((err) => { if (err instanceof WallError) throw err; return null; });
        if (viaGql) return viaGql;
        clog("info", `skip unavailable profile ${username}: HTTP ${e.status}`, "instagram");
        return null;
      }
      throw e;
    }
  },
  // Push the full profile (bio, counts, profile photo) -> instagram_profiles +
  // social_users; the server also downloads the profile pic as kind=profile.
  async _sendProfile(user) {
    if (!user || !user.username) return;
    await send({ type: "profile", platform: "instagram", profile: {
      user_id: user.id, username: user.username, full_name: user.full_name,
      bio: user.biography,
      followers_count: user.edge_followed_by && user.edge_followed_by.count,
      following_count: user.edge_follow && user.edge_follow.count,
      posts_count: user.edge_owner_to_timeline_media && user.edge_owner_to_timeline_media.count,
      is_verified: user.is_verified, is_private: user.is_private,
      profile_pic_url: user.profile_pic_url_hd || user.profile_pic_url,
      external_url: user.external_url,
    } }).catch(() => {});
  },
  // Pull caption + engagement off a post node — these are ALREADY in the
  // web_profile_info / feed/user response, so capturing them costs no extra
  // requests. Handles both the GraphQL (edge_*) and v1 (caption/like_count) shapes.
  postMeta(n) {
    const caption =
      (n.edge_media_to_caption && n.edge_media_to_caption.edges && n.edge_media_to_caption.edges[0] && n.edge_media_to_caption.edges[0].node.text) ||
      (n.caption && (n.caption.text || (typeof n.caption === "string" ? n.caption : null))) || null;
    const likes = (n.edge_liked_by && n.edge_liked_by.count) ?? (n.edge_media_preview_like && n.edge_media_preview_like.count) ?? n.like_count ?? null;
    const comments = (n.edge_media_to_comment && n.edge_media_to_comment.count) ?? (n.edge_media_to_parent_comment && n.edge_media_to_parent_comment.count) ?? n.comment_count ?? null;
    const views = n.video_view_count ?? n.view_count ?? n.play_count ?? null;
    return {
      caption, likes_count: likes, comments_count: comments, views_count: views,
      taken_at: n.taken_at_timestamp || n.taken_at || null,
      shortcode: n.shortcode || n.code || null,
      location: (n.location && (n.location.name || n.location.short_name)) || null,
      location_lat: (n.location && (n.location.lat ?? n.location.latitude)) ?? null,
      location_lng: (n.location && (n.location.lng ?? n.location.longitude)) ?? null,
      music_title: (n.clips_music_attribution_info && n.clips_music_attribution_info.song_name)
        || (n.music_metadata && n.music_metadata.music_info && n.music_metadata.music_info.music_asset_info && n.music_metadata.music_info.music_asset_info.title) || null,
      music_author: (n.clips_music_attribution_info && n.clips_music_attribution_info.artist_name)
        || (n.music_metadata && n.music_metadata.music_info && n.music_metadata.music_info.music_asset_info && n.music_metadata.music_info.music_asset_info.display_artist) || null,
    };
  },

  extractMedia(node, username) {
    const out = [];
    const meta = this.postMeta(node);
    if (meta.likes_count !== null && meta.likes_count > INTIMATE_MAX_POST_LIKES) return out;
    const push = (n, cid) => {
      let url = null, type = "photo";
      if (n.video_url) { url = n.video_url; type = "video"; }
      else if (n.video_versions && n.video_versions[0]) { url = n.video_versions[0].url; type = "video"; }
      else if (n.display_url) { url = n.display_url; }
      else if (n.image_versions2 && n.image_versions2.candidates && n.image_versions2.candidates[0]) { url = n.image_versions2.candidates[0].url; }
      if (url) out.push({ content_id: String(cid), content_type: type, url, entity_name: username, meta });
    };
    const cid = node.id || node.pk || node.code;
    const children = (node.edge_sidecar_to_children && node.edge_sidecar_to_children.edges) || node.carousel_media;
    if (children && children.length) children.forEach((c, i) => push(c.node || c, cid + "_" + i));
    else push(node, cid);
    return out;
  },
  // Build a structured post record (caption/likes/comments/hashtags/location) for
  // the instagram_posts table. Hashtags/mentions parsed from the caption text.
  buildPost(n) {
    const m = this.postMeta(n);
    if (m.likes_count !== null && m.likes_count > INTIMATE_MAX_POST_LIKES) return null;
    const cap = m.caption || "";
    return {
      platform_post_id: String(n.id || n.pk || n.code),
      media_type: (n.is_video || n.video_versions) ? "video"
        : (n.carousel_media || n.edge_sidecar_to_children) ? "carousel" : "photo",
      caption: m.caption,
      hashtags: (cap.match(/#[\w.]+/g) || []).map((s) => s.slice(1)),
      mentions: (cap.match(/@[\w.]+/g) || []).map((s) => s.slice(1)),
      location: m.location,
      location_lat: m.location_lat, location_lng: m.location_lng,
      music_title: m.music_title, music_author: m.music_author,
      likes_count: m.likes_count, comments_count: m.comments_count,
      taken_at: m.taken_at, video_duration: n.video_duration || null,
      metadata: { views_count: m.views_count, shortcode: m.shortcode },
    };
  },

  async scrapeUserMedia(user, username, maxItems = IG_MAX_ITEMS) {
    const media = [], posts = [];
    const tl = user.edge_owner_to_timeline_media;
    if (tl && tl.edges) tl.edges.forEach((e) => { media.push(...this.extractMedia(e.node, username)); const post = this.buildPost(e.node); if (post) posts.push(post); });
    let maxId = tl && tl.page_info && tl.page_info.end_cursor;
    let hasNext = tl && tl.page_info && tl.page_info.has_next_page;
    while (hasNext && media.length < maxItems) {
      await hsleep(4000);
      if (user._gql) {
        const c = await this._profilePostsPage(username, maxId);
        if (!c) break;
        (c.edges || []).forEach((e) => { media.push(...this.extractMedia(e.node, username)); const post = this.buildPost(e.node); if (post) posts.push(post); });
        maxId = c.page_info && c.page_info.end_cursor;
        hasNext = !!(c.page_info && c.page_info.has_next_page && maxId);
        continue;
      }
      const url = "https://www.instagram.com/api/v1/feed/user/" + user.id + "/?count=33" + (maxId ? "&max_id=" + maxId : "");
      const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
      (j.items || []).forEach((it) => { media.push(...this.extractMedia(it, username)); const post = this.buildPost(it); if (post) posts.push(post); });
      maxId = j.next_max_id;
      hasNext = j.more_available && !!maxId;
    }
    return { media, posts };
  },

  // ---- stories / highlights / comments (opt-in; extra requests) ----------
  storyItemMedia(it, username, kind) {
    let url = null, type = "photo";
    if (it.video_versions && it.video_versions[0]) { url = it.video_versions[0].url; type = "video"; }
    else if (it.image_versions2 && it.image_versions2.candidates && it.image_versions2.candidates[0]) { url = it.image_versions2.candidates[0].url; }
    const cid = it.pk || it.id;
    const taken_at = it.taken_at || it.device_timestamp || null;
    return url ? [{ content_id: String(cid), content_type: type, url, entity_name: username, kind, taken_at }] : [];
  },
  _reelItems(j, key) {
    const reel = (j.reels && j.reels[key]) || (j.reels_media && j.reels_media[0]) || null;
    return (reel && reel.items) || [];
  },
  async getStories(userId, username) {
    const j = await this.reelsMedia([String(userId)]);
    const media = [];
    this._reelItems(j, String(userId)).forEach((it) => media.push(...this.storyItemMedia(it, username, "story")));
    return media;
  },
  // BULK story capture: the reels_tray returns EVERY followed account that has an
  // active story in ONE request, then reels_media fetches the full items for many
  // reel_ids at once. This captures your whole story feed per cycle in ~1-2
  // requests instead of one-per-profile — MORE coverage AND fewer requests
  // (ban-safer). A user's own story reel_id == their user pk.
  async getStoryTray() {
    const tray = await fetchJson("https://www.instagram.com/api/v1/feed/reels_tray/", { headers: this.headers(), credentials: "include" });
    const entries = (tray.tray || []).filter((t) => t.user && t.user.pk && t.user.is_verified !== true);
    if (!entries.length) return 0;
    const ids = entries.map((t) => String(t.user.pk));
    const nameById = {};
    entries.forEach((t) => { nameById[String(t.user.pk)] = (t.user.username || String(t.user.pk)); });
    let saved = 0;
    for (let i = 0; i < ids.length; i += 20) {
      const chunk = ids.slice(i, i + 20);
      let j;
      try { j = await this.reelsMedia(chunk); }
      catch (e) { if (e instanceof WallError) throw e; continue; }
      for (const id of chunk) {
        const media = [];
        this._reelItems(j, id).forEach((it) => media.push(...this.storyItemMedia(it, nameById[id], "story")));
        if (media.length) { await send({ type: "ingest", platform: "instagram", username: nameById[id], items: media }); saved += media.length; }
      }
      await hsleep(4000);
    }
    if (saved) clog("info", `story tray: +${saved} story media across ${ids.length} account(s)`, "instagram");
    return saved;
  },
  async getHighlights(userId, username, maxReels = 5) {
    let reels;
    try {
      const d = await this.gql(IG_GQL.highlightsTray, "PolarisProfileStoryHighlightsTrayContentQuery", { user_id: String(userId), first: maxReels, max_highlights_to_fetch_on_pagination: maxReels });
      reels = ((d.highlights && d.highlights.edges) || []).map((e) => e && e.node).filter((n) => n && n.id);
    } catch (e) {
      if (e instanceof WallError) throw e;
      const tray = await fetchJson("https://www.instagram.com/api/v1/highlights/" + userId + "/highlights_tray/", { headers: this.headers(), credentials: "include" });
      reels = tray.tray || [];
    }
    reels = reels.slice(0, maxReels);
    const media = [];
    for (const r of reels) {
      await hsleep(4000);
      const j = await this.reelsMedia([String(r.id)], true);
      this._reelItems(j, String(r.id)).forEach((it) => media.push(...this.storyItemMedia(it, username, "highlight")));
    }
    return media;
  },
  async getComments(mediaId) {
    const url = "https://www.instagram.com/api/v1/media/" + mediaId + "/comments/?can_support_threading=true&permalink_enabled=false";
    const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
    return (j.comments || []).filter((c) => !c.user || c.user.is_verified !== true).map((c) => ({
      platform_comment_id: String(c.pk || c.id),
      author_username: c.user && c.user.username,
      author_platform_id: c.user && String(c.user.pk),
      text: c.text, like_count: c.comment_like_count,
      created_at: c.created_at, is_reply: false,
    }));
  },

  // Tagged posts: posts where THIS profile is tagged by someone else (their
  // "Tagged" tab). We file the media under the scraped profile (kind=tagged) and
  // record every tagged user + the post owner into the user registry.
  async getTagged(userId, username) {
    const media = [], users = [], tagged_in = [];
    const taggedUserId = userId != null ? String(userId) : null;
    const taggedUsername = (username || "").replace(/^@/, "") || null;
    const isTaggedRecord = (t) => {
      const u = t && t.user;
      if (!u || u.is_verified === true) return false;
      const uid = u.pk != null ? String(u.pk) : null;
      const uname = (u.username || "").replace(/^@/, "");
      return (taggedUserId && uid === taggedUserId) || (taggedUsername && uname.toLowerCase() === taggedUsername.toLowerCase());
    };
    const addTaggedIn = (it) => {
      if (taggedUserId && it.user && it.user.pk != null && String(it.user.pk) === taggedUserId) return;
      const platformPostId = it.id || it.pk || it.code || null;
      const shortcode = it.shortcode || it.code || null;
      const sourceUrl = shortcode ? `https://www.instagram.com/p/${shortcode}/` : (it.permalink || null);
      const tags = (it.usertags && it.usertags.in) || [];
      const matchingTags = tags.filter(isTaggedRecord);
      const records = matchingTags.length ? matchingTags : [null];
      for (const t of records) {
        tagged_in.push({
          tagged_username: taggedUsername,
          tagged_user_id: taggedUserId,
          tagger_username: it.user && it.user.username ? it.user.username.replace(/^@/, "") : null,
          tagger_user_id: it.user && it.user.pk != null ? String(it.user.pk) : null,
          platform_post_id: platformPostId ? String(platformPostId) : null,
          shortcode: shortcode ? String(shortcode) : null,
          source_url: sourceUrl,
        });
      }
    };
    const take = (it) => {
      if (!it || (it.user && it.user.is_verified === true)) return;
      this.extractMedia(it, username).forEach((m) => media.push({ ...m, kind: "tagged" }));
      addTaggedIn(it);
      if (it.user) users.push({ user_id: it.user.pk, username: it.user.username, display_name: it.user.full_name });
      const tags = (it.usertags && it.usertags.in) || [];
      tags.forEach((t) => { if (t.user && t.user.is_verified !== true) users.push({ user_id: t.user.pk, username: t.user.username, display_name: t.user.full_name }); });
    };
    // usertags/<id>/feed REST is 404 since ~2026-10; the profile's Tagged tab
    // reads PolarisProfileTaggedTabContentQuery. REST stays as the fallback.
    try {
      let after = null;
      for (let page = 0; page < 3; page++) {
        const d = await this.gql(IG_GQL.taggedPosts, "PolarisProfileTaggedTabContentQuery", {
          user_id: String(userId), count: 12, ...(after ? { after, first: 12 } : {}),
          ...igRelayProviders(["ShortDramaEnabled", "SEOIsCrawler"]),
        });
        const c = d.xdt_api__v1__usertags__user_id__feed_connection;
        if (!c) break;
        (c.edges || []).forEach((e) => take(e && e.node));
        after = c.page_info && c.page_info.has_next_page ? c.page_info.end_cursor : null;
        if (!after) break;
        await hsleep(4000);
      }
      return { media, users, tagged_in };
    } catch (e) {
      if (e instanceof WallError) throw e;
    }
    let maxId = "";
    for (let page = 0; page < 3; page++) {
      const url = "https://www.instagram.com/api/v1/usertags/" + userId + "/feed/?count=24" + (maxId ? "&max_id=" + maxId : "");
      const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
      (j.items || []).forEach((it) => {
        if (it.user && it.user.is_verified === true) return;
        this.extractMedia(it, username).forEach((m) => media.push({ ...m, kind: "tagged" }));
        addTaggedIn(it);
        if (it.user) users.push({ user_id: it.user.pk, username: it.user.username, display_name: it.user.full_name });
        const tags = (it.usertags && it.usertags.in) || [];
        tags.forEach((t) => { if (t.user && t.user.is_verified !== true) users.push({ user_id: t.user.pk, username: t.user.username, display_name: t.user.full_name }); });
      });
      maxId = j.next_max_id;
      if (!maxId || !j.more_available) break;
      await hsleep(4000);
    }
    return { media, users, tagged_in };
  },
  async getFollows(userId, kind, max) {
    const out = [];
    let maxId = "";
    while (out.length < max) {
      const url = "https://www.instagram.com/api/v1/friendships/" + userId + "/" + kind + "/?count=50" + (maxId ? "&max_id=" + maxId : "");
      const j = await fetchJson(url, { headers: this.headers(), credentials: "include" });
      (j.users || []).forEach((u) => { if (u && u.username && u.is_verified !== true) out.push({ username: u.username }); });
      maxId = j.next_max_id;
      if (!maxId) break;
      await hsleep(4000);
    }
    return out.slice(0, max);
  },

  // EXPIRING content (24h stories + highlights) — grab these FIRST each cycle.
  async _expiring(user, username) {
    let saved = 0;
    if (!user.id || user.is_verified === true) return 0;
    await hsleep(3500);
    try { const s = await this.getStories(user.id, username); if (s.length) { await send({ type: "ingest", platform: "instagram", username, items: s }); saved += s.length; clog("info", `${username}: +${s.length} story media (expiring)`, "instagram"); } }
    catch (e) { if (e instanceof WallError) throw e; }
    await hsleep(3500);
    try { const h = await this.getHighlights(user.id, username); if (h.length) { await send({ type: "ingest", platform: "instagram", username, items: h }); saved += h.length; clog("info", `${username}: +${h.length} highlight media`, "instagram"); } }
    catch (e) { if (e instanceof WallError) throw e; }
    return saved;
  },

  // DEEP scrape — timeline media + post metadata + comments + tagged + follow-graph.
  async _deep(user, username, hop) {
    let saved = 0, discovered = 0;
    if (user.is_verified === true) return { saved, discovered };
    const { media, posts } = await this.scrapeUserMedia(user, username);
    if (media.length) { await send({ type: "ingest", platform: "instagram", username, items: media }); saved += media.length; }
    if (posts.length) { await send({ type: "posts", platform: "instagram", username, posts }); }
    for (const p of posts.slice(0, 3)) {  // comments: heavy, cap a few posts
      await hsleep(6000);
      try { const cm = await this.getComments(p.platform_post_id); if (cm.length) await send({ type: "comments", platform: "instagram", post_id: p.platform_post_id, comments: cm }); }
      catch (e) { if (e instanceof WallError) throw e; }
    }
    if (user.id) {  // tagged posts -> filed under this profile + tagged users recorded
      await hsleep(5000);
      try {
        const tg = await this.getTagged(user.id, username);
        if (tg.media.length) { await send({ type: "ingest", platform: "instagram", username, items: tg.media }); saved += tg.media.length; clog("info", `${username}: +${tg.media.length} tagged media`, "instagram"); }
        if (tg.users.length) await send({ type: "users", platform: "instagram", context: "tagged", users: tg.users });
        if (tg.tagged_in && tg.tagged_in.length) {
          await send({ type: "tagged_in", platform: "instagram", username, tagged_in: tg.tagged_in });
          clog("info", `${username}: +${tg.tagged_in.length} tagged_in relationship(s)`, "instagram");
        }
      } catch (e) { if (e instanceof WallError) throw e; }
    }
    if (hop < 2 && user.id && Math.random() < 0.3) {  // follow-graph sometimes (human)
      await hsleep(5000);
      const a = await this.getFollows(user.id, "followers", SPIDER_FOLLOWS_PER_SIDE);
      const b = await this.getFollows(user.id, "following", SPIDER_FOLLOWS_PER_SIDE);
      const found = a.concat(b);
      if (found.length) { await send({ type: "discover", platform: "instagram", source: username, hop, discovered: found }); discovered += found.length; }
    }
    return { saved, discovered };
  },

  // Seed the spider from YOUR OWN followers + following (user: "instagram should
  // start from my own followers as seeds"). Runs once per session; the logged-in
  // user id is the ds_user_id cookie. Capped + paced for account safety.
  async seedFromSelf() {
    const m = document.cookie.match(/ds_user_id=(\d+)/);
    if (!m) return;
    const myId = m[1];
    // Owner tag so ig_ingest can record a PER-ACCOUNT follow graph (follow_edges).
    // The extension only ever sees the ONE account you're logged into; you switch
    // accounts (IG's switcher) and this re-runs per account (see runCycle gate).
    let ownerUsername = null;
    try { ownerUsername = (window._sharedData && window._sharedData.config && window._sharedData.config.viewer && window._sharedData.config.viewer.username) || null; } catch (e) {}
    const owner = { id: myId, username: ownerUsername };
    let followers = [], following = [];
    try {
      followers = await this.getFollows(myId, "followers", 200);
      following = await this.getFollows(myId, "following", 200);
    } catch (e) { return; }
    // Record MY real follow graph with the CORRECT relationship context + owner so
    // social_users reflects who follows me ('follower') vs who I follow ('follow'),
    // and follow_edges records it per account. Uses /social/users (honours both).
    if (followers.length) await send({ type: "users", platform: "instagram", context: "follower", owner, users: followers }).catch(() => {});
    if (following.length) await send({ type: "users", platform: "instagram", context: "follow", owner, users: following }).catch(() => {});
    // Still seed the spider from the combined set (hop-0 expansion).
    const users = followers.concat(following);
    if (users.length) {
      await send({ type: "seed", platform: "instagram", users }).catch(() => {});
      clog("info", `self-seed [${ownerUsername || myId}]: ${followers.length} followers + ${following.length} following recorded + seeded`, "instagram");
    }
  },

  async runCycle() {
    if (/^\/direct(?:\/|$)/.test(location.pathname || "")) {
      return { targets: 0, saved: 0, discovered: 0, dm_tab: true };
    }
    const igOwner = instagramLoggedInOwner();
    // FAIRNESS: a finished revisit hands the NEXT cycle to the normal passes
    // (story tray, story sweep, deep profile/comments/tagged). Without this,
    // 11 revisits/hr x 2 cycles each filled every cycle: stories died 10-16
    // and profiles 09-02. An already-active revisit still resumes.
    const igYieldKey = "uc_ig_revisit_yield";
    const igYieldTurn = localStorage.getItem(igYieldKey) === "1";
    const mediaRevisit = await maybeStartBrowserMediaRevisit("instagram", igOwner, { allowNew: !igYieldTurn });
    if (mediaRevisit && mediaRevisit.navigating) return { targets: 1, saved: 0, discovered: 0 };
    if (mediaRevisit && mediaRevisit.content_id) {
      const result = await finishInstagramBrowserMediaRevisit(mediaRevisit, igOwner);
      try { localStorage.setItem(igYieldKey, "1"); } catch (e) {}
      return { targets: 1, saved: result.observed, discovered: 0, media_revisit: true };
    }
    try { localStorage.removeItem(igYieldKey); } catch (e) {}
    // ANTI-BAN (cooperative): the HEADLESS collector shares this IG account. If it's
    // in a 429 cooldown, the extension must rest too — adopt its remaining time as
    // our own wall so we don't probe a flagged account from the other side.
    try {
      const cd = await send({ type: "igCooldown", account: igOwner });
      if (cd && cd.cooling && cd.secs_left > 0) {
        setWall("instagram", Math.ceil(cd.secs_left / 60), igOwner);
        const who = cd.account ? ` for ${cd.account}` : "";
        clog("warn", `IG: headless in 429 cooldown${who} (streak ${cd.streak}, ${Math.ceil(cd.secs_left / 60)}m) — extension resting in sync`, "instagram");
      }
    } catch (e) {}
    // if IG threw a throttle/challenge wall recently (either path), do NOT touch IG
    // at all until it clears — rest in chunks (survives loop respawns via localStorage).
    const left = wallLeftMs("instagram", igOwner);
    if (left > 0) {
      clog("warn", `IG throttled — resting, ${Math.ceil(left / 60000)}m left (not touching IG)`, "instagram");
      await sleep(Math.min(left, human(igRestWindowMs()))); // re-check inside the bounded rest window
      return { targets: 0, saved: 0, discovered: 0, walled: true };
    }
    // Per-account self-seed: capture EACH account's own graph as you switch to it.
    // The extension can't auto-switch IG accounts — you switch (IG's account
    // switcher changes the ds_user_id cookie); when a not-yet-seeded account is
    // active this cycle, seed it once. Covers all your accounts by rotating logins.
    const _dsm = document.cookie.match(/ds_user_id=(\d+)/);
    const _curId = _dsm ? _dsm[1] : null;
    if (_curId && !IG_SEEDED_ACCOUNTS.has(_curId)) { IG_SEEDED_ACCOUNTS.add(_curId); this.seedFromSelf(); }
    const forcedRecovery = forcedRecoveryMode("instagram");
    let saved = 0, discovered = 0, visited = 0;

    // PASS -1 — RESIDENT HOME FEED DOM HARVEST: When the resident tab is on the home feed (/ or /home),
    // scroll and harvest intimate posts & photos directly from the rendered DOM.
    // Pure DOM reads (zero ban-risk API calls), filtered by intimate network rules
    // (no verified, no sponsored, no suggested, <= 500 likes).
    const isFeed = /^\/(?:(?:home|feed)\/?)?$/.test(location.pathname || "");
    if (isFeed) {
      clog("info", "Instagram resident home feed cycle — auto-scrolling", "instagram");
      await reportBrowserRecoveryProbe("instagram", "feed", { mode: "feed" });
      await autoScroll(forcedRecovery ? 3 : 7, 1400, forcedRecovery ? 900 : 1800, {
        maxPauseMs: forcedRecovery ? 1500 : 3000,
      });
      const sink = harvestDom("feed", {
        imgRe: /(cdninstagram\.com|fbcdn\.net)/i,
        junkRe: /profile_pic|rsrc\.php|s150x150|s320x320|emoji|sprite|static/i,
        platform: "instagram",
      });
      const activeMediaRevisit = await currentBrowserMediaRevisit("instagram");
      markBrowserMediaRevisitItems("instagram", sink, activeMediaRevisit);
      const posts = harvestPermalinkPosts(
        /\/(?:p|reel)\/([^/?#]+)/,
        (m) => m[1],
        "instagram"
      );
      const authors = collectPermalinkAuthors(
        /^\/([A-Za-z0-9._]{1,30})(?:\/(?:p|reel|reels))?(?:[/?#]|$)/,
        /^(direct|explore|reels|stories|accounts|your_activity|settings|archive)$/i,
        "instagram"
      );
      if (sink.items.length) {
        await send({
          type: "ingest",
          platform: "instagram",
          username: "feed",
          items: sink.items,
          record_empty: true,
          probe_reason: "instagram_feed_dom_media",
          probe_meta: { posts: posts.length, authors: authors.length },
        }, { timeoutMs: 45000 });
        saved += sink.items.length;
      }
      if (posts.length) {
        sendSideEffect(
          { type: "posts", platform: "instagram", username: "feed", posts },
          "instagram",
          "Instagram feed post write",
          { timeoutMs: 25000 }
        );
      }
      if (authors.length) {
        sendSideEffect(
          { type: "users", platform: "instagram", context: "seen", users: authors },
          "instagram",
          "Instagram seen-user write",
          { timeoutMs: 25000 }
        );
      }
    }

    let resp = [];
    try { resp = (await send({ type: "getTargets", platform: "instagram" })) || []; } catch (e) {}
    const pool = (Array.isArray(resp) ? resp : [])
      .map((t) => (typeof t === "string" ? { username: t, hop: 0 } : t))
      .filter((t) => t && t.username)
      .sort((a, b) => Number(b.is_private === true || b.is_private === "true" || (b.metadata && b.metadata.is_private === true) || (b.metadata && b.metadata.is_private === "true")) - Number(a.is_private === true || a.is_private === "true" || (a.metadata && a.metadata.is_private === true) || (a.metadata && a.metadata.is_private === "true")));
    if (!pool.length) return { targets: isFeed ? 1 : 0, saved, discovered: 0 };
    const cache = new Map();
    const getUser = async (u) => { if (cache.has(u)) return cache.get(u); const p = await this.getProfile(u); cache.set(u, p); return p; };
    const okProfile = (user) => user && user.is_verified !== true &&
      user.is_business_account !== true && user.is_professional_account !== true &&
      ((user.edge_followed_by && user.edge_followed_by.count) || 0) <= igFamousFollowerCap();

    // PASS 0 — WHOLE STORY TRAY. One reels_tray call captures every followed
    // account's active story this cycle (the bulk of your story feed), so the
    // per-profile sweep below is just a top-up for seeds/early-network.
    try {
      saved += await this.getStoryTray();
    } catch (e) {
      if (e instanceof WallError) {
        const mins = await applyThrottleWall("instagram", "story-tray");
        clog("warn", `throttled in story-tray — backing off ${mins}m`, "instagram");
        return { targets: visited, saved, discovered, walled: true };
      }
      clog("warn", `story-tray sweep failed: ${e.message}`, "instagram");
    }
    await hsleep(6000);

    // PASS 1 — EXPIRING FIRST. The server orders seeds (hop 0) at the front, so we
    // sweep stories/highlights for your seed profiles + early network every cycle.
    const sweep = pool.slice(0, igStorySweepCap());
    clog("info", `expiring-first: stories/highlights sweep of ${sweep.length} profile(s)`, "instagram");
    for (const t of sweep) {
      try {
        const user = await getUser(t.username);
        if (!okProfile(user)) continue;
        await this._sendProfile(user);
        saved += await this._expiring(user, t.username);
      } catch (e) {
        if (e instanceof WallError) {
          const mins = await applyThrottleWall("instagram", "sweep");
          clog("warn", `throttled in sweep — backing off ${mins}m (persisted, survives refresh)`, "instagram");
          return { targets: visited, saved, discovered, walled: true };
        }
        clog("warn", `sweep failed ${t.username}: ${e.message}`, "instagram");
      }
      await hsleep(9000);
    }

    // Tagged-backfill cursor: profiles whose tagged tab PASS 2 has already
    // scanned this session (persisted across cycles/restarts, extension storage).
    const taggedDoneList = (await fbWalkGet("uc_ig_tagged_backfill_done", [])) || [];
    const taggedDone = new Set(taggedDoneList.map((u) => String(u).toLowerCase()));

    // PASS 2 — DEEP scrape a small random handful (timeline + posts + comments + tagged).
    const deep = shuffle(pool.slice()).slice(0, igTargetBudget());
    clog("info", `deep scrape: ${deep.length} profile(s)`, "instagram");
    for (const t of deep) {
      const hop = typeof t.hop === "number" ? t.hop : 0;
      try {
        const user = await getUser(t.username);
        visited++;
        if (!user) continue;
        if (user.is_verified === true) { clog("info", `skip verified ${t.username}`, "instagram"); continue; }
        if (!okProfile(user)) { clog("info", `skip famous ${t.username}`, "instagram"); continue; }
        await this._sendProfile(user);
        const r = await this._deep(user, t.username, hop);
        saved += r.saved; discovered += r.discovered;
        taggedDone.add(String(t.username).toLowerCase());
      } catch (e) {
        if (e instanceof WallError) {
          const mins = await applyThrottleWall("instagram", "deep-profile");
          clog("warn", `throttled at ${t.username} — backing off ${mins}m (persisted)`, "instagram");
          break;
        }
        clog("warn", `scrape failed ${t.username}: ${e.message}`, "instagram");
      }
      await hsleep(22000); // ~13–35s between profiles
    }

    // PASS 3 — tagged_in backfill sweep (bounded, resumable): profiles the
    // deep pass has not scanned yet get a tagged-only pass (no media
    // re-download; bridge dedupes pairs idempotently) so historical
    // tagger -> tagged relationships accumulate for the analyzer.
    try {
      const pending = pool
        .filter((t) => !taggedDone.has(String(t.username).toLowerCase()))
        .slice(0, 3);
      if (pending.length) clog("info", `tagged backfill: ${pending.length} profile(s)`, "instagram");
      for (const t of pending) {
        try {
          const user = await getUser(t.username);
          if (user && user.id && user.is_verified !== true && okProfile(user)) {
            const tg = await this.getTagged(user.id, t.username);
            if (tg.tagged_in && tg.tagged_in.length) {
              await send({ type: "tagged_in", platform: "instagram", username: t.username, tagged_in: tg.tagged_in });
              clog("info", `${t.username}: backfill +${tg.tagged_in.length} tagged_in relationship(s)`, "instagram");
            }
            taggedDone.add(String(t.username).toLowerCase());
          } else {
            taggedDone.add(String(t.username).toLowerCase());
          }
        } catch (e) {
          if (e instanceof WallError) {
            await fbWalkSet("uc_ig_tagged_backfill_done", [...taggedDone].slice(-5000));
            const mins = await applyThrottleWall("instagram", "tagged-backfill");
            clog("warn", `throttled in tagged-backfill — backing off ${mins}m (persisted)`, "instagram");
            return { targets: visited, saved, discovered, walled: true };
          }
          clog("warn", `tagged backfill failed ${t.username}: ${e.message}`, "instagram");
        }
        await hsleep(15000);
      }
      await fbWalkSet("uc_ig_tagged_backfill_done", [...taggedDone].slice(-5000));
    } catch (e) {
      if (e instanceof WallError) throw e;
      clog("warn", `tagged backfill sweep failed: ${e.message}`, "instagram");
    }
    return { targets: visited, saved, discovered };
  },
};

export async function finishInstagramBrowserMediaRevisit(activeMediaRevisit, igOwner) {
  const username = activeMediaRevisit.username || igOwner || "instagram";
  await reportBrowserRecoveryProbe("instagram", username, {
    mode: "detail_revisit",
    revisit_content_id: activeMediaRevisit.content_id,
  });
  await autoScroll(3, 900, 1100, { maxPauseMs: 1800 });
  const detailSink = makeSink();
  collectIgDetailDomMedia(detailSink, username, activeMediaRevisit);
  markBrowserMediaRevisitItems("instagram", detailSink, activeMediaRevisit);
  const ingestResponse = await send({
    type: "ingest",
    platform: "instagram",
    username,
    items: detailSink.items,
    record_empty: true,
    probe_reason: detailSink.items.length ? "detail_revisit_dom_media" : "detail_revisit_no_dom_media",
    probe_meta: { revisit_content_id: activeMediaRevisit.content_id },
  }, { timeoutMs: 45000 });
  await sendInstagramPageComments();
  await finishBrowserMediaRevisit(
    "instagram",
    activeMediaRevisit,
    ingestResponse,
    detailSink.items.length,
    username
  );
  return { observed: detailSink.items.length };
}

// Comments for the post page that is ALREADY loaded (zero extra requests).
// The per-profile deep pass that used to call /api/v1/media/<id>/comments/ is
// starved by detail revisits (instagram_comments dead since 2026-09-02), but
// every revisit lands on a /p/ page whose first comments page is
// server-rendered into application/json — harvest it there.
export async function sendInstagramPageComments() {
  try {
    if (!/^\/(?:p|reel|reels|tv)\//i.test(location.pathname || "")) return 0;
    const texts = Array.from(document.querySelectorAll('script[type="application/json"]'))
      .map((el) => el.textContent || "")
      .filter((t) => t.includes("comments_connection"));
    let sent = 0;
    for (const batch of igCommentsFromJsonTexts(texts)) {
      await send({ type: "comments", platform: "instagram", post_id: batch.post_id, comments: batch.comments, collection_surface: "detail_page" }, { timeoutMs: 20000 });
      sent += batch.comments.length;
    }
    if (sent) clog("info", `instagram · +${sent} comment(s) from post page`, "instagram");
    return sent;
  } catch (e) {
    clog("warn", `Instagram post-page comments skipped: ${e && e.message ? e.message : e}`, "instagram");
    return 0;
  }
}

export function collectIgEmbeddedPostMedia(sink, username, activeMediaRevisit) {
  try {
    const shortcode = (location.pathname.match(/^\/(?:p|reel|reels|tv)\/([^/?#]+)/i) || [])[1] || "";
    const targetPk = activeMediaRevisit && activeMediaRevisit.content_id
      ? String(activeMediaRevisit.content_id).split("_")[0]
      : "";
    if (!shortcode && !targetPk) return;
    const seen = typeof WeakSet !== "undefined" ? new WeakSet() : null;
    const visit = (node, depth = 0) => {
      if (!node || typeof node !== "object" || depth > 16) return;
      if (seen) {
        if (seen.has(node)) return;
        seen.add(node);
      }
      if (Array.isArray(node)) {
        for (const el of node) visit(el, depth + 1);
        return;
      }
      const pk = node.pk != null ? String(node.pk) : "";
      const code = typeof node.code === "string" ? node.code : (typeof node.shortcode === "string" ? node.shortcode : "");
      const matchesPost = (shortcode && code === shortcode) || (targetPk && pk === targetPk);
      if (matchesPost && (node.carousel_media || node.edge_sidecar_to_children || node.video_versions || node.video_url || node.image_versions2 || node.display_url)) {
        const userObj = node.user || node.owner || {};
        if (userObj && userObj.is_verified === true) return;
        const postAuthor = (userObj && userObj.username) || username || "instagram";
        instagram.extractMedia(node, postAuthor).forEach((item) => {
          sink.add({
            ...item,
            meta: {
              ...(item.meta || {}),
              post_url: location.href,
              ig_asset_role: "embedded_script_json",
            },
          });
        });
      }
      for (const v of Object.values(node)) {
        if (v && typeof v === "object") visit(v, depth + 1);
      }
    };
    for (const s of document.querySelectorAll('script[type="application/json"]')) {
      const txt = s.textContent || "";
      if (!txt || (!txt.includes("carousel_media") && !txt.includes("video_versions") && !txt.includes("image_versions2"))) continue;
      if (shortcode && !txt.includes(shortcode) && targetPk && !txt.includes(targetPk)) continue;
      try { visit(JSON.parse(txt), 0); } catch (_) {}
    }
  } catch (_) {}
}

export function collectIgDetailDomMedia(sink, username, activeMediaRevisit = null) {
  collectIgEmbeddedPostMedia(sink, username, activeMediaRevisit);
  if (sink.items.length > 0) return;
  harvestDom(username || "instagram", {
    imgRe: /(cdninstagram\.com|fbcdn\.net)/i,
    junkRe: /profile|s\d+x\d+|emoji|sprite|static/i,
    platform: "instagram",
  }).items.forEach((item) => sink.add(item));
}


import { collectPermalinkAuthors, harvestDom, harvestPermalinkPosts } from "./dom.js";
