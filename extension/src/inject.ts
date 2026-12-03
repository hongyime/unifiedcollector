// @ts-nocheck — inject.ts runs in the PAGE's MAIN-world JS context. Per
// docs/plans/extension-bundler.md step 15 we keep bodies unchecked at the
// initial TS conversion so import shapes are strictly typed without
// blocking the rollout on a full-strict pass. A follow-up pass will
// remove @ts-nocheck file-by-file.

// MAIN-world network hook. Runs in the PAGE's JS context (not the isolated
// content-script world) so it can wrap window.fetch + XMLHttpRequest and read the
// JSON the page already fetches from Meta's own APIs. This is the robust, ban-safe
// way to get engagement counts (likes/replies/reposts) for Threads & Instagram —
// we read Meta's real responses instead of replicating signed GraphQL calls.
//
// It does NOT issue any extra requests; it only observes responses the page makes.
// Harvested post records are handed to the content script via window.postMessage.
(function () {
  const UC_INJECT_VERSION = "1.23.128";
  const existingHook = window.__UC_HOOKED__;
  if (existingHook && existingHook.version === UC_INJECT_VERSION) return;

  const HOST = location.hostname;
  const platform = /threads\.com$/.test(HOST) ? "threads"
    : /instagram\.com$/.test(HOST) ? "instagram"
    : /(^|\.)x\.com$/.test(HOST) || /twitter\.com$/.test(HOST) ? "x"
    : /facebook\.com$/.test(HOST) ? "facebook"
    : /tiktok\.com$/.test(HOST) ? "tiktok"
    : /strava\.com$/.test(HOST) ? "strava" : null;
  if (!platform) return;
  window.__UC_HOOKED__ = { version: UC_INJECT_VERSION, platform, installed_at: Date.now() };

  function emit(posts) {
    if (posts && posts.length) {
      window.postMessage({ __uc: true, type: "posts", platform, posts }, "*");
    }
  }
  function emitUsers(users, context, owner) {
    if (users && users.length) {
      window.postMessage({ __uc: true, type: "users", platform, context: context || "seen", owner: owner || null, users }, "*");
    }
  }
  function emitMedia(username, items) {
    if (items && items.length) {
      window.postMessage({ __uc: true, type: "ingest", platform, username: username || "timeline", items }, "*");
    }
  }
  function followContextFromPath() {
    try {
      let owner = null, side = null;
      if (platform === "x") {
        const m = location.pathname.match(/^\/([A-Za-z0-9_]{1,20})\/(followers|following|verified_followers|following_verified)\/?$/i);
        if (m) { owner = m[1]; side = /^follow/i.test(m[2]) && m[2] !== "followers" ? "follow" : "follower"; }
      } else if (platform === "threads") {
        const m = location.pathname.match(/^\/@([A-Za-z0-9._]{1,30})\/(followers|following)\/?$/i);
        if (m) { owner = m[1]; side = m[2].toLowerCase() === "following" ? "follow" : "follower"; }
      }
      if (!owner || !side) return null;
      const stored = (localStorage.getItem("uc_owner_" + platform) || "").trim().replace(/^@/, "");
      if (stored && stored.toLowerCase() !== owner.toLowerCase()) return null;
      return { context: side, owner: { username: owner } };
    } catch (e) { return null; }
  }

  // TikTok signs its API requests, so we OBSERVE the follower/following modal's
  // /api/user/list/ response (no extra requests) rather than replicate the signed
  // call. scene tells us which side: 21 = following (I follow), 67 = followers
  // (follows me). Users get the 'follow'/'follower' relationship context so the
  // owner's own list becomes their real graph in social_users.
  // Resolve the logged-in TikTok owner, but ONLY when the profile being VIEWED is
  // that same account (its own follower/following list) — so we never mis-attribute
  // someone else's followers to your per-account graph (follow_edges).
  function _tiktokOwner() {
    try {
      let me = null;
      const uni = window.__UNIVERSAL_DATA_FOR_REHYDRATION__;
      if (uni && uni["__DEFAULT_SCOPE__"]) {
        const scope = uni["__DEFAULT_SCOPE__"];
        me = (scope["webapp.app-context"] && scope["webapp.app-context"].user && scope["webapp.app-context"].user.uniqueId)
          || (scope["webapp.user-detail"] && scope["webapp.user-detail"].userInfo && scope["webapp.user-detail"].userInfo.user && scope["webapp.user-detail"].userInfo.user.uniqueId)
          || null;
      }
      if (!me && window.SIGI_STATE && window.SIGI_STATE.AppContext && window.SIGI_STATE.AppContext.user) {
        me = window.SIGI_STATE.AppContext.user.uniqueId || null;
      }
      if (!me) return null;
      const viewed = (location.pathname.match(/^\/@([^/?#]+)/) || [])[1];
      if (viewed && viewed.toLowerCase() === String(me).toLowerCase()) return { username: me };
      return null;
    } catch (e) { return null; }
  }

  const _emittedTk = new Set();
  function harvestTikTokList(url, text) {
    if (!text || text.length > 6_000_000) return;
    let json; try { json = JSON.parse(text); } catch (e) { return; }
    const list = json && (json.userList || json.user_list);
    if (!Array.isArray(list) || !list.length) return;
    let scene = null;
    try { scene = new URL(url, location.href).searchParams.get("scene"); } catch (e) {}
    const context = scene === "67" ? "follower" : scene === "21" ? "follow" : "seen";
    const owner = context !== "seen" ? _tiktokOwner() : null;
    const users = [];
    for (const item of list) {
      const u = (item && (item.user || item)) || {};
      const uname = u.uniqueId || u.unique_id;
      if (!uname) continue;
      const id = u.id || u.uid || u.secUid;
      const k = context + ":" + (id || uname);
      if (_emittedTk.has(k)) continue;
      if (_emittedTk.size > 8000) _emittedTk.clear();
      _emittedTk.add(k);
      users.push({ user_id: id != null ? String(id) : null, username: uname,
                   display_name: u.nickname || null, profile_pic_url: u.avatarThumb || u.avatarMedium || null });
    }
    if (users.length) emitUsers(users, context, owner);
  }
  // any object that looks like a user (username + id) is someone we've "seen"
  // — commenters, likers, reactors, taggers, followers the page loaded.
  function userFrom(o) {
    if (!o || typeof o !== "object") return null;
    const username = o.username || o.screen_name || (o.core && o.core.screen_name);       // X uses screen_name (legacy or core)
    const pk = o.pk || o.id || o.rest_id;
    if (!username || typeof username !== "string") return null;
    return { user_id: pk != null ? String(pk) : null, username,
             display_name: o.full_name || o.name || (o.core && o.core.name) || null,
             profile_pic_url: o.profile_pic_url || o.profile_image_url_https || (o.avatar && o.avatar.image_url) || null };
  }

  // Pull engagement off a Threads/IG post node (handles both shapes defensively).
  function postFrom(node) {
    if (!node || typeof node !== "object") return null;
    const pk = node.pk || node.id || node.code;
    const caption = node.caption && (node.caption.text || (typeof node.caption === "string" ? node.caption : null));
    const tpa = node.text_post_app_info || {};
    const likes = node.like_count;
    const replies = tpa.direct_reply_count ?? node.comment_count;
    const reposts = tpa.repost_count ?? tpa.reshare_count ?? node.reshare_count;
    // require a real post signal so we don't emit noise
    if (!pk || (likes === undefined && caption == null && replies === undefined)) return null;
    const user = node.user || {};
    return {
      platform_post_id: String(pk),
      author_username: user.username || null,
      caption: caption || null,
      likes_count: typeof likes === "number" ? likes : null,
      comments_count: typeof replies === "number" ? replies : null,
      reposts_count: typeof reposts === "number" ? reposts : null,
      taken_at: node.taken_at || node.taken_at_timestamp || null,
    };
  }

  // X/Twitter tweet node (GraphQL): engagement lives in obj.legacy.*
  function tweetFrom(obj) {
    const lg = obj.legacy;
    if (!lg || lg.favorite_count === undefined) return null;
    const pid = obj.rest_id || lg.id_str;
    if (!pid) return null;
    let author = null;
    try {
      const ures = obj.core && obj.core.user_results && obj.core.user_results.result;
      author = (ures && ures.core && ures.core.screen_name)
        || (ures && ures.legacy && ures.legacy.screen_name)
        || null;
    } catch (e) {}
    return {
      platform_post_id: String(pid),
      author_username: author,
      caption: lg.full_text || null,
      likes_count: lg.favorite_count ?? null,
      comments_count: lg.reply_count ?? null,
      reposts_count: lg.retweet_count ?? null,
      quote_count: lg.quote_count ?? null,
      views_count: (obj.views && (obj.views.count ? parseInt(obj.views.count, 10) : null)) ?? null,
      taken_at: lg.created_at ? Math.floor(Date.parse(lg.created_at) / 1000) : null,
    };
  }

  function _ucHash(s) {
    s = String(s || "");
    let h = 5381;
    for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) >>> 0;
    return h.toString(36);
  }

  function xMediaFromTweet(obj, tweet) {
    const items = [];
    if (platform !== "x" || !obj || !tweet || !tweet.platform_post_id) return items;
    const lg = obj.legacy || {};
    const media = []
      .concat((lg.extended_entities && lg.extended_entities.media) || [])
      .concat((lg.entities && lg.entities.media) || []);
    const seen = new Set();
    media.forEach((m, idx) => {
      const photo = m && (m.media_url_https || m.media_url);
      if (photo && /^https?:\/\/pbs\.twimg\.com\//i.test(photo) && !seen.has(photo)) {
        seen.add(photo);
        const url = (() => {
          try {
            const u = new URL(photo);
            if (/\/media\//i.test(u.pathname)) u.searchParams.set("name", "orig");
            return u.toString();
          } catch (e) { return photo; }
        })();
        items.push({
          content_id: `gql_img_${tweet.platform_post_id}_${idx}_${_ucHash(url)}`,
          content_type: "photo",
          url,
          entity_name: tweet.author_username || "timeline",
          kind: "post",
          meta: {
            x_asset_role: "graphql_image",
            post_id: tweet.platform_post_id,
            author_username: tweet.author_username || null,
            post_url: tweet.platform_post_id ? `https://x.com/${tweet.author_username || "i"}/status/${tweet.platform_post_id}` : null,
          },
        });
      }
      const variants = ((m && m.video_info && m.video_info.variants) || [])
        .filter((v) => v && v.url && /video\/mp4/i.test(v.content_type || "") && /\.mp4(?:$|\?)/i.test(v.url))
        .sort((a, b) => Number(b.bitrate || 0) - Number(a.bitrate || 0));
      if (variants.length) {
        const v = variants[0];
        if (!seen.has(v.url)) {
          seen.add(v.url);
          items.push({
            content_id: `gql_vid_${tweet.platform_post_id}_${idx}_${Number(v.bitrate || 0)}_${_ucHash(v.url)}`,
            content_type: "video",
            url: v.url,
            entity_name: tweet.author_username || "timeline",
            kind: "post",
            browser_upload: true,
            browser_upload_only: true,
            meta: {
              x_asset_role: "graphql_video_mp4",
              post_id: tweet.platform_post_id,
              author_username: tweet.author_username || null,
              bitrate: v.bitrate || null,
              post_url: tweet.platform_post_id ? `https://x.com/${tweet.author_username || "i"}/status/${tweet.platform_post_id}` : null,
            },
          });
        }
      }
    });
    return items;
  }

  function _fbDecodeFeedbackId(rawId) {
    if (!rawId) return null;
    const s = String(rawId).trim();
    if (!s) return null;
    if (/^(?:pfbid[\w]+|\d{6,})$/i.test(s)) return s;
    try {
      const decoded = atob(s);
      if (decoded.startsWith("feedback:")) {
        const inner = decoded.slice("feedback:".length).trim();
        if (inner) return inner;
      }
    } catch (e) {}
    return s;
  }

  function _fbVideoFromNode(obj) {
    if (!obj || typeof obj !== "object") return null;
    if (obj.is_verified === true) return null;
    let url = null;
    let quality = null;
    const prog = obj.videoDeliveryResponseResult && obj.videoDeliveryResponseResult.progressive_urls;
    if (Array.isArray(prog) && prog.length) {
      const valid = prog.filter((p) => p && typeof p.progressive_url === "string" && /^https?:\/\//i.test(p.progressive_url));
      const hd = valid.find((p) => String(p.metadata && p.metadata.quality || "").toUpperCase() === "HD");
      const chosen = hd || valid[0];
      if (chosen) {
        url = chosen.progressive_url;
        quality = (chosen.metadata && chosen.metadata.quality) || null;
      }
    }
    if (!url) {
      for (const key of ["playable_url_quality_hd", "browser_native_hd_url", "playable_url", "browser_native_sd_url"]) {
        const cand = obj[key];
        if (typeof cand === "string" && /^https?:\/\//i.test(cand)) {
          url = cand;
          quality = /hd/i.test(key) ? "HD" : "SD";
          break;
        }
      }
    }
    if (!url) return null;
    const vidId = obj.id || obj.video_id || obj.fbid || _ucHash(url);
    const postUrl = (typeof obj.permalink_url === "string" && /^https?:\/\/(?:www\.|m\.)?facebook\.com\//i.test(obj.permalink_url) ? obj.permalink_url : null)
      || (typeof obj.url === "string" && /^https?:\/\/(?:www\.|m\.)?facebook\.com\//i.test(obj.url) ? obj.url : null);
    return {
      content_id: `fb_vid_${String(vidId)}`,
      content_type: "video",
      url,
      entity_name: "feed",
      kind: "post",
      browser_upload: true,
      browser_upload_only: true,
      meta: {
        fb_asset_role: "graphql_progressive_video",
        video_id: obj.id ? String(obj.id) : null,
        quality,
        post_url: postUrl,
      },
    };
  }

  function scan(obj, out, users, media, depth, seenObjs) {
    const maxDepth = platform === "facebook" ? 32 : 12;
    if (!obj || depth > maxDepth || (out.length > 400 && users.length > 1500)) return;
    if (typeof obj !== "object") return;
    if (seenObjs) {
      if (seenObjs.has(obj)) return;
      seenObjs.add(obj);
    }
    if (Array.isArray(obj)) { for (const v of obj) scan(v, out, users, media, depth + 1, seenObjs); return; }
    if (platform === "x" && obj.legacy && obj.legacy.favorite_count !== undefined) {
      const t = tweetFrom(obj);
      if (t) {
        out.push(t);
        xMediaFromTweet(obj, t).forEach((item) => media.push(item));
      }
    } else if (platform === "facebook" && obj.reaction_count && typeof obj.reaction_count.count === "number") {
      // FB feedback node carries engagement; id from the story it belongs to (or decoded Relay feedback id).
      const pid = obj.subscription_target_id || obj.share_fbid || _fbDecodeFeedbackId(obj.id) || obj.associated_group_id;
      if (pid) {
        const comments = (obj.total_comment_count != null ? obj.total_comment_count
          : (obj.comment_rendering_instance && obj.comment_rendering_instance.comments && obj.comment_rendering_instance.comments.total_count));
        out.push({
          platform_post_id: String(pid),
          likes_count: obj.reaction_count.count,
          comments_count: typeof comments === "number" ? comments : null,
          shares_count: (obj.share_count && obj.share_count.count) ?? (obj.reshare_count && obj.reshare_count.count) ?? null,
        });
      }
    } else if (platform === "facebook" && (obj.videoDeliveryResponseResult || obj.playable_url_quality_hd || obj.playable_url || obj.browser_native_hd_url || obj.browser_native_sd_url)) {
      const fbVid = _fbVideoFromNode(obj);
      if (fbVid) media.push(fbVid);
    } else if (obj.like_count !== undefined || obj.text_post_app_info || (obj.caption && obj.pk)) {
      const p = postFrom(obj);
      if (p) out.push(p);
    }
    if ((obj.username || obj.screen_name || (obj.core && obj.core.screen_name)) && (obj.pk !== undefined || obj.id !== undefined || obj.rest_id !== undefined)) {
      const u = userFrom(obj);
      if (u) users.push(u);
    }
    for (const k in obj) { const v = obj[k]; if (v && typeof v === "object") scan(v, out, users, media, depth + 1, seenObjs); }
  }

  // Session-level dedup so the SAME post/user isn't re-emitted on every GraphQL
  // response (the feed re-fetches constantly -> was spamming "posts[threads] saved 4").
  const _emittedP = new Set(), _emittedU = new Set(), _emittedM = new Set();
  const _cap = (s) => { if (s.size > 5000) s.clear(); };

  function harvestText(text) {
    if (!text || text.length > 6_000_000) return;
    const cleaned = String(text).replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
    const chunks = [];
    try {
      chunks.push(JSON.parse(cleaned));
    } catch (e) {
      if (!cleaned.includes("\n")) return;
      for (const line of cleaned.split(/\r?\n/)) {
        const trimmed = line.trim().replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
        if (!trimmed || (trimmed[0] !== "{" && trimmed[0] !== "[")) continue;
        try { chunks.push(JSON.parse(trimmed)); } catch (_e) {}
      }
      if (!chunks.length) return;
    }
    const out = [], users = [], media = [];
    const seenObjs = typeof WeakSet !== "undefined" ? new WeakSet() : null;
    for (const chunk of chunks) {
      scan(chunk, out, users, media, 0, seenObjs);
    }
    _cap(_emittedP); _cap(_emittedU); _cap(_emittedM);
    emit(out.filter((p) => (_emittedP.has(p.platform_post_id) ? false : _emittedP.add(p.platform_post_id))));
    emitMedia(platform === "facebook" ? "feed" : "timeline", media.filter((item) => {
      const k = item.content_id || item.url;
      return _emittedM.has(k) ? false : _emittedM.add(k);
    }));
    const rel = followContextFromPath();
    emitUsers(users.filter((u) => { const k = u.user_id || u.username; return _emittedU.has(k) ? false : _emittedU.add(k); }),
      rel && rel.context, rel && rel.owner);
  }

  const apiRe = /graphql|\/api\/v1\//;  // IG/Threads /api/graphql + X /i/api/graphql

  const tkListRe = /\/api\/user\/list\//;  // TikTok follower/following modal
  const stravaStreamsRe = /\/(?:api\/v3\/)?activities\/(\d+)\/streams(?:[?#/]|$)/;

  const _emittedStravaStreams = new Set();
  function _streamData(container, key) {
    try {
      if (!container) return [];
      if (Array.isArray(container)) {
        for (const item of container) {
          if (!item || typeof item !== "object") continue;
          if (item.type === key || item.name === key || item.key === key) {
            return Array.isArray(item.data) ? item.data : [];
          }
        }
        return [];
      }
      if (typeof container === "object") {
        const raw = container[key];
        if (Array.isArray(raw)) return raw;
        if (raw && typeof raw === "object" && Array.isArray(raw.data)) return raw.data;
      }
    } catch (e) {}
    return [];
  }
  function harvestStravaStreams(url, text, status) {
    try {
      if (platform !== "strava" || !text || text.length > 12_000_000) return;
      const m = String(url || "").match(stravaStreamsRe);
      const activityId = m && m[1];
      if (!activityId) return;
      const statusCode = Number(status || 0);
      if (statusCode === 429 || statusCode === 401 || statusCode === 403) {
        const statusKey = activityId + ":http:" + statusCode;
        if (_emittedStravaStreams.has(statusKey)) return;
        if (_emittedStravaStreams.size > 1000) _emittedStravaStreams.clear();
        _emittedStravaStreams.add(statusKey);
        window.postMessage({
          __uc: true,
          type: "strava_streams",
          platform: "strava",
          activity_id: activityId,
          request_url: String(url).slice(0, 500),
          http_status: statusCode,
          point_count: 0,
          streams: {},
        }, "*");
        return;
      }
      let json; try { json = JSON.parse(text); } catch (e) { return; }
      const latlng = _streamData(json, "latlng");
      if (!Array.isArray(latlng) || latlng.length < 2) return;
      const key = activityId + ":" + latlng.length;
      if (_emittedStravaStreams.has(key)) return;
      if (_emittedStravaStreams.size > 1000) _emittedStravaStreams.clear();
      _emittedStravaStreams.add(key);
      window.postMessage({
        __uc: true,
        type: "strava_streams",
        platform: "strava",
        activity_id: activityId,
        request_url: String(url).slice(0, 500),
        http_status: status || null,
        point_count: latlng.length,
        streams: {
          latlng,
          time: _streamData(json, "time"),
          altitude: _streamData(json, "altitude"),
          distance: _streamData(json, "distance"),
          heartrate: _streamData(json, "heartrate"),
          cadence: _streamData(json, "cadence"),
          watts: _streamData(json, "watts"),
          speed: _streamData(json, "speed"),
          grade_smooth: _streamData(json, "grade_smooth"),
        },
      }, "*");
    } catch (e) {}
  }

  const origFetch = window.fetch;
  window.fetch = function (...args) {
    const p = origFetch.apply(this, args);
    try {
      const url = String((args[0] && (args[0].url || args[0])) || "");
      if (platform === "tiktok" && tkListRe.test(url)) {
        p.then((r) => { try { r.clone().text().then((t) => harvestTikTokList(url, t)).catch(() => {}); } catch (e) {} }).catch(() => {});
      } else if (platform === "strava" && stravaStreamsRe.test(url)) {
        p.then((r) => { try { r.clone().text().then((t) => harvestStravaStreams(url, t, r.status)).catch(() => {}); } catch (e) {} }).catch(() => {});
      } else if (apiRe.test(url)) {
        p.then((r) => { try { r.clone().text().then(harvestText).catch(() => {}); } catch (e) {} }).catch(() => {});
      }
    } catch (e) {}
    return p;
  };

  const OrigOpen = XMLHttpRequest.prototype.open;
  const OrigSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__uc_url = url;
    this.__uc_method = String(method || "GET").toUpperCase();
    return OrigOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    try {
      const url = String(this.__uc_url || "");
      if (platform === "x" && this.__uc_method === "GET") {
        try {
          const observed = new URL(url, location.href);
          if (/^(?:www\.)?(?:x\.com|twitter\.com)$/i.test(observed.hostname) &&
              /^\/i\/api\/2\//.test(observed.pathname) &&
              !/graphql/i.test(observed.pathname)) {
            window.postMessage({ __uc: true, type: "x_observed_xhr_get", url: observed.href }, "*");
          }
        } catch (e) {}
      }
      if (platform === "tiktok" && tkListRe.test(url)) {
        this.addEventListener("load", function () {
          try { if (typeof this.responseText === "string") harvestTikTokList(url, this.responseText); } catch (e) {}
        });
      } else if (platform === "strava" && stravaStreamsRe.test(url)) {
        this.addEventListener("load", function () {
          try { if (typeof this.responseText === "string") harvestStravaStreams(url, this.responseText, this.status); } catch (e) {}
        });
      } else if (apiRe.test(url)) {
        this.addEventListener("load", function () {
          try { if (typeof this.responseText === "string") harvestText(this.responseText); } catch (e) {}
        });
      }
    } catch (e) {}
    return OrigSend.apply(this, arguments);
  };

  if (platform === "facebook") {
    const _scannedFbScripts = typeof WeakSet !== "undefined" ? new WeakSet() : null;
    const harvestFacebookSsrScripts = () => {
      try {
        for (const s of document.querySelectorAll('script[type="application/json"]')) {
          if (_scannedFbScripts && _scannedFbScripts.has(s)) continue;
          const t = s.textContent || "";
          if (!t || (!t.includes("progressive_url") && !t.includes("playable_url") && !t.includes("browser_native_") && !t.includes("reaction_count"))) continue;
          if (_scannedFbScripts) _scannedFbScripts.add(s);
          harvestText(t);
        }
      } catch (e) {}
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => {
        setTimeout(harvestFacebookSsrScripts, 500);
        setTimeout(harvestFacebookSsrScripts, 2500);
      });
    } else {
      setTimeout(harvestFacebookSsrScripts, 200);
      setTimeout(harvestFacebookSsrScripts, 2000);
    }
  }

  // Main-world blob: URL relay. Content scripts (isolated world) request a
  // credentialed fetch via window.postMessage; we fetch using the page's real
  // Referer/Sec-Fetch/cache, return only an object URL string + metadata (never
  // touching the bridge secret), and revoke on command or safety timeout.
  const _ucActiveBlobUrls = new Set();
  const _UC_BLOB_MAX_BYTES = 256 * 1024 * 1024;
  window.addEventListener("message", async (ev) => {
    try {
      if (ev.source !== window) return;
      const m = ev.data;
      if (!m || typeof m !== "object") return;
      if (m.__uc_cmd === "revoke_blob") {
        const blobUrl = typeof m.blobUrl === "string" ? m.blobUrl : "";
        if (blobUrl && _ucActiveBlobUrls.has(blobUrl)) {
          _ucActiveBlobUrls.delete(blobUrl);
          try { URL.revokeObjectURL(blobUrl); } catch (_) {}
        }
        return;
      }
      if (m.__uc_cmd !== "fetch_blob") return;
      const reqId = m.reqId;
      const url = typeof m.url === "string" ? m.url : "";
      const reply = (payload) => {
        window.postMessage({ __uc: true, type: "blob_fetch_result", reqId, ...payload }, "*");
      };
      if (!reqId || !/^https:\/\//i.test(url)) {
        reply({ ok: false, reason: "invalid_blob_fetch_url" });
        return;
      }
      const maxBytes = Math.min(_UC_BLOB_MAX_BYTES, Math.max(1024, Number(m.maxBytes || _UC_BLOB_MAX_BYTES) || _UC_BLOB_MAX_BYTES));
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 40000);
      try {
        const resp = await origFetch.call(window, url, { credentials: "include", signal: ctrl.signal });
        if (!resp.ok) {
          reply({ ok: false, reason: "http_" + resp.status });
          return;
        }
        const headerSize = Number(resp.headers.get("content-length") || 0);
        if (headerSize && headerSize > maxBytes) {
          reply({ ok: false, reason: "too_large_header", bytes: headerSize });
          return;
        }
        const blob = await resp.blob();
        if (!blob || blob.size === 0) {
          reply({ ok: false, reason: "empty_blob" });
          return;
        }
        if (blob.size > maxBytes) {
          reply({ ok: false, reason: "too_large", bytes: blob.size });
          return;
        }
        const blobUrl = URL.createObjectURL(blob);
        _ucActiveBlobUrls.add(blobUrl);
        setTimeout(() => {
          if (_ucActiveBlobUrls.has(blobUrl)) {
            _ucActiveBlobUrls.delete(blobUrl);
            try { URL.revokeObjectURL(blobUrl); } catch (_) {}
          }
        }, 120000);
        reply({
          ok: true,
          blobUrl,
          size: blob.size,
          mimeType: blob.type || resp.headers.get("content-type") || "",
        });
      } catch (err) {
        reply({ ok: false, reason: err && err.name === "AbortError" ? "timeout" : String(err && err.message || err) });
      } finally {
        clearTimeout(timer);
      }
    } catch (_) {}
  });

  // Direct-message collection was retired. Keep the old implementation out of
  // the page world until it can be deleted with its historical migration.
  if (false && platform === "tiktok") {
    // Keep the liveness pulse outside the descriptor/proxy setup below. If a
    // site bundle changes window.WebSocket in a way we do not expect, the
    // watchdog should still learn that the page-world hook loaded.
    let _hookProbes = 0;
    let _hookSamples = 0;
    function _postDmHeartbeat() {
      try {
        window.postMessage({
          __uc: true, type: "dm_heartbeat", platform,
          probes_sent: _hookProbes, samples_shipped: _hookSamples,
        }, "*");
      } catch (e) {}
    }
    try {
      const HEARTBEAT_MIN = 5;
      setInterval(_postDmHeartbeat, HEARTBEAT_MIN * 60 * 1000);
      setTimeout(_postDmHeartbeat, 15 * 1000);
    } catch (e) {}

    try {
      const OrigWS = window.WebSocket;
      const _nativeAddEventListener = (() => {
        try {
          const add = window.EventTarget && window.EventTarget.prototype
            && window.EventTarget.prototype.addEventListener;
          return typeof add === "function" ? add : null;
        } catch (e) { return null; }
      })();
      const _wsProbed = new Set();
      // Only sample frames on TikTok's frontier socket, above a size
      // threshold and with a per-socket cap.
      const _dmSockRe = /im-ws[^/]*\.tiktok\.com\/ws/i;
      const _sampleCount = new Map();
      // SAMPLE_MAX was originally 6 (~"confirm the wire format is protobuf"
      // fits in 6 handshake frames). But TikTok's frontier socket opens with
      // ~6 stereotyped session-status frames before any user traffic arrives,
      // so the cap always hit on session-init and every real DM after that
      // was dropped — verified empirically: 61 captured samples were byte-
      // identical PayloadRelatedMethod=20032 pushes with only 27 distinct
      // inner sha256 values across hours of capture, zero message content.
      // Now that the bridge's P1.1 rotation keeps only the newest 200 files
      // per platform, we can afford a much looser per-session cap; the
      // 24-byte SAMPLE_MIN_BYTES floor still skips MQTT/heartbeat pings.
      const SAMPLE_MAX = 200, SAMPLE_MIN_BYTES = 24;
      // P1.3: WS-hook heartbeat counters. shipSample/probe increment these;
      // _postDmHeartbeat formerly emitted the retired hook telemetry.
      function abToB64(buf) {
        let s = ""; const b = new Uint8Array(buf);
        for (let i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
        return btoa(s);
      }
      function shipSample(u, key, buf) {
        try {
          const n = _sampleCount.get(key) || 0;
          if (n >= SAMPLE_MAX || !buf) return;
          if (buf.byteLength < SAMPLE_MIN_BYTES) return;
          _sampleCount.set(key, n + 1);
          _hookSamples++;
          window.postMessage({ __uc: true, type: "dm_sample", platform,
            url: u.slice(0, 200), size: buf.byteLength, b64: abToB64(buf) }, "*");
        } catch (e) {}
      }

      // ── Minimal in-tab protobuf reader (Option B of #39, TikTok decoder) ──
      // Enough to walk the TikTok frontier envelope + inner message wrapper.
      // Wire format primer:
      //   tag varint = (field_number << 3) | wire_type
      //   wire_type: 0=varint, 1=64-bit fixed, 2=length-delimited, 5=32-bit
      // We only need varint + length-delimited for the TikTok frames we've
      // reverse-engineered; other wires are decoded to raw bytes so they
      // don't crash the walker on schema drift.
      function _pbReadVarint(buf, i) {
        let result = 0n, shift = 0n;
        while (i < buf.length) {
          const b = buf[i++];
          result |= BigInt(b & 0x7f) << shift;
          if (!(b & 0x80)) return [result, i];
          shift += 7n;
          if (shift > 63n) throw new Error("varint too long");
        }
        throw new Error("varint truncated");
      }
      function _pbDecode(buf) {
        // Returns Array<[fieldNum, wire, value]>. Value is BigInt for varint,
        // Uint8Array for length-delimited, number for 32/64-bit fixed. Non-
        // fatal on truncation — returns what it parsed cleanly.
        const out = [];
        let i = 0;
        while (i < buf.length) {
          let tag, next;
          try {
            [tag, next] = _pbReadVarint(buf, i);
          } catch (e) { break; }
          i = next;
          const fn = Number(tag >> 3n);
          const wire = Number(tag & 0x7n);
          if (fn === 0) break;
          if (wire === 0) {
            let v; try { [v, i] = _pbReadVarint(buf, i); } catch (e) { break; }
            out.push([fn, 0, v]);
          } else if (wire === 2) {
            let len; try { [len, i] = _pbReadVarint(buf, i); } catch (e) { break; }
            const L = Number(len);
            if (i + L > buf.length) break;
            out.push([fn, 2, buf.subarray(i, i + L)]);
            i += L;
          } else if (wire === 1) {
            if (i + 8 > buf.length) break;
            i += 8; out.push([fn, 1, null]);
          } else if (wire === 5) {
            if (i + 4 > buf.length) break;
            i += 4; out.push([fn, 5, null]);
          } else {
            break;
          }
        }
        return out;
      }
      function _pbFindFirst(fields, fnum, wire) {
        for (const f of fields) if (f[0] === fnum && f[1] === wire) return f[2];
        return undefined;
      }
      function _pbFindAll(fields, fnum, wire) {
        const out = [];
        for (const f of fields) if (f[0] === fnum && f[1] === wire) out.push(f[2]);
        return out;
      }
      function _bufToUtf8(u8) {
        try { return new TextDecoder("utf-8", { fatal: false }).decode(u8); }
        catch (e) { return null; }
      }
      // Big-uint → string preserves TikTok's uint64 IDs (message_id, sender_uid)
      // that can't fit in a JS Number without precision loss.
      function _bigToStr(b) { return typeof b === "bigint" ? b.toString() : String(b); }

      // TikTok frontier DM decoder. Given a raw binary WS frame, returns
      // {threads: [...], messages: [...]} shaped for the retired bridge payload,
      // or null when the frame isn't a user-event message. Structure derived
      // empirically — see tmp/dm_analysis/decode_raw.py + inspect_unknown.py
      // and src/db/migrations/add_tiktok_dm.sql for the field map.
      function _ttDecode(buf) {
        try {
          const u8 = new Uint8Array(buf);
          const outer = _pbDecode(u8);
          // Only decode method=5 (user event); method=20032 is server heartbeat.
          const method = _pbFindFirst(outer, 3, 0);
          if (method === undefined || Number(method) !== 5) return null;
          const inner = _pbFindFirst(outer, 8, 2);
          if (!inner) return null;
          const innerFields = _pbDecode(inner);
          // field 6 → wrapper containing field 500 → message envelope(s).
          const wrap = _pbFindFirst(innerFields, 6, 2);
          if (!wrap) return null;
          const wrapFields = _pbDecode(wrap);
          const envelopes = _pbFindAll(wrapFields, 500, 2);
          if (!envelopes.length) return null;
          const threads = [];
          const messages = [];
          const seenThreads = new Set();
          for (const env of envelopes) {
            const envF = _pbDecode(env);
            const cid = _pbFindFirst(envF, 2, 2);
            const conversationId = cid ? _bufToUtf8(cid) : null;
            const convType = _pbFindFirst(envF, 3, 0);
            // repeated field 5 = message entries
            for (const entry of _pbFindAll(envF, 5, 2)) {
              const eF = _pbDecode(entry);
              // The inner conversation_id (field 1) matches the outer one on
              // real messages; still prefer it as the source of truth.
              const inCid = _pbFindFirst(eF, 1, 2);
              const entryCid = inCid ? _bufToUtf8(inCid) : conversationId;
              const mid = _pbFindFirst(eF, 3, 0);
              const msgType = _pbFindFirst(eF, 6, 0);
              const senderUid = _pbFindFirst(eF, 7, 0);
              const contentBuf = _pbFindFirst(eF, 8, 2);
              const createTimeMs = _pbFindFirst(eF, 10, 0);
              const secUidBuf = _pbFindFirst(eF, 14, 2);
              const contentStr = contentBuf ? _bufToUtf8(contentBuf) : null;
              let contentJson = null;
              try { contentJson = contentStr ? JSON.parse(contentStr) : null; }
              catch (e) { contentJson = null; }
              // Skip RPC-style events (command_type is set) — mark_read, typing
              // indicators, etc. — those aren't user messages and would pollute
              // the tiktok_dm table with 'text=null' rows keyed on RPC IDs.
              if (contentJson && typeof contentJson === "object"
                  && "command_type" in contentJson) continue;
              // Speculative media URL extraction for aweType != 0. Field names
              // are best-effort from public reverse engineering; unknown
              // shapes fall through to media_url=null (raw_content is
              // preserved so post-hoc extraction can still recover the URL).
              // Handled aweTypes: 1=sticker, 2=image, 3=video, 5=audio,
              // 6=gif, 7=share.
              let mediaUrl = null;
              if (contentJson && typeof contentJson === "object") {
                const j = contentJson;
                const aw = typeof j.aweType === "number" ? j.aweType : -1;
                if (aw === 1) mediaUrl = j.stickerUrl
                  || (j.imageInfo && (j.imageInfo.url || j.imageInfo.imageUri)) || null;
                else if (aw === 2) mediaUrl = j.imageUri || j.display_image
                  || (j.imageInfo && (j.imageInfo.imageUri || j.imageInfo.url)) || null;
                else if (aw === 3) mediaUrl = (j.videoInfo &&
                  (j.videoInfo.playAddr || j.videoInfo.playUri || j.videoInfo.url))
                  || j.videoUrl || null;
                else if (aw === 5) mediaUrl = (j.audioInfo &&
                  (j.audioInfo.playUrl || j.audioInfo.url)) || j.audioUrl || null;
                else if (aw === 6) mediaUrl = j.giphyUrl || j.gifUrl
                  || (j.gifInfo && (j.gifInfo.url || j.gifInfo.playAddr)) || null;
                else if (aw === 7) mediaUrl = (j.item && j.item.share
                    && j.item.share.share_url) || j.share_url || null;
              }
              // Metadata key-value pairs live under repeated field 9.
              let clientMsgId = null, isStranger = null;
              for (const kv of _pbFindAll(eF, 9, 2)) {
                const kvF = _pbDecode(kv);
                const k = _bufToUtf8(_pbFindFirst(kvF, 1, 2) || new Uint8Array());
                const v = _bufToUtf8(_pbFindFirst(kvF, 2, 2) || new Uint8Array());
                if (k === "s:client_message_id") clientMsgId = v || null;
                else if (k === "s:is_stranger") isStranger = (v === "true");
              }
              if (mid === undefined || !entryCid) continue;
              messages.push({
                message_id: _bigToStr(mid),
                conversation_id: entryCid,
                sender_uid: senderUid !== undefined ? _bigToStr(senderUid) : null,
                sender_secuid: secUidBuf ? _bufToUtf8(secUidBuf) : null,
                text: contentJson && typeof contentJson === "object"
                  ? (contentJson.text || null) : null,
                aweType: contentJson && typeof contentJson === "object"
                  ? (typeof contentJson.aweType === "number" ? contentJson.aweType : null) : null,
                message_type: msgType !== undefined ? Number(msgType) : null,
                create_time_ms: createTimeMs !== undefined ? _bigToStr(createTimeMs) : null,
                client_message_id: clientMsgId,
                is_stranger: isStranger,
                media_url: mediaUrl,
                raw_content: contentJson,
              });
              if (entryCid && !seenThreads.has(entryCid)) {
                seenThreads.add(entryCid);
                threads.push({
                  conversation_id: entryCid,
                  conversation_type: convType !== undefined ? Number(convType) : null,
                  last_activity_ms: createTimeMs !== undefined ? _bigToStr(createTimeMs) : null,
                });
              }
            }
          }
          if (!messages.length) return null;
          return { threads, messages };
        } catch (e) {
          return null;
        }
      }

      // Owner UID lives in the WS URL as `device_id=<uid>`. Cached per socket.
      function _extractOwner(url) {
        try {
          const m = String(url || "").match(/[?&]device_id=(\d+)/);
          return m ? m[1] : "";
        } catch (e) { return ""; }
      }

      function _frameKind(d) {
        try {
          if (d instanceof ArrayBuffer) return "arraybuffer";
          if (ArrayBuffer.isView && ArrayBuffer.isView(d)) return d.constructor && d.constructor.name || "arraybuffer_view";
          if (typeof Blob !== "undefined" && d instanceof Blob) return "blob";
        } catch (e) {}
        return typeof d;
      }
      function _frameSize(d) {
        try {
          if (d instanceof ArrayBuffer) return d.byteLength;
          if (ArrayBuffer.isView && ArrayBuffer.isView(d)) return d.byteLength;
          if (typeof Blob !== "undefined" && d instanceof Blob) return d.size;
        } catch (e) {}
        return null;
      }
      function _decodeAndPost(u, buf) {
        try {
          if (platform === "tiktok" && buf.byteLength >= SAMPLE_MIN_BYTES) {
            const decoded = _ttDecode(buf);
            if (decoded) {
              window.postMessage({
                __uc: true, type: "dm_decoded", platform,
                owner: _extractOwner(u),
                threads: decoded.threads, messages: decoded.messages,
              }, "*");
            }

          }
        } catch (e) {}
      }
      function _handleWSFrame(u, key, isDm, d) {
        try {
          if (typeof d === "string") {
            let j; try { j = JSON.parse(d); } catch (e) { return; }
            window.postMessage({ __uc: true, type: platform + "_dm", platform, frame: j }, "*");
            return;
          }
          if (!_wsProbed.has(key)) {
            _wsProbed.add(key);
            _hookProbes++;
            window.postMessage({ __uc: true, type: "dm_probe", platform, transport: "ws",
              url: u.slice(0, 200), frame_kind: _frameKind(d), frame_size: _frameSize(d) }, "*");
          }
          if (!isDm) return;
          let buf = null;
          if (d instanceof ArrayBuffer) {
            buf = d;
          } else if (ArrayBuffer.isView && ArrayBuffer.isView(d)) {
            buf = d.buffer.slice(d.byteOffset, d.byteOffset + d.byteLength);
          }
          if (buf) {
            shipSample(u, key, buf);
            _decodeAndPost(u, buf);
          } else if (typeof Blob !== "undefined" && d instanceof Blob) {
            const fr = new FileReader();
            fr.onload = function () {
              try {
                const out = fr.result;
                if (out instanceof ArrayBuffer) {
                  shipSample(u, key, out);
                  _decodeAndPost(u, out);
                }
              } catch (e) {}
            };
            fr.readAsArrayBuffer(d);
          }
        } catch (e) {}
      }

      const _observedSockets = typeof WeakSet !== "undefined" ? new WeakSet() : null;
      const _wrappedConstructors = typeof WeakMap !== "undefined" ? new WeakMap() : null;
      const _wrappedWSFns = typeof WeakSet !== "undefined" ? new WeakSet() : null;
      function _observeSocket(ws, url) {
        try {
          const addListener = _nativeAddEventListener
            || (ws && typeof ws.addEventListener === "function" ? ws.addEventListener : null);
          if (!ws || typeof addListener !== "function") return ws;
          if (_observedSockets) {
            if (_observedSockets.has(ws)) return ws;
            _observedSockets.add(ws);
          } else if (ws.__uc_ws_observed) {
            return ws;
          } else {
            try { Object.defineProperty(ws, "__uc_ws_observed", { value: true }); } catch (e) {}
          }
          const u = String(url || "");
          const key = u.split("?")[0] || u;
          const isDm = _dmSockRe.test(u);
          const onMessage = function (ev) {
            try { _handleWSFrame(u, key, isDm, ev && ev.data); } catch (e) {}
          };
          try {
            addListener.call(ws, "message", onMessage, false);
          } catch (e) {
            try { ws.addEventListener("message", onMessage, false); } catch (_e) {}
          }
        } catch (e) {}
        return ws;
      }
      function _copyWSConstants(target, source) {
        for (const name of ["CONNECTING", "OPEN", "CLOSING", "CLOSED"]) {
          try {
            const desc = Object.getOwnPropertyDescriptor(source, name);
            if (desc) Object.defineProperty(target, name, desc);
            else target[name] = source[name];
          } catch (e) {
            try { target[name] = source[name]; } catch (_e) {}
          }
        }
      }
      function _isWrappedWS(fn) {
        try { return _wrappedWSFns ? _wrappedWSFns.has(fn) : !!fn.__uc_ws_hook; }
        catch (e) { return false; }
      }
      function _markWrapped(fn) {
        try {
          if (_wrappedWSFns) _wrappedWSFns.add(fn);
          else Object.defineProperty(fn, "__uc_ws_hook", { value: true });
        } catch (e) {}
        return fn;
      }
      function _makeWrappedWS(NativeWS) {
        if (typeof NativeWS !== "function") return NativeWS;
        if (_isWrappedWS(NativeWS)) return NativeWS;
        if (_wrappedConstructors && _wrappedConstructors.has(NativeWS)) {
          return _wrappedConstructors.get(NativeWS);
        }
        let WrappedWS = null;
        if (typeof Proxy === "function" && typeof Reflect === "object" && Reflect.construct) {
          WrappedWS = new Proxy(NativeWS, {
            construct(target, args, newTarget) {
              let ws;
              try { ws = Reflect.construct(target, args, newTarget || target); }
              catch (e) { ws = Reflect.construct(target, args); }
              return _observeSocket(ws, args && args[0]);
            },
            apply(target, thisArg, args) {
              return Reflect.apply(target, thisArg, args);
            },
          });
        } else {
          WrappedWS = function WebSocket(url, protocols) {
            const ws = protocols !== undefined ? new NativeWS(url, protocols) : new NativeWS(url);
            return _observeSocket(ws, url);
          };
          try { WrappedWS.prototype = NativeWS.prototype; } catch (e) {}
          _copyWSConstants(WrappedWS, NativeWS);
        }
        _markWrapped(WrappedWS);
        try {
          Object.defineProperty(NativeWS.prototype, "constructor", {
            value: WrappedWS, writable: true, configurable: true,
          });
        } catch (e) {}
        if (_wrappedConstructors) _wrappedConstructors.set(NativeWS, WrappedWS);
        return WrappedWS;
      }

      // Modern IG/TikTok bundles sometimes overwrite window.WebSocket after
      // document_start or compare constructor/prototype identity. Keep a native-
      // shaped Proxy in the getter and wrap later assignments instead of leaving
      // a plain function replacement that can be bypassed or detected.
      const _wsDesc = Object.getOwnPropertyDescriptor(window, "WebSocket");
      let _currentWrappedWS = _makeWrappedWS(OrigWS);
      function _installWSWrapper() {
        try {
          const desc = Object.getOwnPropertyDescriptor(window, "WebSocket");
          if (desc && !desc.configurable) {
            try { window.WebSocket = _currentWrappedWS; } catch (_e) {}
            return;
          }
          Object.defineProperty(window, "WebSocket", {
            configurable: true,
            enumerable: desc ? !!desc.enumerable : (_wsDesc ? !!_wsDesc.enumerable : true),
            get() { return _currentWrappedWS; },
            set(v) {
              try {
                if (!v || v === _currentWrappedWS) return;
                _currentWrappedWS = _makeWrappedWS(v);
              } catch (e) {
                _currentWrappedWS = v;
              }
            },
          });
        } catch (e) {
          try { window.WebSocket = _currentWrappedWS; } catch (_e) {}
        }
      }
      function _ensureWSWrapper() {
        try {
          const current = window.WebSocket;
          if (current && current !== _currentWrappedWS) {
            _currentWrappedWS = _makeWrappedWS(current);
            _installWSWrapper();
          }
        } catch (e) {}
      }
      _installWSWrapper();
      try { setInterval(_ensureWSWrapper, 2000); } catch (e) {}

    } catch (e) {}
  }
})();
