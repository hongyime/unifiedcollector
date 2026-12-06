"use strict";
(() => {
  // extension/src/inject.ts
  (function() {
    const UC_INJECT_VERSION = "1.23.128";
    const existingHook = window.__UC_HOOKED__;
    if (existingHook && existingHook.version === UC_INJECT_VERSION) return;
    const HOST = location.hostname;
    const platform = /threads\.com$/.test(HOST) ? "threads" : /instagram\.com$/.test(HOST) ? "instagram" : /(^|\.)x\.com$/.test(HOST) || /twitter\.com$/.test(HOST) ? "x" : /facebook\.com$/.test(HOST) ? "facebook" : /tiktok\.com$/.test(HOST) ? "tiktok" : /strava\.com$/.test(HOST) ? "strava" : null;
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
          if (m) {
            owner = m[1];
            side = /^follow/i.test(m[2]) && m[2] !== "followers" ? "follow" : "follower";
          }
        } else if (platform === "threads") {
          const m = location.pathname.match(/^\/@([A-Za-z0-9._]{1,30})\/(followers|following)\/?$/i);
          if (m) {
            owner = m[1];
            side = m[2].toLowerCase() === "following" ? "follow" : "follower";
          }
        }
        if (!owner || !side) return null;
        const stored = (localStorage.getItem("uc_owner_" + platform) || "").trim().replace(/^@/, "");
        if (stored && stored.toLowerCase() !== owner.toLowerCase()) return null;
        return { context: side, owner: { username: owner } };
      } catch (e) {
        return null;
      }
    }
    function _tiktokOwner() {
      try {
        let me = null;
        const uni = window.__UNIVERSAL_DATA_FOR_REHYDRATION__;
        if (uni && uni["__DEFAULT_SCOPE__"]) {
          const scope = uni["__DEFAULT_SCOPE__"];
          me = scope["webapp.app-context"] && scope["webapp.app-context"].user && scope["webapp.app-context"].user.uniqueId || scope["webapp.user-detail"] && scope["webapp.user-detail"].userInfo && scope["webapp.user-detail"].userInfo.user && scope["webapp.user-detail"].userInfo.user.uniqueId || null;
        }
        if (!me && window.SIGI_STATE && window.SIGI_STATE.AppContext && window.SIGI_STATE.AppContext.user) {
          me = window.SIGI_STATE.AppContext.user.uniqueId || null;
        }
        if (!me) return null;
        const viewed = (location.pathname.match(/^\/@([^/?#]+)/) || [])[1];
        if (viewed && viewed.toLowerCase() === String(me).toLowerCase()) return { username: me };
        return null;
      } catch (e) {
        return null;
      }
    }
    const _emittedTk = /* @__PURE__ */ new Set();
    function harvestTikTokList(url, text) {
      if (!text || text.length > 6e6) return;
      let json;
      try {
        json = JSON.parse(text);
      } catch (e) {
        return;
      }
      const list = json && (json.userList || json.user_list);
      if (!Array.isArray(list) || !list.length) return;
      let scene = null;
      try {
        scene = new URL(url, location.href).searchParams.get("scene");
      } catch (e) {
      }
      const context = scene === "67" ? "follower" : scene === "21" ? "follow" : "seen";
      const owner = context !== "seen" ? _tiktokOwner() : null;
      const users = [];
      for (const item of list) {
        const u = item && (item.user || item) || {};
        const uname = u.uniqueId || u.unique_id;
        if (!uname) continue;
        const id = u.id || u.uid || u.secUid;
        const k = context + ":" + (id || uname);
        if (_emittedTk.has(k)) continue;
        if (_emittedTk.size > 8e3) _emittedTk.clear();
        _emittedTk.add(k);
        users.push({
          user_id: id != null ? String(id) : null,
          username: uname,
          display_name: u.nickname || null,
          profile_pic_url: u.avatarThumb || u.avatarMedium || null
        });
      }
      if (users.length) emitUsers(users, context, owner);
    }
    function userFrom(o) {
      if (!o || typeof o !== "object") return null;
      const username = o.username || o.screen_name || o.core && o.core.screen_name;
      const pk = o.pk || o.id || o.rest_id;
      if (!username || typeof username !== "string") return null;
      return {
        user_id: pk != null ? String(pk) : null,
        username,
        display_name: o.full_name || o.name || o.core && o.core.name || null,
        profile_pic_url: o.profile_pic_url || o.profile_image_url_https || o.avatar && o.avatar.image_url || null
      };
    }
    function postFrom(node) {
      if (!node || typeof node !== "object") return null;
      const pk = node.pk || node.id || node.code;
      const caption = node.caption && (node.caption.text || (typeof node.caption === "string" ? node.caption : null));
      const tpa = node.text_post_app_info || {};
      const likes = node.like_count;
      const replies = tpa.direct_reply_count ?? node.comment_count;
      const reposts = tpa.repost_count ?? tpa.reshare_count ?? node.reshare_count;
      if (!pk || likes === void 0 && caption == null && replies === void 0) return null;
      const user = node.user || {};
      return {
        platform_post_id: String(pk),
        author_username: user.username || null,
        caption: caption || null,
        likes_count: typeof likes === "number" ? likes : null,
        comments_count: typeof replies === "number" ? replies : null,
        reposts_count: typeof reposts === "number" ? reposts : null,
        taken_at: node.taken_at || node.taken_at_timestamp || null
      };
    }
    function tweetFrom(obj) {
      const lg = obj.legacy;
      if (!lg || lg.favorite_count === void 0) return null;
      const pid = obj.rest_id || lg.id_str;
      if (!pid) return null;
      let author = null;
      try {
        const ures = obj.core && obj.core.user_results && obj.core.user_results.result;
        author = ures && ures.core && ures.core.screen_name || ures && ures.legacy && ures.legacy.screen_name || null;
      } catch (e) {
      }
      return {
        platform_post_id: String(pid),
        author_username: author,
        caption: lg.full_text || null,
        likes_count: lg.favorite_count ?? null,
        comments_count: lg.reply_count ?? null,
        reposts_count: lg.retweet_count ?? null,
        quote_count: lg.quote_count ?? null,
        views_count: (obj.views && (obj.views.count ? parseInt(obj.views.count, 10) : null)) ?? null,
        taken_at: lg.created_at ? Math.floor(Date.parse(lg.created_at) / 1e3) : null
      };
    }
    function _ucHash(s) {
      s = String(s || "");
      let h = 5381;
      for (let i = 0; i < s.length; i++) h = (h << 5) + h + s.charCodeAt(i) >>> 0;
      return h.toString(36);
    }
    function xMediaFromTweet(obj, tweet) {
      const items = [];
      if (platform !== "x" || !obj || !tweet || !tweet.platform_post_id) return items;
      const lg = obj.legacy || {};
      const media = [].concat(lg.extended_entities && lg.extended_entities.media || []).concat(lg.entities && lg.entities.media || []);
      const seen = /* @__PURE__ */ new Set();
      media.forEach((m, idx) => {
        const photo = m && (m.media_url_https || m.media_url);
        if (photo && /^https?:\/\/pbs\.twimg\.com\//i.test(photo) && !seen.has(photo)) {
          seen.add(photo);
          const url = (() => {
            try {
              const u = new URL(photo);
              if (/\/media\//i.test(u.pathname)) u.searchParams.set("name", "orig");
              return u.toString();
            } catch (e) {
              return photo;
            }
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
              post_url: tweet.platform_post_id ? `https://x.com/${tweet.author_username || "i"}/status/${tweet.platform_post_id}` : null
            }
          });
        }
        const variants = (m && m.video_info && m.video_info.variants || []).filter((v) => v && v.url && /video\/mp4/i.test(v.content_type || "") && /\.mp4(?:$|\?)/i.test(v.url)).sort((a, b) => Number(b.bitrate || 0) - Number(a.bitrate || 0));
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
                post_url: tweet.platform_post_id ? `https://x.com/${tweet.author_username || "i"}/status/${tweet.platform_post_id}` : null
              }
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
      } catch (e) {
      }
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
          quality = chosen.metadata && chosen.metadata.quality || null;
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
      const postUrl = (typeof obj.permalink_url === "string" && /^https?:\/\/(?:www\.|m\.)?facebook\.com\//i.test(obj.permalink_url) ? obj.permalink_url : null) || (typeof obj.url === "string" && /^https?:\/\/(?:www\.|m\.)?facebook\.com\//i.test(obj.url) ? obj.url : null);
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
          post_url: postUrl
        }
      };
    }
    let _xProfileBuf = [];
    function xProfileFrom(o) {
      if (!o || !o.rest_id) return null;
      const lg = o.legacy || {};
      const rc = o.relationship_counts || {};
      const followers = typeof rc.followers === "number" ? rc.followers : lg.followers_count;
      if (typeof followers !== "number") return null;
      const core = o.core || {};
      const username = core.screen_name || lg.screen_name;
      if (!username || typeof username !== "string") return null;
      const bio = o.profile_bio && o.profile_bio.description || lg.description || null;
      const urls = o.profile_bio && o.profile_bio.entities && o.profile_bio.entities.url && o.profile_bio.entities.url.urls || lg.entities && lg.entities.url && lg.entities.url.urls || [];
      const website = o.website && (o.website.url || o.website.expanded_url) || urls[0] && (urls[0].expanded_url || urls[0].url) || null;
      const following = typeof rc.following === "number" ? rc.following : typeof lg.friends_count === "number" ? lg.friends_count : null;
      const tweets = o.tweet_counts && typeof o.tweet_counts.tweets === "number" ? o.tweet_counts.tweets : typeof lg.statuses_count === "number" ? lg.statuses_count : null;
      return {
        platform_user_id: username,
        username,
        display_name: core.name || lg.name || null,
        bio,
        followers_count: followers,
        following_count: following,
        posts_count: tweets,
        is_verified: !!(o.is_blue_verified || lg.verified || o.verification && o.verification.verified),
        is_private: !!(lg.protected || o.privacy && o.privacy.protected),
        profile_pic_url: o.avatar && o.avatar.image_url || lg.profile_image_url_https || null,
        external_url: website,
        location: o.location && o.location.location || lg.location || null,
        joined_text: core.created_at || lg.created_at || null,
        metadata: { source: "x_graphql_user", rest_id: String(o.rest_id) }
      };
    }
    function scan(obj, out, users, media, depth, seenObjs) {
      const maxDepth = platform === "facebook" ? 32 : platform === "x" ? 24 : 12;
      if (!obj || depth > maxDepth || out.length > 400 && users.length > 1500) return;
      if (typeof obj !== "object") return;
      if (seenObjs) {
        if (seenObjs.has(obj)) return;
        seenObjs.add(obj);
      }
      if (Array.isArray(obj)) {
        for (const v of obj) scan(v, out, users, media, depth + 1, seenObjs);
        return;
      }
      if (platform === "x" && obj.rest_id && obj.core && (obj.relationship_counts || obj.legacy && obj.legacy.followers_count !== void 0)) {
        const xp = xProfileFrom(obj);
        if (xp) _xProfileBuf.push(xp);
      }
      if (platform === "x" && obj.legacy && obj.legacy.favorite_count !== void 0) {
        const t = tweetFrom(obj);
        if (t) {
          out.push(t);
          xMediaFromTweet(obj, t).forEach((item) => media.push(item));
        }
      } else if (platform === "facebook" && obj.reaction_count && typeof obj.reaction_count.count === "number") {
        const pid = obj.subscription_target_id || obj.share_fbid || _fbDecodeFeedbackId(obj.id) || obj.associated_group_id;
        if (pid) {
          const comments = obj.total_comment_count != null ? obj.total_comment_count : obj.comment_rendering_instance && obj.comment_rendering_instance.comments && obj.comment_rendering_instance.comments.total_count;
          out.push({
            platform_post_id: String(pid),
            likes_count: obj.reaction_count.count,
            comments_count: typeof comments === "number" ? comments : null,
            shares_count: (obj.share_count && obj.share_count.count) ?? (obj.reshare_count && obj.reshare_count.count) ?? null
          });
        }
      } else if (platform === "facebook" && (obj.videoDeliveryResponseResult || obj.playable_url_quality_hd || obj.playable_url || obj.browser_native_hd_url || obj.browser_native_sd_url)) {
        const fbVid = _fbVideoFromNode(obj);
        if (fbVid) media.push(fbVid);
      } else if (obj.like_count !== void 0 || obj.text_post_app_info || obj.caption && obj.pk) {
        const p = postFrom(obj);
        if (p) out.push(p);
      }
      if ((obj.username || obj.screen_name || obj.core && obj.core.screen_name) && (obj.pk !== void 0 || obj.id !== void 0 || obj.rest_id !== void 0)) {
        const u = userFrom(obj);
        if (u) users.push(u);
      }
      for (const k in obj) {
        const v = obj[k];
        if (v && typeof v === "object") scan(v, out, users, media, depth + 1, seenObjs);
      }
    }
    const _emittedP = /* @__PURE__ */ new Set(), _emittedU = /* @__PURE__ */ new Set(), _emittedM = /* @__PURE__ */ new Set(), _emittedXP = /* @__PURE__ */ new Set();
    const _cap = (s) => {
      if (s.size > 5e3) s.clear();
    };
    function harvestText(text) {
      if (!text || text.length > 6e6) return;
      const cleaned = String(text).replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
      const chunks = [];
      try {
        chunks.push(JSON.parse(cleaned));
      } catch (e) {
        if (!cleaned.includes("\n")) return;
        for (const line of cleaned.split(/\r?\n/)) {
          const trimmed = line.trim().replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
          if (!trimmed || trimmed[0] !== "{" && trimmed[0] !== "[") continue;
          try {
            chunks.push(JSON.parse(trimmed));
          } catch (_e) {
          }
        }
        if (!chunks.length) return;
      }
      const out = [], users = [], media = [];
      _xProfileBuf = [];
      const seenObjs = typeof WeakSet !== "undefined" ? /* @__PURE__ */ new WeakSet() : null;
      for (const chunk of chunks) {
        scan(chunk, out, users, media, 0, seenObjs);
      }
      _cap(_emittedP);
      _cap(_emittedU);
      _cap(_emittedM);
      emit(out.filter((p) => _emittedP.has(p.platform_post_id) ? false : _emittedP.add(p.platform_post_id)));
      emitMedia(platform === "facebook" ? "feed" : "timeline", media.filter((item) => {
        const k = item.content_id || item.url;
        return _emittedM.has(k) ? false : _emittedM.add(k);
      }));
      if (_xProfileBuf.length) {
        _cap(_emittedXP);
        const fresh = _xProfileBuf.filter((xp) => {
          const k = xp.username.toLowerCase();
          return _emittedXP.has(k) ? false : _emittedXP.add(k);
        });
        if (fresh.length) window.postMessage({ __uc: true, type: "x_profiles", platform, profiles: fresh.slice(0, 40) }, "*");
        _xProfileBuf = [];
      }
      const rel = followContextFromPath();
      emitUsers(
        users.filter((u) => {
          const k = u.user_id || u.username;
          return _emittedU.has(k) ? false : _emittedU.add(k);
        }),
        rel && rel.context,
        rel && rel.owner
      );
    }
    const apiRe = /graphql|\/api\/v1\//;
    const tkListRe = /\/api\/user\/list\//;
    const stravaStreamsRe = /\/(?:api\/v3\/)?activities\/(\d+)\/streams(?:[?#/]|$)/;
    const _emittedStravaStreams = /* @__PURE__ */ new Set();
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
      } catch (e) {
      }
      return [];
    }
    function harvestStravaStreams(url, text, status) {
      try {
        if (platform !== "strava" || !text || text.length > 12e6) return;
        const m = String(url || "").match(stravaStreamsRe);
        const activityId = m && m[1];
        if (!activityId) return;
        const statusCode = Number(status || 0);
        if (statusCode === 429 || statusCode === 401 || statusCode === 403) {
          const statusKey = activityId + ":http:" + statusCode;
          if (_emittedStravaStreams.has(statusKey)) return;
          if (_emittedStravaStreams.size > 1e3) _emittedStravaStreams.clear();
          _emittedStravaStreams.add(statusKey);
          window.postMessage({
            __uc: true,
            type: "strava_streams",
            platform: "strava",
            activity_id: activityId,
            request_url: String(url).slice(0, 500),
            http_status: statusCode,
            point_count: 0,
            streams: {}
          }, "*");
          return;
        }
        let json;
        try {
          json = JSON.parse(text);
        } catch (e) {
          return;
        }
        const latlng = _streamData(json, "latlng");
        if (!Array.isArray(latlng) || latlng.length < 2) return;
        const key = activityId + ":" + latlng.length;
        if (_emittedStravaStreams.has(key)) return;
        if (_emittedStravaStreams.size > 1e3) _emittedStravaStreams.clear();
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
            grade_smooth: _streamData(json, "grade_smooth")
          }
        }, "*");
      } catch (e) {
      }
    }
    const origFetch = window.fetch;
    window.fetch = function(...args) {
      const p = origFetch.apply(this, args);
      try {
        const url = String(args[0] && (args[0].url || args[0]) || "");
        if (platform === "tiktok" && tkListRe.test(url)) {
          p.then((r) => {
            try {
              r.clone().text().then((t) => harvestTikTokList(url, t)).catch(() => {
              });
            } catch (e) {
            }
          }).catch(() => {
          });
        } else if (platform === "strava" && stravaStreamsRe.test(url)) {
          p.then((r) => {
            try {
              r.clone().text().then((t) => harvestStravaStreams(url, t, r.status)).catch(() => {
              });
            } catch (e) {
            }
          }).catch(() => {
          });
        } else if (apiRe.test(url)) {
          p.then((r) => {
            try {
              r.clone().text().then(harvestText).catch(() => {
              });
            } catch (e) {
            }
          }).catch(() => {
          });
        }
      } catch (e) {
      }
      return p;
    };
    const OrigOpen = XMLHttpRequest.prototype.open;
    const OrigSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method, url) {
      this.__uc_url = url;
      this.__uc_method = String(method || "GET").toUpperCase();
      return OrigOpen.apply(this, arguments);
    };
    XMLHttpRequest.prototype.send = function() {
      try {
        const url = String(this.__uc_url || "");
        if (platform === "x" && this.__uc_method === "GET") {
          try {
            const observed = new URL(url, location.href);
            if (/^(?:www\.)?(?:x\.com|twitter\.com)$/i.test(observed.hostname) && /^\/i\/api\/2\//.test(observed.pathname) && !/graphql/i.test(observed.pathname)) {
              window.postMessage({ __uc: true, type: "x_observed_xhr_get", url: observed.href }, "*");
            }
          } catch (e) {
          }
        }
        if (platform === "tiktok" && tkListRe.test(url)) {
          this.addEventListener("load", function() {
            try {
              if (typeof this.responseText === "string") harvestTikTokList(url, this.responseText);
            } catch (e) {
            }
          });
        } else if (platform === "strava" && stravaStreamsRe.test(url)) {
          this.addEventListener("load", function() {
            try {
              if (typeof this.responseText === "string") harvestStravaStreams(url, this.responseText, this.status);
            } catch (e) {
            }
          });
        } else if (apiRe.test(url)) {
          this.addEventListener("load", function() {
            try {
              if (typeof this.responseText === "string") harvestText(this.responseText);
            } catch (e) {
            }
          });
        }
      } catch (e) {
      }
      return OrigSend.apply(this, arguments);
    };
    if (platform === "facebook") {
      const _scannedFbScripts = typeof WeakSet !== "undefined" ? /* @__PURE__ */ new WeakSet() : null;
      const harvestFacebookSsrScripts = () => {
        try {
          for (const s of document.querySelectorAll('script[type="application/json"]')) {
            if (_scannedFbScripts && _scannedFbScripts.has(s)) continue;
            const t = s.textContent || "";
            if (!t || !t.includes("progressive_url") && !t.includes("playable_url") && !t.includes("browser_native_") && !t.includes("reaction_count")) continue;
            if (_scannedFbScripts) _scannedFbScripts.add(s);
            harvestText(t);
          }
        } catch (e) {
        }
      };
      if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", () => {
          setTimeout(harvestFacebookSsrScripts, 500);
          setTimeout(harvestFacebookSsrScripts, 2500);
        });
      } else {
        setTimeout(harvestFacebookSsrScripts, 200);
        setTimeout(harvestFacebookSsrScripts, 2e3);
      }
    }
    const _ucActiveBlobUrls = /* @__PURE__ */ new Set();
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
            try {
              URL.revokeObjectURL(blobUrl);
            } catch (_) {
            }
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
        const timer = setTimeout(() => ctrl.abort(), 4e4);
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
              try {
                URL.revokeObjectURL(blobUrl);
              } catch (_) {
              }
            }
          }, 12e4);
          reply({
            ok: true,
            blobUrl,
            size: blob.size,
            mimeType: blob.type || resp.headers.get("content-type") || ""
          });
        } catch (err) {
          reply({ ok: false, reason: err && err.name === "AbortError" ? "timeout" : String(err && err.message || err) });
        } finally {
          clearTimeout(timer);
        }
      } catch (_) {
      }
    });
  })();
})();
